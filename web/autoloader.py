import os
import time
import json
import uuid
import sqlite3
import fnmatch
import hashlib
import shutil
import logging
import asyncio
import threading
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple

import duckdb
import pyarrow as pa
try:
    from croniter import croniter
except ImportError:  # requirements.txt ships croniter; guard like web/workflow.py
    croniter = None
from deltalake import DeltaTable, write_deltalake

from web.volumes import resolve_volume_posix_path, get_volume_physical_path
from web import volumes as _vol
from web import autoloader_s3, autoloader_azure, autoloader_gcs, autoloader_conn
from web import table_changes

logger = logging.getLogger("localspark.autoloader")

# Every object-store source module a pipeline's `source_volume_path` can name, in the order they are tried. Each
# exposes the same small interface: is_<x>_path, normalize_path, SOURCE_ERROR, resolve_connection, make_client,
# list_objects, fingerprint, configure_duckdb(duck_conn, conn, bucket=None), quarantine. Adding a fourth backend is
# adding one more (name, module) pair here, not touching every call site below.
REMOTE_SOURCES: List[Tuple[str, Any]] = [
    ("s3", autoloader_s3),
    ("azure", autoloader_azure),
    ("gcs", autoloader_gcs),
]
REMOTE_SOURCE_MAP: Dict[str, Any] = dict(REMOTE_SOURCES)


def _remote_provider(source_volume_path: str):
    """(kind, module) of the object-store source `source_volume_path` names, or (None, None) for a local/conn:// path."""
    for kind, module in REMOTE_SOURCES:
        if getattr(module, f"is_{kind}_path")(source_volume_path):
            return kind, module
    return None, None

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
DB_PATH = os.path.join(METADATA_DIR, "autoloader.db")

os.makedirs(METADATA_DIR, exist_ok=True)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_autoloader_db():
    """Initializes SQLite schema for pipelines and file checkpoint tracking."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS autoloader_pipelines (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT,
        source_volume_path TEXT NOT NULL,
        file_pattern TEXT DEFAULT '*',
        target_catalog TEXT DEFAULT 'warehouse',
        target_schema TEXT DEFAULT 'dbo',
        target_table TEXT NOT NULL,
        ingest_mode TEXT DEFAULT 'append',
        merge_keys TEXT,
        schema_evolution TEXT DEFAULT 'addNewColumns',
        poll_interval_seconds INTEGER DEFAULT 10,
        enabled INTEGER DEFAULT 1,
        status TEXT DEFAULT 'IDLE',
        created_by TEXT DEFAULT 'admin',
        created_at TEXT,
        last_run_at TEXT,
        last_error TEXT,
        total_files_ingested INTEGER DEFAULT 0,
        total_rows_ingested INTEGER DEFAULT 0
    );
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS autoloader_file_history (
        pipeline_id TEXT,
        file_path TEXT,
        file_hash TEXT,
        file_size_bytes INTEGER,
        status TEXT,
        rows_ingested INTEGER DEFAULT 0,
        execution_ms REAL DEFAULT 0,
        error_message TEXT,
        ingested_at TEXT,
        PRIMARY KEY (pipeline_id, file_hash)
    );
    """)

    # Additive migrations for databases created by earlier versions
    existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(autoloader_pipelines)").fetchall()}
    if "cron_schedule" not in existing_cols:
        cursor.execute("ALTER TABLE autoloader_pipelines ADD COLUMN cron_schedule TEXT")
    # File-watch triggering (web/autoloader_watch.py): woken by filesystem events instead of a timer; the sweep is the
    # low-frequency safety-net rescan that still runs because events can be missed.
    if "source_mount_id" not in existing_cols:              # S3 sources: which storage mount supplies endpoint + credentials
        cursor.execute("ALTER TABLE autoloader_pipelines ADD COLUMN source_mount_id TEXT")
    if "watch_enabled" not in existing_cols:
        cursor.execute("ALTER TABLE autoloader_pipelines ADD COLUMN watch_enabled INTEGER DEFAULT 0")
    if "s3_events" not in existing_cols:                # woken by S3 bucket notifications (web/s3_events.py); watch_sweep_seconds is its safety-net rescan
        cursor.execute("ALTER TABLE autoloader_pipelines ADD COLUMN s3_events INTEGER DEFAULT 0")
    if "watch_sweep_seconds" not in existing_cols:
        cursor.execute("ALTER TABLE autoloader_pipelines ADD COLUMN watch_sweep_seconds INTEGER DEFAULT 300")
    if "source_options" not in existing_cols:                # conn:// sources: JSON (REST mode, pagination, sftp recursion, ...)
        cursor.execute("ALTER TABLE autoloader_pipelines ADD COLUMN source_options TEXT")

    hist_cols = {row[1] for row in cursor.execute("PRAGMA table_info(autoloader_file_history)").fetchall()}
    for col in ("rows_skipped", "rows_warned"):             # quality checks while loading (web/quality_load.py)
        if col not in hist_cols:
            cursor.execute(f"ALTER TABLE autoloader_file_history ADD COLUMN {col} INTEGER DEFAULT 0")

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_file_history_pipeline ON autoloader_file_history(pipeline_id);
    """)
    conn.commit()
    conn.close()


def compute_file_fingerprint(file_path) -> str:
    """
    Computes a fast, unique file fingerprint combining file size, mtime, and a hash of the first 64KB.
    Ensures exactly-once idempotency without reading entire multi-gigabyte files.
    `file_path` may be an open file descriptor (a volume file opened by `volumes.open_regular_file`).
    """
    if isinstance(file_path, int):
        stat = os.fstat(file_path)
        h = hashlib.sha256()
        h.update(f"{stat.st_size}_{stat.st_mtime}_".encode("utf-8"))
        try:
            h.update(os.pread(file_path, 65536, 0))
        except OSError:
            pass
        return h.hexdigest()
    stat = os.stat(file_path)
    h = hashlib.sha256()
    h.update(f"{stat.st_size}_{stat.st_mtime}_".encode("utf-8"))
    try:
        with open(file_path, "rb") as f:
            chunk = f.read(65536)
            h.update(chunk)
    except Exception:
        pass
    return h.hexdigest()


def list_pipelines() -> List[Dict[str, Any]]:
    """Returns all configured ingestion pipelines."""
    init_autoloader_db()
    conn = get_db()
    rows = conn.execute("SELECT * FROM autoloader_pipelines ORDER BY created_at DESC").fetchall()
    conn.close()
    return [_with_watch_status(dict(r)) for r in rows]


def pipelines_reading(folder: str) -> List[Dict[str, Any]]:
    """The pipelines, paused ones too, whose local source is `folder`, a folder in it or one above it."""
    folder = os.path.abspath(folder)
    found = []
    for p in list_pipelines():
        source = p.get("source_volume_path") or ""
        if autoloader_conn.is_conn_path(source) or _remote_provider(source)[1] is not None:
            continue
        try:
            path = os.path.abspath(resolve_volume_posix_path(source))
        except ValueError:                                  # not a path of this warehouse: it reads nothing here
            continue
        if os.path.commonpath([folder, path]) in (folder, path):
            found.append(p)
    return found


def get_pipeline(pipeline_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves a single ingestion pipeline by ID."""
    init_autoloader_db()
    conn = get_db()
    row = conn.execute("SELECT * FROM autoloader_pipelines WHERE id = ?", (pipeline_id,)).fetchone()
    conn.close()
    return _with_watch_status(dict(row)) if row else None


_watch_manager = None
_watch_manager_lock = threading.Lock()


def get_watch_manager():
    """The process-wide file-watch manager (created on first use)."""
    global _watch_manager
    with _watch_manager_lock:
        if _watch_manager is None:
            from web.autoloader_watch import WatchManager
            _watch_manager = WatchManager(run_pipeline_cycle, resolve_volume_posix_path)
        return _watch_manager


def _with_watch_status(pipe: Dict[str, Any]) -> Dict[str, Any]:
    raw = pipe.get("source_options")
    try:
        pipe["source_options"] = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except ValueError:
        pipe["source_options"] = {}
    pipe["watch_enabled"] = bool(pipe.get("watch_enabled"))
    pipe["s3_events"] = bool(pipe.get("s3_events"))
    if _watch_manager is not None or pipe["watch_enabled"]:
        try:
            pipe["watch"] = get_watch_manager().status(pipe)
        except Exception as exc:
            pipe["watch"] = {"mode": "fallback", "detail": str(exc)}
    else:
        pipe["watch"] = {"mode": "off"}
    return pipe


def sync_watchers():
    """Reconcile inotify watchers with the pipeline table (called after any pipeline change and by the daemon)."""
    try:
        init_autoloader_db()
        conn = get_db()
        rows = [dict(r) for r in conn.execute("SELECT * FROM autoloader_pipelines").fetchall()]
        conn.close()
        if _watch_manager is None and not any(r.get("watch_enabled") for r in rows):
            return
        get_watch_manager().sync(rows)
    except Exception as exc:
        logger.warning(f"Could not sync File Ingestion file watchers: {exc}")


def normalize_cron(expr: Optional[str]) -> Optional[str]:
    """Validates a 5-field cron expression (evaluated in UTC); returns None for empty input."""
    expr = " ".join((expr or "").split())
    if not expr:
        return None
    if croniter is None:
        raise ValueError("Cron schedules require the 'croniter' package.")
    if len(expr.split(" ")) != 5 or not croniter.is_valid(expr):
        raise ValueError(f"Invalid cron expression '{expr}'. Use 5 fields, e.g. '*/15 * * * *'.")
    return expr


def _utcnow() -> datetime:
    """The current UTC time without a time zone, as the stored times are (datetime.utcnow is deprecated since Python 3.12)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def cron_is_due(expr: str, last_run_iso: Optional[str], now: datetime) -> bool:
    """True when a cron tick has elapsed since the last run (UTC). A never-run pipeline is due immediately."""
    if not last_run_iso:
        return True
    last_run = datetime.strptime(last_run_iso, "%Y-%m-%d %H:%M:%S")
    return croniter(expr, last_run).get_next(datetime) <= now


INGEST_MODES = ("append", "merge", "overwrite")


def _validate_pipeline_mode(ingest_mode: str, merge_keys: str):
    if ingest_mode not in INGEST_MODES:
        raise ValueError(f"Unknown ingest mode '{ingest_mode}'. Use append, merge or overwrite.")
    if ingest_mode == "merge" and not _parse_merge_keys(merge_keys):
        raise ValueError("Merge mode requires at least one merge key (comma-separated column names).")


def _normalize_sweep(value) -> int:
    """Safety-net rescan interval (seconds) for file-watch pipelines; never below 30 s."""
    from web.autoloader_watch import DEFAULT_SWEEP_SECONDS, MIN_SWEEP_SECONDS
    try:
        return max(MIN_SWEEP_SECONDS, int(value)) if value not in (None, "") else DEFAULT_SWEEP_SECONDS
    except (TypeError, ValueError):
        raise ValueError("watch_sweep_seconds must be a number of seconds.")


def _validate_s3_events(source_vol: str, s3_events: int, watch_enabled: int, cron_schedule: Optional[str]) -> None:
    if not s3_events:
        return
    if not autoloader_s3.is_s3_path(source_vol):
        raise ValueError("S3 event notifications only apply to s3:// sources.")
    if watch_enabled:
        raise ValueError("File watching and S3 events are alternatives; choose one trigger.")
    if cron_schedule:
        raise ValueError("A cron schedule and S3 events are alternatives; choose one trigger.")


def _validate_conn_source(source_vol: str, watch_enabled: int, source_mount_id: Optional[str], options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A `conn://` source (HTTP file / REST API / SFTP through a Connection): polled, like S3. Returns the cleaned source options."""
    if watch_enabled:
        raise ValueError("File events watch local volumes only. A connection source is polled: use a poll interval or a cron schedule.")
    if source_mount_id:
        raise ValueError("A storage mount only applies to s3://, azure:// and gcs:// sources.")
    try:
        return autoloader_conn.validate_source(source_vol, options)
    except autoloader_conn.SourceError as exc:
        raise ValueError(str(exc))


def _validate_source(source_vol: str, watch_enabled: int, source_mount_id: Optional[str]) -> str:
    """Validates and normalises a pipeline source. Object-store sources (s3://, azure://, gcs://) are polled: inotify
    has nothing to watch there."""
    if autoloader_conn.is_conn_path(source_vol):
        return source_vol.strip()
    kind, module = _remote_provider(source_vol)
    if module is None:
        if source_mount_id:
            raise ValueError("A storage mount only applies to s3://, azure:// and gcs:// sources.")
        try:                                                # a hidden folder of the warehouse (.metadata holds credentials) is never a source
            rel = os.path.relpath(os.path.realpath(resolve_volume_posix_path(source_vol)), os.path.realpath(WAREHOUSE_DIR))
            if any(p.startswith(".") and p != "." for p in rel.split(os.sep)):
                raise ValueError("Hidden folders (such as .metadata) cannot be a source.")
        except ValueError as exc:
            if "Hidden folders" in str(exc):
                raise
        except Exception:
            pass                                            # an unresolvable path is reported when the pipeline runs, as before
        return source_vol
    if watch_enabled:
        raise ValueError(f"File events watch local volumes only. A {kind.upper()} source is polled: use a poll interval or a cron schedule.")
    try:
        return module.normalize_path(source_vol)
    except module.SOURCE_ERROR as exc:
        raise ValueError(str(exc))


def create_pipeline(data: Dict[str, Any], created_by: str = "admin") -> Dict[str, Any]:
    """Creates a new ingestion pipeline."""
    init_autoloader_db()
    pipeline_id = data.get("id") or f"pipe_{uuid.uuid4().hex[:8]}"
    name = (data.get("name") or "New Ingestion Pipeline").strip()
    desc = (data.get("description") or "").strip()
    source_vol = (data.get("source_volume_path") or "").strip()
    pattern = (data.get("file_pattern") or "*").strip()
    target_cat = (data.get("target_catalog") or "warehouse").strip().lower()
    target_sch = (data.get("target_schema") or "dbo").strip().lower()
    target_tbl = (data.get("target_table") or "").strip().lower()
    ingest_mode = (data.get("ingest_mode") or "append").strip().lower()
    merge_keys = (data.get("merge_keys") or "").strip()
    schema_evol = normalize_schema_evolution(data.get("schema_evolution"))
    poll_sec = max(5, int(data.get("poll_interval_seconds", 10)))
    enabled = 1 if data.get("enabled", True) else 0

    _validate_pipeline_mode(ingest_mode, merge_keys)
    cron_schedule = normalize_cron(data.get("cron_schedule"))
    watch_enabled = 1 if data.get("watch_enabled") else 0
    s3_events = 1 if data.get("s3_events") else 0
    watch_sweep = _normalize_sweep(data.get("watch_sweep_seconds"))
    if watch_enabled and cron_schedule:
        raise ValueError("File watching and a cron schedule are alternatives; choose one trigger.")
    if not source_vol:
        raise ValueError("Source volume path is required (e.g. /Volumes/warehouse/raw/iot_stream or s3://bucket/prefix/).")
    source_mount_id = (data.get("source_mount_id") or "").strip() or None
    source_vol = _validate_source(source_vol, watch_enabled, source_mount_id)
    _validate_s3_events(source_vol, s3_events, watch_enabled, cron_schedule)
    source_options = _validate_conn_source(source_vol, watch_enabled, source_mount_id, data.get("source_options")) if autoloader_conn.is_conn_path(source_vol) else None
    if not target_tbl:
        raise ValueError("Target Delta table name is required.")
    _validate_target(target_cat, target_sch, target_tbl)

    now_iso = _utcnow().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_db()
    conn.execute("""
        INSERT INTO autoloader_pipelines (
            id, name, description, source_volume_path, file_pattern,
            target_catalog, target_schema, target_table, ingest_mode,
            merge_keys, schema_evolution, poll_interval_seconds, enabled,
            status, created_by, created_at, last_run_at, total_files_ingested, total_rows_ingested, cron_schedule,
            watch_enabled, watch_sweep_seconds, source_mount_id, source_options, s3_events
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'IDLE', ?, ?, NULL, 0, 0, ?, ?, ?, ?, ?, ?)
    """, (
        pipeline_id, name, desc, source_vol, pattern,
        target_cat, target_sch, target_tbl, ingest_mode,
        merge_keys, schema_evol, poll_sec, enabled,
        created_by, now_iso, cron_schedule, watch_enabled, watch_sweep, source_mount_id,
        json.dumps(source_options) if source_options is not None else None, s3_events
    ))
    conn.commit()
    conn.close()

    logger.info(f"Created ingestion pipeline '{name}' ({pipeline_id}): {source_vol} -> {target_cat}.{target_sch}.{target_tbl}")
    sync_watchers()
    created = get_pipeline(pipeline_id)
    sync_pipeline_lineage(created)
    return created


def update_pipeline(pipeline_id: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Updates an existing ingestion pipeline."""
    pipe = get_pipeline(pipeline_id)
    if not pipe:
        return None

    name = data.get("name", pipe["name"])
    desc = data.get("description", pipe["description"])
    source_vol = data.get("source_volume_path", pipe["source_volume_path"])
    pattern = data.get("file_pattern", pipe["file_pattern"])
    target_cat = data.get("target_catalog", pipe["target_catalog"])
    target_sch = data.get("target_schema", pipe["target_schema"])
    target_tbl = data.get("target_table", pipe["target_table"])
    ingest_mode = data.get("ingest_mode", pipe["ingest_mode"])
    merge_keys = data.get("merge_keys", pipe["merge_keys"])
    schema_evol = normalize_schema_evolution(data.get("schema_evolution", pipe["schema_evolution"]))
    poll_sec = max(5, int(data.get("poll_interval_seconds", pipe["poll_interval_seconds"])))
    enabled = 1 if data.get("enabled", pipe["enabled"]) else 0
    ingest_mode = (ingest_mode or "append").strip().lower()
    _validate_pipeline_mode(ingest_mode, merge_keys)
    cron_schedule = normalize_cron(data["cron_schedule"]) if "cron_schedule" in data else pipe.get("cron_schedule")
    watch_enabled = (1 if data["watch_enabled"] else 0) if "watch_enabled" in data else (1 if pipe.get("watch_enabled") else 0)
    watch_sweep = _normalize_sweep(data.get("watch_sweep_seconds", pipe.get("watch_sweep_seconds")))
    s3_events = (1 if data["s3_events"] else 0) if "s3_events" in data else (1 if pipe.get("s3_events") else 0)
    if "cron_schedule" in data and cron_schedule and "watch_enabled" not in data:
        watch_enabled = 0                    # choosing a schedule switches file watching off (they are alternatives)
    if "cron_schedule" in data and cron_schedule and "s3_events" not in data:
        s3_events = 0
    if watch_enabled and "s3_events" not in data:
        s3_events = 0
    if watch_enabled and cron_schedule:
        raise ValueError("File watching and a cron schedule are alternatives; choose one trigger.")
    source_mount_id = ((data.get("source_mount_id") or "").strip() or None) if "source_mount_id" in data else pipe.get("source_mount_id")
    source_vol = _validate_source(source_vol, watch_enabled, source_mount_id)
    _validate_s3_events(source_vol, s3_events, watch_enabled, cron_schedule)
    source_options = pipe.get("source_options") or None
    if autoloader_conn.is_conn_path(source_vol):
        source_options = _validate_conn_source(source_vol, watch_enabled, source_mount_id, data.get("source_options", source_options))
    else:
        source_options = None
    if any(k in data for k in ("target_catalog", "target_schema", "target_table")):
        _validate_target(target_cat, target_sch, target_tbl)

    conn = get_db()
    conn.execute("""
        UPDATE autoloader_pipelines SET
            name = ?, description = ?, source_volume_path = ?, file_pattern = ?,
            target_catalog = ?, target_schema = ?, target_table = ?, ingest_mode = ?,
            merge_keys = ?, schema_evolution = ?, poll_interval_seconds = ?, enabled = ?,
            cron_schedule = ?, watch_enabled = ?, watch_sweep_seconds = ?, source_mount_id = ?, source_options = ?, s3_events = ?
        WHERE id = ?
    """, (
        name, desc, source_vol, pattern,
        target_cat, target_sch, target_tbl, ingest_mode,
        merge_keys, schema_evol, poll_sec, enabled,
        cron_schedule, watch_enabled, watch_sweep, source_mount_id,
        json.dumps(source_options) if source_options is not None else None, s3_events, pipeline_id
    ))
    conn.commit()
    conn.close()

    sync_watchers()
    updated = get_pipeline(pipeline_id)
    sync_pipeline_lineage(updated)
    return updated


def delete_pipeline(pipeline_id: str) -> bool:
    """Deletes an ingestion pipeline and its execution history."""
    pipe = get_pipeline(pipeline_id)
    if pipe:
        _remove_pipeline_lineage(pipe)
    conn = get_db()
    conn.execute("DELETE FROM autoloader_file_history WHERE pipeline_id = ?", (pipeline_id,))
    cur = conn.execute("DELETE FROM autoloader_pipelines WHERE id = ?", (pipeline_id,))
    rows_deleted = cur.rowcount
    conn.commit()
    conn.close()
    sync_watchers()
    return rows_deleted > 0


def reset_pipeline_checkpoints(pipeline_id: str) -> Dict[str, Any]:
    """
    Clears file checkpoint history for a pipeline.
    Allows re-ingesting all files from scratch (idempotent replay).
    """
    conn = get_db()
    conn.execute("DELETE FROM autoloader_file_history WHERE pipeline_id = ?", (pipeline_id,))
    conn.execute("""
        UPDATE autoloader_pipelines 
        SET total_files_ingested = 0, total_rows_ingested = 0, last_error = NULL, status = 'IDLE'
        WHERE id = ?
    """, (pipeline_id,))
    conn.commit()
    conn.close()
    logger.info(f"Reset checkpoints for pipeline '{pipeline_id}'")
    return {"success": True, "message": f"Checkpoints for pipeline '{pipeline_id}' cleared. All source files will be re-processed."}


def get_pipeline_history(pipeline_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Retrieves the file ingestion audit log for a pipeline."""
    init_autoloader_db()
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM autoloader_file_history 
        WHERE pipeline_id = ? 
        ORDER BY ingested_at DESC 
        LIMIT ?
    """, (pipeline_id, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_autoloader_stats(pipeline_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """Calculates throughput metrics across all ingestion pipelines, or only the given ones."""
    init_autoloader_db()
    conn = get_db()
    ids = json.dumps(pipeline_ids or [])
    every = 1 if pipeline_ids is None else 0                    # the history of deleted pipelines counts only in the total
    p_rows = conn.execute("SELECT COUNT(*) as total_pipes, SUM(enabled) as active_pipes FROM autoloader_pipelines "
                          "WHERE ? OR id IN (SELECT value FROM json_each(?))", (every, ids)).fetchone()
    f_rows = conn.execute("""
        SELECT 
            COUNT(*) as total_files, 
            SUM(rows_ingested) as total_rows,
            AVG(execution_ms) as avg_latency_ms
        FROM autoloader_file_history 
        WHERE status = 'SUCCESS' AND (? OR pipeline_id IN (SELECT value FROM json_each(?)))
    """, (every, ids)).fetchone()
    err_count = conn.execute("SELECT COUNT(*) FROM autoloader_file_history WHERE status IN ('FAILED', 'QUARANTINED') "
                             "AND (? OR pipeline_id IN (SELECT value FROM json_each(?)))", (every, ids)).fetchone()[0]
    conn.close()

    return {
        "total_pipelines": p_rows["total_pipes"] or 0,
        "active_pipelines": p_rows["active_pipes"] or 0,
        "total_files_ingested": f_rows["total_files"] or 0,
        "total_rows_ingested": f_rows["total_rows"] or 0,
        "avg_latency_ms": round(f_rows["avg_latency_ms"] or 0.0, 2),
        "quarantined_files": err_count or 0
    }


class TargetError(ValueError):
    """The target catalog cannot receive data (unknown, read-only, or not a Delta-capable store)."""


def resolve_target(catalog: str, schema: str, table_name: str) -> Tuple[str, Optional[Dict[str, str]]]:
    """(location, storage_options) of the target Delta table: a local path, or s3://bucket/schema/table for a catalog that is an
    S3 mount (with that mount's endpoint and credentials). Raises TargetError for a catalog that cannot be written to."""
    cat_clean = catalog.strip().lower()
    sch_clean = schema.strip().lower()
    tbl_clean = table_name.strip().lower()
    from web import mviews
    try:
        mviews.guard_write(cat_clean, sch_clean, tbl_clean)      # only its own refresh writes a self-refreshing view
    except mviews.MviewRefused as exc:
        raise TargetError(str(exc)) from None

    if cat_clean == "warehouse":
        return os.path.join(WAREHOUSE_DIR, sch_clean, tbl_clean), None

    from web.warehouses import get_catalog
    cat = get_catalog(cat_clean)
    if cat is None:
        raise TargetError(f"Catalog '{catalog}' does not exist.")
    if cat.get("is_mounted"):
        if cat.get("read_only"):
            raise TargetError(f"Catalog '{catalog}' is a read-only mount; it cannot receive data.")
        if (cat.get("type") or "").lower() != "s3":
            raise TargetError(f"Catalog '{catalog}' is a {cat.get('type')} mount; only local catalogs and S3 mounts can receive Delta tables from an ingestion pipeline.")
        from web.mounts import get_s3_storage_options
        cfg = cat.get("config") or {}
        return f"s3://{cfg.get('bucket', 'localspark')}/{sch_clean}/{tbl_clean}", get_s3_storage_options(cfg)
    if cat.get("read_only"):
        raise TargetError(f"Catalog '{catalog}' is read-only; it cannot receive data.")
    return os.path.join(cat.get("path") or os.path.join(WAREHOUSE_DIR, "catalogs", cat_clean), sch_clean, tbl_clean), None


def _is_delta(location: str, storage_options: Optional[Dict[str, str]]) -> bool:
    if location.startswith("s3://"):
        try:
            return DeltaTable.is_deltatable(location, storage_options=storage_options)
        except Exception:
            return False
    return os.path.exists(os.path.join(location, "_delta_log"))


def target_catalogs() -> List[Dict[str, Any]]:
    """Catalogs an ingestion pipeline can load into: writable local catalogs and writable S3 mounts (for the UI's dropdown)."""
    from web.warehouses import load_catalogs
    from web.mounts import load_mounts
    out: List[Dict[str, Any]] = [{"id": "warehouse", "name": "warehouse", "kind": "local", "location": "local storage"}]
    seen = {"warehouse"}
    for c in load_catalogs():
        if c["id"] in seen or c.get("read_only"):
            continue
        seen.add(c["id"])
        out.append({"id": c["id"], "name": c.get("name") or c["id"], "kind": "local", "location": "local storage"})
    for m in load_mounts():
        cid = m.get("catalog_name")
        if not cid or cid in seen or m.get("read_only") or (m.get("type") or "").lower() != "s3":
            continue
        seen.add(cid)
        out.append({"id": cid, "name": m.get("name") or cid, "kind": "s3", "location": f"s3://{(m.get('config') or {}).get('bucket', '')}"})
    return out


def _validate_target(catalog: str, schema: str, table: str) -> None:
    resolve_target(catalog, schema, table)          # raises TargetError (a ValueError) with a user-safe message


SCHEMA_EVOLUTION_MODES = {
    "addnewcolumns": "addNewColumns",
    "failonnewcolumns": "failOnNewColumns",
    "fail": "failOnNewColumns",
    "rescue": "rescue",
}
RESCUED_COLUMN = "_rescued_data"
BATCH_ROWS = int(os.getenv("AUTOLOADER_BATCH_ROWS", "100000"))


def normalize_schema_evolution(value: Optional[str]) -> str:
    """Maps user/UI input to a canonical schema-evolution policy name."""
    key = (value or "addNewColumns").strip().lower()
    if key not in SCHEMA_EVOLUTION_MODES:
        raise ValueError(
            f"Unknown schema evolution policy '{value}'. Use addNewColumns, failOnNewColumns or rescue."
        )
    return SCHEMA_EVOLUTION_MODES[key]


def _plan_schema_policy(columns: List[str], target_path: str, policy: str, storage_options: Optional[Dict[str, str]] = None) -> List[str]:
    """
    Enforces the schema-evolution policy for a file's columns against an existing target table.
    - addNewColumns: nothing to do (Delta schema_mode='merge' adds the columns on write).
    - failOnNewColumns: raises if the file has columns unknown to the target.
    - rescue: returns the unknown columns, which the caller folds into `_rescued_data`.
    """
    if policy == "addNewColumns" or not target_path or not _is_delta(target_path, storage_options):
        return []
    known = {f.name.lower() for f in DeltaTable(target_path, storage_options=storage_options).schema().fields}
    known.discard(RESCUED_COLUMN)
    extra = [c for c in columns if c.lower() not in known]
    if extra and policy == "failOnNewColumns":
        raise ValueError(
            f"Schema mismatch: unknown column(s) {extra} (policy failOnNewColumns). "
            "Change the pipeline's schema evolution policy or update the target table."
        )
    return extra if policy == "rescue" else []


def _rescue_schema(schema: pa.Schema, extra: List[str]) -> pa.Schema:
    """Output schema of a rescue-policy stream: known columns plus a JSON string `_rescued_data`."""
    fields = [f for f in schema if f.name not in extra]
    return pa.schema(fields + [pa.field(RESCUED_COLUMN, pa.string())])


def _rescue_batch(batch: pa.RecordBatch, extra: List[str]) -> List[pa.RecordBatch]:
    """Moves `extra` columns of a batch into a JSON `_rescued_data` column (NULL when nothing was rescued)."""
    table = pa.Table.from_batches([batch])
    if extra:
        rescued = [json.dumps(r, default=str) for r in table.select(extra).to_pylist()]
        table = table.drop_columns(extra)
    else:
        rescued = [None] * table.num_rows
    return table.append_column(RESCUED_COLUMN, pa.array(rescued, type=pa.string())).to_batches()


def _evolve_schema_for_merge(target_path: str, schema: pa.Schema, storage_options: Optional[Dict[str, str]] = None):
    """
    Adds columns that the source has but the target lacks through an empty schema-merging append.
    delta-rs MERGE cannot add columns itself, so this must run before it.
    """
    existing = {f.name for f in DeltaTable(target_path, storage_options=storage_options).schema().fields}
    if any(f.name not in existing for f in schema):
        write_deltalake(target_path, schema.empty_table(), mode="append", schema_mode="merge", storage_options=storage_options)


def _build_merge_predicate(keys: List[str], source_columns: List[str]) -> str:
    """
    Builds the MERGE join predicate. Each key must be an actual source column (matched case-insensitively)
    and is emitted as a quoted identifier, so pipeline config can never inject SQL.
    """
    by_lower = {c.lower(): c for c in source_columns}
    clauses = []
    for key in keys:
        column = by_lower.get(key.lower())
        if column is None:
            raise ValueError(f"Merge key '{key}' is not a column of the incoming file (columns: {source_columns}).")
        quoted = '"' + column.replace('"', '""') + '"'
        clauses.append(f"target.{quoted} = source.{quoted}")
    return " AND ".join(clauses)


def _parse_merge_keys(raw: Optional[str]) -> List[str]:
    return [k.strip() for k in (raw or "").split(",") if k.strip()]


def _open_source_reader(duck_conn, file_path: str, ext_lower: str, limit: Optional[int] = None) -> pa.RecordBatchReader:
    """Opens a streaming Arrow reader over a source file; nothing is materialized in memory. `limit` (a preview) caps the rows read."""
    safe_path = file_path.replace("'", "''")
    if ext_lower in ("csv", "tsv", "txt"):
        query = f"SELECT * FROM read_csv_auto('{safe_path}')"
    elif ext_lower == "parquet":
        query = f"SELECT * FROM read_parquet('{safe_path}')"
    elif ext_lower in ("json", "jsonl", "ndjson"):
        query = f"SELECT * FROM read_json_auto('{safe_path}')"
    else:
        raise ValueError(f"Unsupported file format '.{ext_lower}' for file ingestion.")
    if limit is not None:
        query += f" LIMIT {int(limit)}"
    return duck_conn.sql(query).fetch_arrow_reader(batch_size=min(BATCH_ROWS, max(1, int(limit))) if limit is not None else BATCH_ROWS)


def _looks_like_remote_io_error(err: Exception) -> bool:
    """True for errors that say "could not reach or read the storage" rather than "this file is malformed"."""
    text = str(err).lower()
    return any(k in text for k in ("io error", "http", "connection", "timed out", "timeout", "access denied", "forbidden",
                                   "ssl", "secret", "could not resolve", "no such bucket", "extension"))


def _quarantine_local(local: "_vol.OpenedFile", file_path: str, err) -> None:
    """Moves an opened volume file into <source>/_quarantine through directory fds: a `_quarantine` that is a link is refused
    (it used to be followed, so the bad file landed wherever the link pointed), and only the file that was read is moved."""
    try:
        q_fd = _vol._open_dir(local.root_fd, "_quarantine", True)
    except (OSError, ValueError) as q_err:
        logger.error(f"Failed to move '{file_path}' to quarantine: {q_err}")
        return
    try:
        now = os.stat(local.name, dir_fd=local.parent_fd, follow_symlinks=False)
        if (now.st_dev, now.st_ino) != (local.stat.st_dev, local.stat.st_ino):
            logger.error(f"Not quarantining '{file_path}': it was replaced after it was read.")
            return
        dest = f"{local.name}.{int(time.time())}.bad"
        os.rename(local.name, dest, src_dir_fd=local.parent_fd, dst_dir_fd=q_fd)
        logger.warning(f"Quarantined corrupt file '{file_path}' -> '_quarantine/{dest}': {err}")
    except OSError as q_err:
        logger.error(f"Failed to move '{file_path}' to quarantine: {q_err}")
    finally:
        os.close(q_fd)


def _quarantine_file(pipeline_id, file_path, base_source_dir, rel_path, file_hash, file_size,
                     elapsed_ms, now_iso, err, remote=None, pipeline=None, remote_kind=None, local=None) -> Dict[str, Any]:
    """Moves a malformed file (or copies a remote object) into `_quarantine/`, records it in the checkpoint DB and returns the result."""
    if remote is not None:
        REMOTE_SOURCE_MAP[remote_kind].quarantine(pipeline, remote)
    elif local is not None:
        _quarantine_local(local, file_path, err)
    else:
        quarantine_dir = os.path.join(base_source_dir, "_quarantine")
        os.makedirs(quarantine_dir, exist_ok=True)
        quarantine_file_dest = os.path.join(quarantine_dir, f"{os.path.basename(file_path)}.{int(time.time())}.bad")
        try:
            shutil.move(file_path, quarantine_file_dest)
            logger.warning(f"Quarantined corrupt file '{file_path}' -> '{quarantine_file_dest}': {err}")
        except Exception as q_err:
            logger.error(f"Failed to move file to quarantine: {q_err}")

    db = get_db()
    db.execute("""
        INSERT OR REPLACE INTO autoloader_file_history (
            pipeline_id, file_path, file_hash, file_size_bytes,
            status, rows_ingested, execution_ms, error_message, ingested_at
        ) VALUES (?, ?, ?, ?, 'QUARANTINED', 0, ?, ?, ?)
    """, (pipeline_id, rel_path, file_hash, file_size, elapsed_ms, str(err), now_iso))
    db.commit()
    db.close()
    return {
        "status": "QUARANTINED",
        "file_path": rel_path,
        "rows": 0,
        "error": str(err),
        "execution_ms": elapsed_ms
    }


def _remove_pipeline_lineage(pipeline: Dict[str, Any]):
    """Drops the pipeline's lineage edge, and the volume node when no other pipeline still reads it."""
    try:
        from web.lineage import delete_node, get_db_connection, make_table_id
        vol_id = _volume_lineage_id(pipeline["source_volume_path"])
        table_id = make_table_id(pipeline["target_catalog"], pipeline["target_schema"], pipeline["target_table"])
        with get_db_connection() as conn:
            conn.execute("DELETE FROM lineage_edges WHERE source_id = ? AND target_id = ? AND edge_type = 'AUTOLOADED_TO'",
                         (vol_id, table_id))
            remaining = conn.execute("SELECT COUNT(*) FROM lineage_edges WHERE source_id = ?", (vol_id,)).fetchone()[0]
        if remaining == 0:
            delete_node(vol_id)
    except Exception as lin_err:
        logger.debug(f"Lineage cleanup notice: {lin_err}")


def _volume_lineage_id(source_volume_path: str) -> str:
    """Lineage node id for the volume behind a pipeline (`volume:/Volumes/cat/schema/vol`)."""
    _kind, module = _remote_provider(source_volume_path)
    if module is not None:
        return "volume:" + module.normalize_path(source_volume_path).rstrip("/")
    if autoloader_conn.is_conn_path(source_volume_path):
        return "volume:" + source_volume_path.strip().rstrip("/")
    parts = [p for p in (source_volume_path or "").strip().replace("\\", "/").split("/") if p]
    if parts and parts[0].lower() == "volumes":
        parts = parts[1:]
    return "volume:/Volumes/" + "/".join(parts[:3]).lower()


def sync_pipeline_lineage(pipeline: Dict[str, Any], last_file: Optional[str] = None):
    """
    Records `VOLUME --AUTOLOADED_TO--> TABLE` in the lineage graph. The pipeline id rides on the edge
    (job_id), so a volume feeding several tables (or several volumes feeding one table) stays unambiguous.
    Best effort: lineage must never break ingestion.
    """
    try:
        from web.lineage import upsert_node, upsert_edge, make_table_id
        vol_id = _volume_lineage_id(pipeline["source_volume_path"])
        vol_path = vol_id[len("volume:"):]
        kind, module = _remote_provider(vol_path)
        if module is not None:
            bucket, _prefix = getattr(module, f"parse_{kind}_path")(vol_path)
            vol_catalog, vol_schema, vol_name = kind, bucket, vol_path[len(f"{kind}://"):]
        elif autoloader_conn.is_conn_path(vol_path):
            cname, _rest = autoloader_conn.parse_ref(vol_path)
            vol_catalog, vol_schema, vol_name = "connection", cname, vol_path[len(autoloader_conn.SCHEME):]
        else:
            vol_parts = vol_path.split("/")  # ['', 'Volumes', catalog, schema, volume]
            vol_catalog = vol_parts[2] if len(vol_parts) > 2 else "warehouse"
            vol_schema = vol_parts[3] if len(vol_parts) > 3 else "dbo"
            vol_name = vol_parts[-1] or vol_path
        table_id = make_table_id(pipeline["target_catalog"], pipeline["target_schema"], pipeline["target_table"])

        # layer RAW_FILE + type VOLUME puts the node in the "Raw Files / Ingestion" column of the lineage graph
        upsert_node(vol_id, vol_name, "VOLUME", layer="RAW_FILE", catalog=vol_catalog, schema_name=vol_schema,
                    metadata={"posix_path": vol_path, "pipeline_id": pipeline["id"], "last_file": last_file})
        upsert_node(table_id, pipeline["target_table"], "TABLE",
                    catalog=pipeline["target_catalog"], schema_name=pipeline["target_schema"])
        upsert_edge(vol_id, table_id, edge_type="AUTOLOADED_TO", job_id=pipeline["id"])
    except Exception as lin_err:
        logger.debug(f"Lineage graph update notice: {lin_err}")


def purge_legacy_lineage_nodes():
    """Removes the per-file VOLUME_FILE and per-pipeline AUTOLOADER nodes written by earlier versions."""
    try:
        from web.lineage import delete_nodes_by_type
        removed = sum(delete_nodes_by_type(t) for t in ("VOLUME_FILE", "AUTOLOADER"))
        if removed:
            logger.info(f"File Ingestion: removed {removed} legacy lineage nodes")
    except Exception as err:
        logger.debug(f"Legacy lineage purge skipped: {err}")


REJECT_MAX_ROWS = 1_000_000          # rejected rows per file; beyond it the load stops


def _rejected_table(pipeline: Dict[str, Any]) -> str:
    return f"{pipeline['target_table']}_rejected"


def _copy_tags_to_rejected(pipeline: Dict[str, Any], columns: List[str]) -> None:
    """The target's table-level tags and its columns' tags onto <target>_rejected, BEFORE a row is written there: rejected rows are
    the target's rows, and must be masked and filtered like them. Raises when a tag cannot be set (nothing is written then)."""
    from web.governance import tags as gov_tags, store as gov_store
    cat, sch, tbl = (gov_tags.norm(pipeline["target_catalog"]), gov_tags.norm(pipeline["target_schema"]),
                     gov_tags.norm(pipeline["target_table"]))
    rej = gov_tags.norm(_rejected_table(pipeline))

    def own(table):          # the table's own assignments (never a catalog-wide list: a capped one could miss them)
        with gov_store.get_db() as c:
            return [tuple(r) for r in c.execute("SELECT column_name, tag_key, tag_value FROM object_tags WHERE catalog = ? AND "
                                                "schema_name = ? AND table_name = ?", (cat, sch, table)).fetchall()]
    have = set(own(rej))
    wanted = {c.lower() for c in columns}
    todo = [a for a in own(tbl) if (not a[0] or a[0] in wanted) and a not in have]
    if RESCUED_COLUMN in wanted and not any(a[0] == RESCUED_COLUMN for a in have):
        todo.append((RESCUED_COLUMN, "sensitivity", "unclassified"))     # unknown fields of the file: flagged like on the target
    for column, key, value in todo:
        gov_tags.set_tag(catalog=cat, schema_name=sch, table_name=rej, column_name=column, tag_key=key,
                         tag_value=value, actor="autoloader", source="propagated")


def _write_rejected(pipeline: Dict[str, Any], staged: str, file_hash: str) -> int:
    """Writes the staged rejected rows of one file to <target>_rejected, replacing earlier rejected rows of the same file (a file
    loaded again after a checkpoint reset), so they are never doubled. Returns the number of rows."""
    with pa.memory_map(staged, "r") as src:
        table = pa.ipc.open_file(src).read_all()
    # Every value as text: files of one feed differ in columns and inferred types (BIGINT, then DOUBLE, a new column), and a
    # rejected row must never be lost because its types do not match earlier rejected rows.
    con = duckdb.connect(":memory:")
    try:
        con.register("r", table)
        cols = ", ".join(f'CAST("{n.replace(chr(34), chr(34) * 2)}" AS VARCHAR) AS "{n.replace(chr(34), chr(34) * 2)}"' for n in table.schema.names)
        table = con.execute(f"SELECT {cols} FROM r").to_arrow_table()
    finally:
        con.close()
    table = table.cast(pa.schema([pa.field(n, pa.string()) for n in table.schema.names]))
    _copy_tags_to_rejected(pipeline, table.schema.names)
    path, so = resolve_target(pipeline["target_catalog"], pipeline["target_schema"], _rejected_table(pipeline))
    if _is_delta(path, so):
        existing = [f.name for f in DeltaTable(path, storage_options=so).schema().fields]
        new = [n for n in table.schema.names if n not in existing]
        if new:                                         # add the new columns first (an empty commit), then replace by file
            write_deltalake(path, pa.schema([pa.field(n, pa.string()) for n in new]).empty_table(), mode="append",
                            schema_mode="merge", storage_options=so)
        order = existing + new
        table = pa.table({n: (table.column(n) if n in table.schema.names else pa.nulls(table.num_rows, pa.string())) for n in order})
        safe = str(file_hash).replace("'", "''")
        write_deltalake(path, table, mode="overwrite", predicate=f"_source_hash = '{safe}'", storage_options=so)
    else:
        if so is None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        write_deltalake(path, table, mode="append", storage_options=so)
        table_changes.mark()                                # a new table: the editor's connection lists it at its next use
    return table.num_rows


def process_single_file(pipeline: Dict[str, Any], file_path: str, base_source_dir: str,
                        remote: Optional[Any] = None,
                        remote_conn: Optional[Dict[str, Any]] = None,
                        remote_kind: Optional[str] = None,
                        identity: Optional[Tuple[str, str]] = None,
                        local: Optional["_vol.OpenedFile"] = None) -> Dict[str, Any]:
    """
    Ingests a single file (or, with `remote` + `remote_kind`, one object of a REMOTE_SOURCES backend read in place; or,
    with `identity=(name, hash)`, a file staged from a connection source, whose checkpoint identity is the remote's,
    not the staged copy's; or, with `local`, a volume file already opened without following links, which is then read
    through its fd and never by name) into the pipeline's target Delta Lake table. Enforces schema evolution and moves corrupt
    files into _quarantine.
    """
    start_time = time.perf_counter()
    pipeline_id = pipeline["id"]
    remote_module = REMOTE_SOURCE_MAP[remote_kind] if remote is not None else None
    if remote is not None:
        file_size, file_hash, rel_path = remote.size, remote_module.fingerprint(remote), remote.rel_key
        file_path = remote.url
    elif identity is not None:
        file_size = os.stat(file_path).st_size
        rel_path, file_hash = identity
    elif local is not None:
        file_size = local.stat.st_size
        file_hash = compute_file_fingerprint(local.fd)
        rel_path = os.path.relpath(file_path, base_source_dir).replace("\\", "/")
    else:
        stat = os.stat(file_path)
        file_size = stat.st_size
        file_hash = compute_file_fingerprint(file_path)
        rel_path = os.path.relpath(file_path, base_source_dir).replace("\\", "/")

    _, ext = os.path.splitext(file_path)
    ext_lower = ext.lower().lstrip(".")

    target_path, target_so = resolve_target(pipeline["target_catalog"], pipeline["target_schema"], pipeline["target_table"])
    if target_so is None:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)

    now_iso = _utcnow().strftime("%Y-%m-%d %H:%M:%S")

    # Step 1+2: Stream the source file through DuckDB into a single Delta commit.
    # Batches flow lazily reader -> generator -> delta-rs, so memory stays bounded by BATCH_ROWS.
    # The commit happens only after the whole stream is consumed, so a bad row midway aborts atomically.
    duck_conn = duckdb.connect(":memory:")
    read_state = {"opened": False, "error": None, "rows": 0}
    # Quality checks while loading: the target's row-level rules with a when-loading action (read once per file). Without a
    # quality store there can be no rules, and web.quality (whose routes need the accounts module) is not even imported.
    qref = f"{pipeline['target_catalog']}.{pipeline['target_schema']}.{pipeline['target_table']}".lower()
    checker = None
    if os.path.exists(os.path.join(METADATA_DIR, "quality.db")):
        from web import quality as _quality, quality_load as _qload
        load_rules = _quality.load_rules(qref)
        checker = _qload.BatchCheck(load_rules) if load_rules else None
    staged = {"path": None, "writer": None, "rows": 0}
    try:
        if remote is not None:
            remote_module.configure_duckdb(duck_conn, remote_conn, remote.bucket)
        reader = _open_source_reader(duck_conn, local.path if local is not None else file_path, ext_lower)
        read_state["opened"] = True

        table_exists = _is_delta(target_path, target_so)
        ingest_mode = pipeline.get("ingest_mode", "append").lower()
        schema_evol = normalize_schema_evolution(pipeline.get("schema_evolution"))

        out_schema = reader.schema
        extra_cols: List[str] = []
        if schema_evol == "rescue":
            # A fresh (or overwritten) table has nothing to rescue against, but keeps the column for later files.
            replacing = not table_exists or ingest_mode == "overwrite"
            extra_cols = _plan_schema_policy(reader.schema.names, "" if replacing else target_path, schema_evol, target_so)
            out_schema = _rescue_schema(reader.schema, extra_cols)
        elif not (not table_exists or ingest_mode == "overwrite"):
            _plan_schema_policy(reader.schema.names, target_path, schema_evol, target_so)

        def _checked(batch):
            """The batch's good rows; rejected rows go to a staging file (bounded memory); LoadStopped stops the load."""
            if checker is None:
                return batch
            good, bad = checker.check(batch)
            if bad is not None:
                if staged["rows"] + bad.num_rows > REJECT_MAX_ROWS:
                    raise _qload.LoadStopped(f"stopped: more than {REJECT_MAX_ROWS:,} rejected rows in one file")
                n = bad.num_rows
                bad = pa.RecordBatch.from_arrays(
                    bad.columns + [pa.array([rel_path] * n, pa.string()), pa.array([file_hash] * n, pa.string()),
                                   pa.array([now_iso] * n, pa.string())],
                    names=bad.schema.names + ["_source_file", "_source_hash", "_loaded_at"])
                if staged["writer"] is None:
                    folder = os.path.join(METADATA_DIR, "autoloader_staging", pipeline_id)
                    os.makedirs(folder, exist_ok=True)
                    staged["path"] = os.path.join(folder, f".rejected-{uuid.uuid4().hex}.arrow")
                    staged["writer"] = pa.ipc.new_file(staged["path"], bad.schema)
                staged["writer"].write_batch(bad)
                staged["rows"] += n
            return good

        def _batches():
            yielded = 0
            try:
                for batch in reader:
                    read_state["rows"] += batch.num_rows
                    parts = _rescue_batch(batch, extra_cols) if schema_evol == "rescue" else [batch]
                    for part in parts:
                        good = _checked(part)
                        if good is not None and good.num_rows:
                            yielded += good.num_rows
                            yield good
                if checker is not None and table_exists and ingest_mode == "overwrite" and not yielded and checker.rows_skipped:
                    raise _qload.LoadStopped("stopped: every row of the file was rejected, and loading it would replace the table with "
                                             "nothing")
            except Exception as stream_err:
                read_state["error"] = stream_err
                raise

        source = pa.RecordBatchReader.from_batches(out_schema, _batches())

        if not table_exists or ingest_mode == "overwrite":
            write_deltalake(target_path, source, mode="overwrite", schema_mode="overwrite" if table_exists else None, storage_options=target_so)
            if not table_exists:
                table_changes.mark()                        # a new table: the editor's connection lists it at its next use
        elif ingest_mode == "append":
            write_deltalake(target_path, source, mode="append", schema_mode="merge", storage_options=target_so)
        elif ingest_mode == "merge":
            # Primary-Key Upsert
            predicate = _build_merge_predicate(_parse_merge_keys(pipeline.get("merge_keys")), out_schema.names)
            _evolve_schema_for_merge(target_path, out_schema, target_so)
            (DeltaTable(target_path, storage_options=target_so).merge(
                source=source,
                predicate=predicate,
                source_alias="source",
                target_alias="target"
            )
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute())
        else:
            raise ValueError(f"Unknown ingest mode '{ingest_mode}'.")

        rows_skipped = checker.rows_skipped if checker else 0
        rows_warned = checker.rows_warned if checker else 0
        row_count = read_state["rows"] - rows_skipped
        reject_error = None
        if staged["writer"] is not None:
            staged["writer"].close()
            staged["writer"] = None
            try:
                _write_rejected(pipeline, staged["path"], file_hash)
            except Exception as rej_err:              # the good rows are committed: the file stays loaded, the loss is reported
                logger.error(f"AutoLoader [{pipeline['name']}]: rejected rows of '{rel_path}' not saved: {rej_err}")
                reject_error = f"the rejected rows could not be saved ({type(rej_err).__name__})"
        if checker is not None and reject_error is None and staged["path"] is None:
            try:                                        # no rejected rows this time: still bring an existing rejected table's tags up to date
                rpath, rso = resolve_target(pipeline["target_catalog"], pipeline["target_schema"], _rejected_table(pipeline))
                if _is_delta(rpath, rso):
                    _copy_tags_to_rejected(pipeline, [f.name for f in DeltaTable(rpath, storage_options=rso).schema().fields])
            except Exception as tag_err:
                logger.error(f"AutoLoader [{pipeline['name']}]: tags of {_rejected_table(pipeline)} not brought up to date: {tag_err}")
        if checker is not None:
            results = checker.results()
            if reject_error:
                results.append({"rule_id": results[0]["rule_id"], "status": "ERROR", "value": rows_skipped, "message": reject_error})
            try:
                _quality.record_load_run(qref, pipeline["name"], results)
            except Exception as qerr:
                logger.error(f"AutoLoader [{pipeline['name']}]: load check of '{rel_path}' not recorded: {qerr}")
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

        # Step 3: Record Successful Checkpoint
        db = get_db()
        db.execute("""
            INSERT OR REPLACE INTO autoloader_file_history (
                pipeline_id, file_path, file_hash, file_size_bytes,
                status, rows_ingested, execution_ms, error_message, ingested_at, rows_skipped, rows_warned
            ) VALUES (?, ?, ?, ?, 'SUCCESS', ?, ?, ?, ?, ?, ?)
        """, (pipeline_id, rel_path, file_hash, file_size, row_count, elapsed_ms, reject_error, now_iso, rows_skipped, rows_warned))

        db.execute("""
            UPDATE autoloader_pipelines SET
                total_files_ingested = total_files_ingested + 1,
                total_rows_ingested = total_rows_ingested + ?,
                last_run_at = ?,
                last_error = ?,
                status = 'IDLE'
            WHERE id = ?
        """, (row_count, now_iso, reject_error, pipeline_id))
        db.commit()
        db.close()

        # Rescued columns may hold values of unknown columns (potentially personal data): flag them for review.
        if schema_evol == "rescue":
            try:
                from web.governance import tags as gov_tags
                gov_tags.set_tag(catalog=pipeline["target_catalog"], schema_name=pipeline["target_schema"],
                                 table_name=pipeline["target_table"], column_name=RESCUED_COLUMN, tag_key="sensitivity",
                                 tag_value="unclassified", actor="autoloader", source="propagated")
            except Exception as gov_err:
                logger.debug(f"Governance tag for {RESCUED_COLUMN} skipped: {gov_err}")

        # Step 4: Lineage DAG Sync (one VOLUME -> TABLE edge per pipeline, not one node per file)
        sync_pipeline_lineage(pipeline, last_file=rel_path)

        logger.info(f"AutoLoader [{pipeline['name']}]: Ingested '{rel_path}' ({row_count} rows, {elapsed_ms}ms) -> {pipeline['target_catalog']}.{pipeline['target_schema']}.{pipeline['target_table']}")

        return {
            "status": "SUCCESS",
            "file_path": rel_path,
            "rows": row_count,
            "rows_skipped": rows_skipped,
            "rows_warned": rows_warned,
            "execution_ms": elapsed_ms
        }

    except Exception as write_err:
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
        if local is not None:                                   # DuckDB read /proc/self/fd/N: name the file in what is stored and shown
            def _named(e):                                      # only the text is used from here on
                return e if e is None or local.path not in str(e) else RuntimeError(str(e).replace(local.path, rel_path))
            write_err, read_state["error"] = _named(write_err), _named(read_state["error"])
        source_err = read_state["error"] or write_err
        if checker is not None and type(read_state["error"]).__name__ == "LoadStopped":
            try:                                        # the stop is a load check result too
                _quality.record_load_run(qref, pipeline["name"], checker.results())
            except Exception as qerr:
                logger.error(f"AutoLoader [{pipeline['name']}]: load check of '{rel_path}' not recorded: {qerr}")
        stopped = type(read_state["error"]).__name__ == "LoadStopped"     # a rule's text can contain "http", "connection", ...
        remote_io = remote is not None and not stopped and _looks_like_remote_io_error(source_err)
        if (not read_state["opened"] or read_state["error"] is not None) and not remote_io:
            # The source itself is unreadable/corrupt (not a Delta problem): quarantine it and keep going.
            # (An S3 access / network / endpoint problem is not the object's fault: it is FAILED and retried instead.)
            return _quarantine_file(pipeline_id, file_path, base_source_dir, rel_path, file_hash,
                                    file_size, elapsed_ms, now_iso, read_state["error"] or write_err,
                                    remote=remote, pipeline=pipeline, remote_kind=remote_kind, local=local)
        db = get_db()
        db.execute("""
            INSERT OR REPLACE INTO autoloader_file_history (
                pipeline_id, file_path, file_hash, file_size_bytes,
                status, rows_ingested, execution_ms, error_message, ingested_at
            ) VALUES (?, ?, ?, ?, 'FAILED', 0, ?, ?, ?)
        """, (pipeline_id, rel_path, file_hash, file_size, elapsed_ms, str(write_err), now_iso))
        db.execute("UPDATE autoloader_pipelines SET last_error = ?, status = 'ERROR' WHERE id = ?", (str(write_err), pipeline_id))
        db.commit()
        db.close()

        logger.error(f"AutoLoader [{pipeline['name']}]: Failed to ingest '{rel_path}': {write_err}")
        return {
            "status": "FAILED",
            "file_path": rel_path,
            "rows": 0,
            "error": str(write_err),
            "execution_ms": elapsed_ms
        }
    finally:
        duck_conn.close()
        if checker is not None:
            checker.close()
        if staged["writer"] is not None:
            try:
                staged["writer"].close()
            except Exception:
                pass
        if staged["path"]:
            try:
                os.unlink(staged["path"])
            except FileNotFoundError:
                pass


_cycle_locks: Dict[str, threading.Lock] = {}
_cycle_locks_guard = threading.Lock()


def run_pipeline_cycle(pipeline_id: str) -> Dict[str, Any]:
    """
    Executes one ingestion cycle for a pipeline (a poll tick, a cron tick, a file event or "Run now"). A pipeline never
    runs two cycles at once: a second trigger while one is running returns {"skipped": ...} immediately, and the file
    watcher re-arms itself so a file that landed mid-scan is picked up by the next cycle.
    """
    with _cycle_locks_guard:
        lock = _cycle_locks.setdefault(pipeline_id, threading.Lock())
    if not lock.acquire(blocking=False):
        return {"pipeline_id": pipeline_id, "skipped": "a cycle is already running", "files_found": 0, "files_ingested": 0,
                "files_quarantined": 0, "rows_ingested": 0, "details": []}
    try:
        result = _run_pipeline_cycle_impl(pipeline_id)
    finally:
        lock.release()
    try:                                                    # jobs can be triggered by files arriving (web/workflow.py triggers)
        if result.get("files_ingested"):
            from web import workflow
            workflow.fire_event({"type": "autoloader", "pipeline_id": pipeline_id, "files": result["files_ingested"], "rows": result.get("rows_ingested", 0)})
    except Exception as exc:
        logger.warning(f"Could not fire job triggers for pipeline {pipeline_id}: {exc}")
    return result


def _run_remote_cycle(pipe: Dict[str, Any], kind: str, module: Any) -> Dict[str, Any]:
    """One polling cycle over an object-store prefix (S3, Azure Blob or GCS): list, skip checkpointed objects, stream each new one into Delta."""
    pipeline_id = pipe["id"]
    now_iso = _utcnow().strftime("%Y-%m-%d %H:%M:%S")
    db = get_db()
    db.execute("UPDATE autoloader_pipelines SET status = 'RUNNING', last_run_at = ? WHERE id = ?", (now_iso, pipeline_id))
    # A QUARANTINED object may still be in the bucket (the credentials could not delete it): never retry it.
    known_rows = db.execute("SELECT file_hash FROM autoloader_file_history WHERE pipeline_id = ? AND status IN ('SUCCESS', 'QUARANTINED')",
                            (pipeline_id,)).fetchall()
    known_hashes = {r[0] for r in known_rows}
    db.commit()
    db.close()

    def finish(status: str, error: Optional[str] = None, clear_error: bool = False):
        d = get_db()
        if error is not None or clear_error:
            d.execute("UPDATE autoloader_pipelines SET status = ?, last_error = ? WHERE id = ?", (status, error, pipeline_id))
        else:
            d.execute("UPDATE autoloader_pipelines SET status = ? WHERE id = ?", (status, pipeline_id))
        d.commit()
        d.close()

    try:
        conn = module.resolve_connection(pipe)
        client = module.make_client(conn)
        objects = module.list_objects(pipe, client)
    except module.SOURCE_ERROR as exc:
        logger.error(f"Ingestion pipeline {pipeline_id}: {exc}")
        finish("ERROR", str(exc))
        return {"error": str(exc), "pipeline_id": pipeline_id, "files_found": 0, "files_ingested": 0, "rows_ingested": 0}

    files_ingested = total_rows = files_quarantined = 0
    results = []
    for obj in objects:
        try:
            if module.fingerprint(obj) in known_hashes:
                continue
            res = process_single_file(pipe, obj.url, "", remote=obj, remote_conn=conn, remote_kind=kind)
            results.append(res)
            if res["status"] == "SUCCESS":
                files_ingested += 1
                total_rows += res.get("rows", 0)
                known_hashes.add(module.fingerprint(obj))
            elif res["status"] == "QUARANTINED":
                files_quarantined += 1
        except Exception as exc:
            logger.error(f"Unexpected error processing '{obj.url}': {exc}")

    failed = any(r["status"] == "FAILED" for r in results)
    finish("ERROR" if failed else ("IDLE" if pipe.get("enabled", 1) else "PAUSED"), clear_error=not failed)
    return {"pipeline_id": pipeline_id, "name": pipe["name"], "files_found": len(objects), "files_ingested": files_ingested,
            "files_quarantined": files_quarantined, "rows_ingested": total_rows, "details": results}


def _run_connection_cycle(pipe: Dict[str, Any]) -> Dict[str, Any]:
    """One polling cycle over a Connection source (HTTP file, REST API or SFTP): discover, skip checkpointed identities, stage each new
    one locally and load it through the shared `process_single_file`. The remote side is never modified."""
    pipeline_id = pipe["id"]
    now_iso = _utcnow().strftime("%Y-%m-%d %H:%M:%S")
    db = get_db()
    db.execute("UPDATE autoloader_pipelines SET status = 'RUNNING', last_run_at = ? WHERE id = ?", (now_iso, pipeline_id))
    known_hashes = {r[0] for r in db.execute("SELECT file_hash FROM autoloader_file_history WHERE pipeline_id = ? AND status IN ('SUCCESS', 'QUARANTINED')",
                                             (pipeline_id,)).fetchall()}
    db.commit()
    db.close()

    def finish(status: str, error: Optional[str] = None, clear_error: bool = False):
        d = get_db()
        if error is not None or clear_error:
            d.execute("UPDATE autoloader_pipelines SET status = ?, last_error = ? WHERE id = ?", (status, error, pipeline_id))
        else:
            d.execute("UPDATE autoloader_pipelines SET status = ? WHERE id = ?", (status, pipeline_id))
        d.commit()
        d.close()

    empty = {"pipeline_id": pipeline_id, "files_found": 0, "files_ingested": 0, "rows_ingested": 0}
    try:
        candidates = autoloader_conn.discover(pipe)
        staging = autoloader_conn.staging_dir(pipeline_id)
    except autoloader_conn.SourceError as exc:
        logger.error(f"Ingestion pipeline {pipeline_id}: {exc}")
        finish("ERROR", str(exc))
        return {**empty, "error": str(exc)}

    files_ingested = total_rows = files_quarantined = 0
    results: List[Dict[str, Any]] = []
    fetch_failed = False
    for cand in candidates:
        try:
            if cand.identity and cand.identity in known_hashes:
                continue
            local_path, content_hash = cand.fetch(staging)
            identity = cand.identity or content_hash
            if identity in known_hashes:                      # no validators from the server: known only now, by content
                os.remove(local_path)
                continue
            res = process_single_file(pipe, local_path, staging, identity=(cand.rel, identity))
            results.append(res)
            if res["status"] == "SUCCESS":
                files_ingested += 1
                total_rows += res.get("rows", 0)
                known_hashes.add(identity)
            elif res["status"] == "QUARANTINED":
                files_quarantined += 1
            if os.path.exists(local_path):
                os.remove(local_path)
        except autoloader_conn.SourceError as exc:
            fetch_failed = True
            results.append({"status": "FAILED", "file_path": cand.rel, "rows": 0, "error": str(exc)})
            logger.error(f"Ingestion pipeline {pipeline_id}: {cand.rel}: {exc}")
        except Exception as exc:
            logger.error(f"Unexpected error processing '{cand.rel}': {exc}")
    failed = fetch_failed or any(r["status"] == "FAILED" for r in results)
    err = next((r.get("error") for r in results if r["status"] == "FAILED"), None)
    finish("ERROR" if failed else ("IDLE" if pipe.get("enabled", 1) else "PAUSED"), err if failed else None, clear_error=not failed)
    return {"pipeline_id": pipeline_id, "name": pipe["name"], "files_found": len(candidates), "files_ingested": files_ingested,
            "files_quarantined": files_quarantined, "rows_ingested": total_rows, "details": results}


def _run_pipeline_cycle_impl(pipeline_id: str) -> Dict[str, Any]:
    """
    Scans the watched volume directory for new uningested files and loads them.
    """
    pipe = get_pipeline(pipeline_id)
    if not pipe:
        return {"error": "Pipeline not found"}
    kind, module = _remote_provider(pipe["source_volume_path"])
    if module is not None:
        return _run_remote_cycle(pipe, kind, module)
    if autoloader_conn.is_conn_path(pipe["source_volume_path"]):
        return _run_connection_cycle(pipe)

    try:
        source_dir = resolve_volume_posix_path(pipe["source_volume_path"])
    except Exception as e:
        return {"error": f"Invalid source volume path '{pipe['source_volume_path']}': {e}"}

    # Every folder from the warehouse down to the source is opened with O_NOFOLLOW (and created when missing, as before):
    # a source, volume or parent folder that is a symbolic link is refused, never followed.
    try:
        src_fd = _vol.open_warehouse_dir(source_dir, create=True)
    except (OSError, ValueError) as e:
        return {"error": f"Invalid source volume path '{pipe['source_volume_path']}': {e}"}
    try:
        return _scan_local_source(pipe, source_dir, src_fd)
    finally:
        os.close(src_fd)


def _scan_local_source(pipe: Dict[str, Any], source_dir: str, src_fd: int) -> Dict[str, Any]:
    pipeline_id = pipe["id"]
    pattern = pipe.get("file_pattern") or "*"
    now_iso = _utcnow().strftime("%Y-%m-%d %H:%M:%S")

    # Update status to RUNNING
    db = get_db()
    db.execute("UPDATE autoloader_pipelines SET status = 'RUNNING', last_run_at = ? WHERE id = ?", (now_iso, pipeline_id))
    # Fetch known processed hashes
    known_rows = db.execute("SELECT file_hash FROM autoloader_file_history WHERE pipeline_id = ? AND status = 'SUCCESS'", (pipeline_id,)).fetchall()
    known_hashes = {r[0] for r in known_rows}
    db.commit()
    db.close()

    # Regular files only: a symbolic link (to a file anywhere the studio can read, e.g. under .metadata, which kernels that
    # can write the volume cannot) used to be listed and LOADED into the target table. Hidden names, .tmp / .part and
    # _quarantine are skipped as before (keep in step with autoloader_watch.is_ignored_name).
    def _accept(f: str) -> bool:
        return not (f.endswith(".tmp") or f.endswith(".part")) and (pattern == "*" or fnmatch.fnmatch(f.lower(), pattern.lower()))

    discovered = []
    try:
        discovered, _ = _vol.regular_files_below(src_fd, accept=_accept)
    except Exception as scan_err:
        logger.error(f"Error scanning source directory '{source_dir}': {scan_err}")

    # Sort files by modification time so older batches are ingested first
    discovered.sort(key=lambda item: (item[1].st_mtime, item[0]))

    files_ingested = 0
    total_rows = 0
    files_quarantined = 0
    results = []

    for rel, _st in discovered:
        fpath = os.path.join(source_dir, rel)
        try:
            local = _vol.open_regular_file(src_fd, rel)
        except (OSError, ValueError) as e:
            logger.warning(f"AutoLoader [{pipe['name']}]: skipped '{rel}': {e}")
            continue
        try:
            fhash = compute_file_fingerprint(local.fd)
            if fhash in known_hashes:
                # Already processed exactly once
                continue

            res = process_single_file(pipe, fpath, source_dir, local=local)
            results.append(res)

            if res["status"] == "SUCCESS":
                files_ingested += 1
                total_rows += res.get("rows", 0)
                known_hashes.add(fhash)
            elif res["status"] == "QUARANTINED":
                files_quarantined += 1
        except Exception as e:
            logger.error(f"Unexpected error processing '{fpath}': {e}")
        finally:
            local.close()

    # Set status back to IDLE
    final_status = "IDLE" if pipe.get("enabled", 1) else "PAUSED"
    db = get_db()
    db.execute("UPDATE autoloader_pipelines SET status = ? WHERE id = ?", (final_status, pipeline_id))
    db.commit()
    db.close()

    return {
        "pipeline_id": pipeline_id,
        "name": pipe["name"],
        "files_found": len(discovered),
        "files_ingested": files_ingested,
        "files_quarantined": files_quarantined,
        "rows_ingested": total_rows,
        "details": results
    }


async def autoloader_daemon_loop():
    """
    Background daemon continuously monitoring active ingestion pipelines.
    Runs asynchronously alongside the main FastAPI web server.
    """
    logger.info("File Ingestion Background Daemon started.")
    await asyncio.to_thread(purge_legacy_lineage_nodes)
    last_run_map: Dict[str, float] = {}

    while True:
        try:
            await asyncio.to_thread(sync_watchers)
            pipelines = list_pipelines()
            now = time.time()

            for p in pipelines:
                p_id = p["id"]
                if not p.get("enabled", 1):
                    continue

                cron_expr = p.get("cron_schedule")
                if p.get("watch_enabled") and not cron_expr and get_watch_manager().is_watching(p_id):
                    # Events start cycles; this is only the low-frequency safety-net rescan (missed events, hard links,
                    # filesystems that emit none).
                    from web.autoloader_watch import sweep_seconds
                    due = (now - last_run_map.setdefault(p_id, now)) >= sweep_seconds(p)
                elif p.get("s3_events") and not cron_expr:
                    # Bucket notifications wake the pipeline (web/s3_events.py); this is only the safety-net rescan for events that were lost.
                    from web.autoloader_watch import sweep_seconds
                    due = (now - last_run_map.setdefault(p_id, now)) >= sweep_seconds(p)
                elif cron_expr:
                    # Scheduled pipelines run when a cron tick (UTC) has elapsed since the last run in the DB.
                    try:
                        due = cron_is_due(cron_expr, p.get("last_run_at") or p.get("created_at"), _utcnow())
                    except Exception as cron_err:
                        logger.error(f"Ingestion pipeline {p_id}: bad cron '{cron_expr}': {cron_err}")
                        continue
                else:
                    interval = max(5, int(p.get("poll_interval_seconds", 10)))
                    due = (now - last_run_map.get(p_id, 0.0)) >= interval

                if due:
                    last_run_map[p_id] = now
                    # Run cycle in background thread to avoid blocking asyncio event loop
                    await asyncio.to_thread(run_pipeline_cycle, p_id)

        except asyncio.CancelledError:
            logger.info("File Ingestion daemon stopped gracefully.")
            break
        except Exception as e:
            logger.error(f"Error in File Ingestion daemon loop: {e}", exc_info=True)

        await asyncio.sleep(5)


DEMO_SEEDED = 1          # PRAGMA user_version of autoloader.db once the demo was offered


def seed_demo_pipeline():
    """Gives a new warehouse a demo volume and ingestion pipeline, once: what a user deleted does not come back at the next start."""
    from web.volumes import create_volume, upload_file_to_volume, list_volumes

    existing_pipes = list_pipelines()
    conn = get_db()
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= DEMO_SEEDED:
            return
        conn.execute(f"PRAGMA user_version = {DEMO_SEEDED}")
        conn.commit()
    finally:
        conn.close()
    if existing_pipes:                                      # a warehouse in use from before this mark
        return

    if not any(v.get("name") == "iot_stream" for v in list_volumes(catalog="warehouse", schema="raw")):
        create_volume(
            catalog="warehouse",
            schema="raw",
            name="iot_stream",
            description="Incoming raw IoT sensor telemetry streams (CSV, JSON, Parquet).",
            owner="admin"
        )

    create_pipeline({
        "name": "IoT Sensor Telemetry Ingestion",
        "description": "Continuously streams incoming sensor CSV files into the bronze Delta table with automatic schema evolution.",
        "source_volume_path": "/Volumes/warehouse/raw/iot_stream",
        "file_pattern": "*.csv",
        "target_catalog": "warehouse",
        "target_schema": "dbo",
        "target_table": "bronze_iot_telemetry",
        "ingest_mode": "append",
        "schema_evolution": "addNewColumns",
        "poll_interval_seconds": 10,
        "enabled": True
    })

    # Add initial sample batch CSV file into the volume
    sample_csv = (
        "device_id,sensor_type,temperature,humidity,recorded_at\n"
        "dev_101,thermal,23.5,45.2,2026-09-20 00:01:00\n"
        "dev_102,pressure,24.1,44.8,2026-09-20 00:01:05\n"
        "dev_103,vibration,22.8,46.1,2026-09-20 00:01:10\n"
        "dev_104,thermal,25.2,43.9,2026-09-20 00:01:15\n"
        "dev_105,acoustic,23.9,45.0,2026-09-20 00:01:20\n"
    )
    upload_file_to_volume(
        catalog="warehouse",
        schema="raw",
        volume_name="iot_stream",
        filename="iot_batch_001.csv",
        content_bytes=sample_csv.encode("utf-8")
    )

    logger.info("Successfully seeded demo ingestion pipeline and sample volume files.")
