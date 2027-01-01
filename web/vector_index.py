"""
Search indexes for vector search (design docs/superpowers/specs/2026-12-27-vector-search-design.md).

One index per (table, text column): the column's distinct texts embedded by an allowlisted model on the local model server
(`ai_llm.embed`), stored as `(h = sha256 of the text, v = the vector)` in `.metadata/vector_index/<id>.parquet` (root-only, never a catalog
table: vectors can be turned back into approximate text). Definitions live in `.metadata/vector.db`.

Built and refreshed AS THE OWNER (whoever created or last rebuilt it) through the gateway: the owner's masks and row filters apply; a
column masked for the owner cannot be indexed, and a mask that starts to apply later, or an owner without access, makes the index not
searchable until someone who manages the catalog rebuilds it. `refresh_tick` (every 30 s) refreshes an index when the table's Delta
version or the owner's governance state moved; only texts not yet in the index are embedded, texts no longer present are dropped. A
failed refresh keeps the previous index searchable. Search itself is web/vector_search_sql.py.
"""
import datetime
import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException

from web.auth import get_current_user

logger = logging.getLogger("localspark.vector_index")

OWNER_ROLES = ("admin", "power_user", "user")
TEXT_TYPES = ("VARCHAR", "TEXT", "STRING")
_LOCK = threading.Lock()
_THREADS: Dict[str, threading.Thread] = {}


class VectorIndexError(Exception):
    """A reason the user may read (names no value from the table)."""


class Conflict(VectorIndexError):
    pass


class _OwnerLost(VectorIndexError):
    """The owner cannot index the column any more: not searchable until a rebuild."""


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def max_rows() -> int:
    return _env_int("VECTOR_INDEX_MAX_ROWS", 250000)


def max_chars() -> int:
    return _env_int("VECTOR_TEXT_MAX_CHARS", 8000)


def batch_size() -> int:
    return _env_int("VECTOR_EMBED_BATCH", 64)


def _wh() -> str:
    return os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse")


def _db_path() -> str:
    return os.path.join(_wh(), ".metadata", "vector.db")


def _dir() -> str:
    return os.path.join(_wh(), ".metadata", "vector_index")


def file_of(index_id: str) -> str:
    return os.path.join(_dir(), f"{index_id}.parquet")


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    os.makedirs(_dir(), exist_ok=True)
    os.chmod(_dir(), 0o700)
    with _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS vector_indexes (
            id TEXT PRIMARY KEY, catalog TEXT NOT NULL, schema_name TEXT NOT NULL, table_name TEXT NOT NULL, column_name TEXT NOT NULL,
            model TEXT NOT NULL, dim INTEGER, owner TEXT NOT NULL, state TEXT NOT NULL, searchable INTEGER NOT NULL DEFAULT 0,
            owner_lost INTEGER NOT NULL DEFAULT 0, texts INTEGER, delta_version INTEGER, gov_state TEXT, created_at TEXT, built_at TEXT,
            refreshed_at TEXT, error TEXT, progress_done INTEGER, progress_total INTEGER,
            UNIQUE (catalog, schema_name, table_name, column_name))""")
        if "next_try_at" not in {r[1] for r in c.execute("PRAGMA table_info(vector_indexes)")}:
            c.execute("ALTER TABLE vector_indexes ADD COLUMN next_try_at TEXT")


def retry_seconds() -> int:
    try:
        return max(0, int(os.getenv("VECTOR_INDEX_RETRY_SECONDS", "") or 300))     # 0 = retry at the next tick
    except ValueError:
        return 300


def _later() -> str:
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=retry_seconds())).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(index_id: str) -> Optional[Dict[str, Any]]:
    with _conn() as c:
        r = c.execute("SELECT * FROM vector_indexes WHERE id = ?", (index_id,)).fetchone()
    return _plain(r) if r else None


def _plain(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    d["schema"], d["table"], d["column"] = d.pop("schema_name"), d.pop("table_name"), d.pop("column_name")
    d["searchable"], d["owner_lost"] = bool(d["searchable"]), bool(d["owner_lost"])
    d["ref"] = f"{d['catalog']}.{d['schema']}.{d['table']}"
    d["progress"] = {"done": d.pop("progress_done") or 0, "total": d.pop("progress_total") or 0}
    return d


def _update(index_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE vector_indexes SET {cols} WHERE id = ?", (*fields.values(), index_id))


def get(index_id: Optional[str]) -> Optional[Dict[str, Any]]:
    return _row(index_id) if index_id else None


def find(ref: str, column: str) -> Optional[Dict[str, Any]]:
    cat, sch, tbl = parse_ref(ref)
    with _conn() as c:
        r = c.execute("SELECT * FROM vector_indexes WHERE catalog = ? AND schema_name = ? AND table_name = ? AND lower(column_name) = ?",
                      (cat, sch, tbl, str(column or "").lower())).fetchone()
    return _plain(r) if r else None


def all_searchable() -> List[Dict[str, Any]]:
    if not os.path.exists(_db_path()):
        return []
    with _conn() as c:
        return [_plain(r) for r in c.execute("SELECT * FROM vector_indexes WHERE searchable = 1 ORDER BY catalog, schema_name, "
                                             "table_name, column_name").fetchall()]


def indexes_of(ref: str) -> List[Dict[str, Any]]:
    cat, sch, tbl = parse_ref(ref)
    with _conn() as c:
        rows = c.execute("SELECT * FROM vector_indexes WHERE catalog = ? AND schema_name = ? AND table_name = ? ORDER BY column_name",
                         (cat, sch, tbl)).fetchall()
    return [_plain(r) for r in rows]


def parse_ref(ref: str) -> Tuple[str, str, str]:
    parts = str(ref or "").strip().lower().split(".")
    if len(parts) != 3 or not all(parts) or any(len(p) > 128 or not all(ch.isalnum() or ch in "_-" for ch in p) for p in parts):
        raise VectorIndexError("name the table as catalog.schema.table")
    return parts[0], parts[1], parts[2]


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def table_sql(ref: str) -> str:
    return ".".join(_quote(p) for p in parse_ref(ref))


def text_hash(text: str) -> str:
    """The key of a text, as DuckDB's sha256(varchar) writes it (search joins the table on it)."""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- owner, connection, governance

def _owner_account(name: str) -> Dict[str, Any]:
    from web import auth
    user = auth.get_user_by_username(name) if name else None
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at") or user.get("role") not in OWNER_ROLES:
        raise _OwnerLost("the index's owner has no active studio account")
    return user


def _open_connection():
    """A fresh read-only connection with every catalog attached (background work, never the shared one)."""
    import duckrun
    from web.warehouses import apply_warehouse_limits, sync_catalogs_with_duckrun
    duck = duckrun.connect(_wh(), read_only=True)
    sync_catalogs_with_duckrun(duck)
    apply_warehouse_limits(duck, None)
    from web.governance import gateway
    gateway.ensure_masks(duck)
    return duck


def _governed(sql: str, user: Dict[str, Any], cur, client: str = "vector_index") -> str:
    from web.permissions import enforce_sql_permissions
    from web.governance import gateway
    try:
        enforce_sql_permissions(sql, user, action="READ")
    except HTTPException as exc:
        raise _OwnerLost(str(exc.detail)) from None
    governed = gateway.govern_sql(sql, user, client=client, con=cur)
    if governed.blocked:
        raise _OwnerLost(f"blocked by governance: {governed.blocked}")
    return governed.sql


def table_columns(ref: str, user: Dict[str, Any], cur) -> Dict[str, str]:
    """name -> type as `user` sees the table (governed). LookupError for a table they cannot read or that does not exist."""
    from web import table_access
    cat, sch, tbl = parse_ref(ref)
    if not table_access.can_access_table(user, cat, sch, tbl, "READ"):
        raise LookupError(ref)
    try:
        governed = _governed(f"SELECT * FROM {table_sql(ref)} LIMIT 0", user, cur)
        return {r[0]: str(r[1]) for r in cur.execute(f"DESCRIBE {governed}").fetchall()}
    except _OwnerLost:
        raise
    except Exception:
        raise LookupError(ref) from None


def masked_for(ref: str, columns: Dict[str, str], user: Dict[str, Any]) -> set:
    from web.governance import policies
    cat, sch, tbl = parse_ref(ref)
    return {m.column.lower() for m in policies.masks_for_table(
        cat, sch, tbl, [{"column": k, "type": v} for k, v in columns.items()], policies.Principal.from_user(user))}


def _delta_path(ref: str, cur) -> str:
    from web import time_travel_sql
    try:
        path = time_travel_sql._table_path(parse_ref(ref), cur)
    except time_travel_sql.TimeTravelError:
        raise VectorIndexError("search indexes need a Delta table of a local catalog") from None
    if "/.metadata/remote_logs/" in path or "://" in path:
        raise VectorIndexError("search indexes need a Delta table of a local catalog (not one in a bucket)")
    return path


def _delta_version(path: str) -> int:
    from deltalake import DeltaTable
    return int(DeltaTable(path).version())


def gov_state(user: Dict[str, Any]) -> str:
    """Everything that decides what the owner reads: the governance version, the owner's role, groups, grants and attributes."""
    from web import auth
    from web.governance import policies, store
    groups = sorted(policies.Principal.from_user(user).groups or [])
    ids = [user.get("username")] + [f"group:{g}" for g in groups]
    c = auth.get_db_connection()
    try:
        grants = [tuple(r) for r in c.execute(
            "SELECT principal_type, principal_id, resource_type, resource_id, permission FROM resource_grants WHERE "
            "(principal_type = 'user' AND principal_id IN (?, ?)) OR (principal_type = 'group' AND principal_id IN (%s)) ORDER BY 1, 2, 3, 4, 5"
            % (",".join("?" * len(groups)) or "''"), (user.get("username"), str(user.get("id")), *groups))]
        cats = [tuple(r) for r in c.execute("SELECT user_id, catalog_id, permission FROM catalog_permissions WHERE user_id IN (%s) "
                                            "ORDER BY 1, 2, 3" % ",".join("?" * len(ids)), ids)]
    finally:
        c.close()
    g = store.get_db()
    try:
        attrs = [tuple(r) for r in g.execute(
            "SELECT principal_type, principal_value, attribute_key, attribute_value FROM principal_attributes WHERE "
            "(principal_type = 'user' AND principal_value = ?) OR (principal_type = 'role' AND principal_value = ?) "
            "OR (principal_type = 'group' AND principal_value IN (%s)) ORDER BY 1, 2, 3, 4" % (",".join("?" * len(groups)) or "''"),
            (user.get("username"), user.get("role"), *groups))]
    finally:
        g.close()
    raw = json.dumps({"version": store.get_version(), "role": user.get("role"), "groups": groups, "grants": grants, "catalogs": cats,
                      "attributes": attrs}, default=str, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------------------------------------------------------------- the vectors

def load_vectors(index_id: str):
    """(hashes, matrix): the index's texts and their vectors, each row scaled to length 1 (cosine = dot product)."""
    import numpy as np
    import pyarrow.parquet as pq
    path = file_of(index_id)
    if not os.path.isfile(path):
        return [], np.zeros((0, 0), dtype=np.float32)
    t = pq.read_table(path)
    hashes = t.column("h").to_pylist()
    if not hashes:
        return [], np.zeros((0, 0), dtype=np.float32)
    matrix = _matrix(t.column("v"), len(hashes))
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return hashes, matrix / norms


def _matrix(column, rows: int):
    """The vectors of a list<float32> column as one float32 numpy block (rows x dim), without Python lists."""
    import numpy as np
    import pyarrow as pa
    arr = column.combine_chunks() if hasattr(column, "combine_chunks") else column
    flat = arr.flatten().to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
    if rows == 0:
        return np.zeros((0, 0), dtype=np.float32)
    return flat.reshape(rows, flat.size // rows)


def _write(index_id: str, hashes: List[str], vectors: List[List[float]], dim: int) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    os.makedirs(_dir(), exist_ok=True)
    import numpy as np
    block = np.asarray(vectors, dtype=np.float32).reshape(len(hashes), dim) if hashes else np.zeros((0, dim), dtype=np.float32)
    table = pa.table({"h": pa.array(hashes, pa.string()),
                      "v": pa.FixedSizeListArray.from_arrays(pa.array(block.reshape(-1), pa.float32()), dim)})
    tmp = os.path.join(_dir(), f".{index_id}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        pq.write_table(table, f)
    os.replace(tmp, file_of(index_id))


def _existing(index_id: str) -> Dict[str, Any]:
    import pyarrow.parquet as pq
    path = file_of(index_id)
    if not os.path.isfile(path):
        return {}
    t = pq.read_table(path)
    hashes = t.column("h").to_pylist()
    return dict(zip(hashes, _matrix(t.column("v"), len(hashes)))) if hashes else {}


# ---------------------------------------------------------------- build and refresh

def _build(index_id: str, full: bool = False) -> None:
    """(Re)build or refresh an index; records the outcome on its row, never raises."""
    from web import ai_llm
    ix = _row(index_id)
    if not ix:
        return
    had_file = os.path.isfile(file_of(index_id)) and not full and ix["searchable"]
    _update(index_id, state="refreshing" if had_file else "building", progress_done=0, progress_total=0)
    duck = None
    try:
        owner = _owner_account(ix["owner"])
        duck = _open_connection()
        cur = duck.con.cursor()
        ref, col = ix["ref"], ix["column"]
        try:
            cols = table_columns(ref, owner, cur)
        except LookupError:
            raise _OwnerLost("the index's owner can no longer read the table") from None
        real = next((k for k in cols if k.lower() == col.lower()), None)
        if real is None:
            raise _OwnerLost("the column is no longer in the table")
        if real.lower() in masked_for(ref, cols, owner):
            raise _OwnerLost("the column is masked for the index's owner")
        path = _delta_path(ref, cur)
        version, state = _delta_version(path), gov_state(owner)
        qc = _quote(real)
        base = f"SELECT DISTINCT CAST({qc} AS VARCHAR) AS t FROM {table_sql(ref)} WHERE {qc} IS NOT NULL AND CAST({qc} AS VARCHAR) <> ''"
        count = cur.execute(f"SELECT count(*) FROM ({_governed(base, owner, cur)})").fetchone()[0]
        if count > max_rows():
            raise VectorIndexError(f"the column has {count} distinct texts, more than the {max_rows()} an index may hold "
                                   f"(VECTOR_INDEX_MAX_ROWS)")
        texts = [r[0] for r in cur.execute(_governed(base, owner, cur)).fetchall()]
        keep = {} if full else _existing(index_id)
        wanted = {text_hash(t): t for t in texts}
        old_dim = len(next(iter(keep.values()))) if keep else None
        todo = [(h, t) for h, t in wanted.items() if h not in keep]
        _update(index_id, progress_done=0, progress_total=len(todo))
        vectors = {h: keep[h] for h in wanted if h in keep}
        dim = old_dim
        done = 0
        for start in range(0, len(todo), batch_size()):
            part = todo[start:start + batch_size()]
            got = ai_llm.embed(ix["model"], [t[:max_chars()] for _, t in part], user=owner, feature="vector_index")
            if dim is None:
                dim = len(got[0])
            if len(got[0]) != dim:
                _update(index_id, state="stale", searchable=0, error="the model's vectors changed size: rebuild the index")
                return
            vectors.update({h: v for (h, _), v in zip(part, got)})
            done += len(part)
            _update(index_id, progress_done=done)
        hashes = sorted(vectors)
        if _row(index_id) is None:
            return                            # deleted while it was built: write nothing
        _write(index_id, hashes, [vectors[h] for h in hashes], dim or 1)
        if _row(index_id) is None:            # deleted while the file was written
            try:
                os.unlink(file_of(index_id))
            except FileNotFoundError:
                pass
            return
        now = _now()
        _update(index_id, state="ready", searchable=1, owner_lost=0, texts=len(hashes), dim=dim, delta_version=version, gov_state=state,
                error=None, refreshed_at=now, next_try_at=None, **({"built_at": now} if full or not had_file else {}))
    except _OwnerLost as exc:
        _update(index_id, state="error", searchable=0, owner_lost=1, error=str(exc))
    except (VectorIndexError, ai_llm.AiQueryError) as exc:
        _update(index_id, state="error", searchable=1 if had_file else 0, error=str(exc), next_try_at=_later())
    except Exception as exc:
        logger.warning("vector index %s: %s", index_id, type(exc).__name__)
        _update(index_id, state="error", searchable=1 if had_file else 0, error=f"the index could not be built ({type(exc).__name__})",
                next_try_at=_later())
    finally:
        if duck is not None:
            try:
                duck.close()
            except Exception:
                pass


def _start(index_id: str, full: bool = False, before=None) -> bool:
    """Starts a build unless one runs; `before` (under the same lock) prepares the row. False = one was running, nothing done."""
    with _LOCK:
        t = _THREADS.get(index_id)
        if t and t.is_alive():
            return False
        if before is not None:
            before()
        t = threading.Thread(target=_build, args=(index_id, full), daemon=True, name=f"vector-index-{index_id}")
        _THREADS[index_id] = t
        t.start()
        return True


def wait_idle(index_id: Optional[str], timeout: float = 60) -> None:
    t = _THREADS.get(index_id or "")
    if t:
        t.join(timeout)


def _needs_refresh(ix: Dict[str, Any], cur) -> bool:
    try:
        owner = _owner_account(ix["owner"])
        version = _delta_version(_delta_path(ix["ref"], cur))
        return version != ix["delta_version"] or gov_state(owner) != ix["gov_state"]
    except Exception:
        return True                      # let the build record why


def refresh_tick() -> None:
    """Refresh every index whose table or owner's governance state moved (owner-lost ones wait for a rebuild)."""
    with _conn() as c:
        rows = [_plain(r) for r in c.execute("SELECT * FROM vector_indexes").fetchall()]
    now = _now()
    todo = [ix for ix in rows if not ix["owner_lost"] and ix["state"] not in ("building", "refreshing", "stale")
            and not (ix.get("next_try_at") and ix["next_try_at"] > now)          # a failed one waits VECTOR_INDEX_RETRY_SECONDS
            and not ((_THREADS.get(ix["id"]) or threading.Thread()).is_alive())]
    if not todo:
        return
    duck = _open_connection()                 # one connection for the whole tick
    try:
        cur = duck.con.cursor()
        for ix in todo:
            if _needs_refresh(ix, cur):
                _start(ix["id"])
    finally:
        try:
            duck.close()
        except Exception:
            pass


async def refresh_loop() -> None:
    import asyncio
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(refresh_tick)
        except Exception as exc:
            logger.warning("vector index refresh: %s", exc)


def recover_on_start() -> None:
    """A build interrupted by a restart: back to a state the loop picks up."""
    with _conn() as c:
        c.execute("UPDATE vector_indexes SET state = CASE WHEN searchable = 1 THEN 'ready' ELSE 'error' END, "
                  "error = CASE WHEN searchable = 1 THEN error ELSE 'the build was interrupted: rebuild the index' END, delta_version = -1 "
                  "WHERE state IN ('building', 'refreshing')")


# ---------------------------------------------------------------- actions

def _may_manage(user: Dict[str, Any], catalog: str) -> None:
    from web.permissions import can_user_manage_catalog
    if not can_user_manage_catalog(user, catalog):
        raise PermissionError("Only someone who manages this catalog can change its search indexes")


def allowed_models() -> List[str]:
    """The embedding models an index may use: the ticked embedding models of the local servers (web/llm_catalogue.py), by alias,
    plus the old bare names that still resolve (indexes made before the catalogue)."""
    from web import llm_catalogue, llm_settings
    cfg = llm_settings.load_llm_config()
    return [e.alias for e in llm_catalogue.entries(cfg, "embedding") if e.server.get("type") not in llm_catalogue.CLOUD_TYPES]


def model_allowed(name: str) -> bool:
    """A model an index may be built with: an offered embedding model by alias, or an old bare name that still resolves."""
    from web import llm_catalogue
    try:
        return llm_catalogue.resolve(name, "embedding").server.get("type") not in llm_catalogue.CLOUD_TYPES
    except llm_catalogue.UnknownModel:
        return False


def create(user: Dict[str, Any], ref: str, column: str, model: str) -> Dict[str, Any]:
    cat, sch, tbl = parse_ref(ref)
    ref = f"{cat}.{sch}.{tbl}"
    _may_manage(user, cat)
    if not model_allowed(model):
        raise VectorIndexError("choose one of the embedding models allowed in Platform Settings")
    duck = _open_connection()
    try:
        cur = duck.con.cursor()
        cols = table_columns(ref, user, cur)
        real = next((k for k in cols if k.lower() == str(column or "").lower()), None)
        if real is None:
            raise VectorIndexError(f"the table has no column '{column}'")
        if cols[real].upper() not in TEXT_TYPES:
            raise VectorIndexError("a search index needs a text column")
        if real.lower() in masked_for(ref, cols, user):
            raise VectorIndexError("the column is masked for you: it cannot be indexed")
        _delta_path(ref, cur)
    finally:
        duck.close()
    index_id = f"vix_{uuid.uuid4().hex[:12]}"
    try:
        with _conn() as c:
            c.execute("INSERT INTO vector_indexes (id, catalog, schema_name, table_name, column_name, model, owner, state, created_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, 'building', ?)", (index_id, cat, sch, tbl, real, model, user["username"], _now()))
    except sqlite3.IntegrityError:
        raise Conflict("this column has a search index already") from None
    _audit(user, "VECTOR_INDEX_CREATE", {"index": index_id, "table": ref, "column": real, "model": model})
    _start(index_id, full=True)
    return get(index_id)


def _index_for(user: Dict[str, Any], index_id: str) -> Dict[str, Any]:
    from web import table_access
    ix = get(index_id)
    if not ix or not table_access.can_access_table(user, ix["catalog"], ix["schema"], ix["table"], "READ"):
        raise LookupError(index_id)
    return ix


def delete(user: Dict[str, Any], index_id: str) -> Dict[str, Any]:
    ix = _index_for(user, index_id)
    _may_manage(user, ix["catalog"])
    _remove(index_id)
    _audit(user, "VECTOR_INDEX_DELETE", {"index": index_id, "table": ix["ref"], "column": ix["column"]})
    return {"success": True}


def rebuild(user: Dict[str, Any], index_id: str) -> Dict[str, Any]:
    ix = _index_for(user, index_id)
    _may_manage(user, ix["catalog"])
    if not _start(index_id, full=True, before=lambda: _update(index_id, owner=user["username"], owner_lost=0, error=None, next_try_at=None)):
        raise Conflict("the index is being built already")
    _audit(user, "VECTOR_INDEX_REBUILD", {"index": index_id, "table": ix["ref"], "column": ix["column"]})
    return get(index_id)


def _remove(index_id: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM vector_indexes WHERE id = ?", (index_id,))
    try:
        os.unlink(file_of(index_id))
    except FileNotFoundError:
        pass


def purge(catalog: str, schema: Optional[str] = None, table: Optional[str] = None) -> None:
    """A dropped table's (or catalog's) indexes and their files."""
    if not os.path.exists(_db_path()):
        return
    sql, args = "SELECT id FROM vector_indexes WHERE catalog = ?", [str(catalog).lower()]
    if schema is not None:
        sql, args = sql + " AND schema_name = ?", args + [str(schema).lower()]
    if table is not None:
        sql, args = sql + " AND table_name = ?", args + [str(table).lower()]
    with _conn() as c:
        ids = [r[0] for r in c.execute(sql, args).fetchall()]
    for i in ids:
        _remove(i)


def _audit(user: Dict[str, Any], action: str, detail: Dict[str, Any]) -> None:
    try:
        from web.governance import store
        c = store.get_db()
        try:
            store.write_audit(c, user.get("username") or "?", action, detail.get("table"), detail)
            c.commit()
        finally:
            c.close()
    except Exception as exc:
        logger.warning("vector index audit: %s", exc)


def show_counts(ref: str, user: Dict[str, Any]) -> bool:
    """Counts and errors are taken over the owner's view: shown to catalog managers and to readers no mask or row filter applies to."""
    from web.permissions import can_user_manage_catalog
    from web.governance import policies, row_filters
    cat, sch, tbl = parse_ref(ref)
    if can_user_manage_catalog(user, cat):
        return True
    try:
        from deltalake import DeltaTable
        from web import time_travel_sql  # noqa: F401
        duck = _open_connection()
        try:
            path = _delta_path(ref, duck.con.cursor())
        finally:
            duck.close()
        cols = [{"column": f.name, "type": str(f.type)} for f in DeltaTable(path).schema().fields]
        principal = policies.Principal.from_user(user)
        return not policies.masks_for_table(cat, sch, tbl, cols, principal) and not row_filters.filters_for_table(cat, sch, tbl, cols, principal)
    except Exception:
        return False


def view(ix: Dict[str, Any], counts: bool) -> Dict[str, Any]:
    out = {k: ix[k] for k in ("id", "column", "model", "state", "searchable", "owner", "built_at", "refreshed_at")}
    out["needs_rebuild"] = ix["owner_lost"] or ix["state"] == "stale"
    if counts:
        out.update(texts=ix["texts"], error=ix["error"], progress=ix["progress"], dim=ix["dim"])
    return out


def list_for(user: Dict[str, Any], ref: str) -> Dict[str, Any]:
    from web import table_access
    from web.permissions import can_user_manage_catalog
    cat, sch, tbl = parse_ref(ref)
    if not table_access.can_access_table(user, cat, sch, tbl, "READ"):
        raise LookupError(ref)
    ref = f"{cat}.{sch}.{tbl}"
    counts = show_counts(ref, user)
    return {"indexes": [view(ix, counts) for ix in indexes_of(ref)], "can_manage": can_user_manage_catalog(user, cat),
            "models": allowed_models()}


# ---------------------------------------------------------------- routes

router = APIRouter(tags=["vector-search"])


async def _http(fn, *args):
    import asyncio
    try:
        return await asyncio.to_thread(fn, *args)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=404, detail="Not found")
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except VectorIndexError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/vector-indexes/models")
async def vector_models(user: Dict[str, Any] = Depends(get_current_user)):
    return {"models": await _http(allowed_models)}


@router.post("/api/vector-indexes/test-model")
async def vector_test_model(payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(get_current_user)):
    """Admin: embeds one word with the model name as typed (saved or not: testing allows nothing) and answers the vector's length."""
    from web import ai_llm, llm_settings
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can test the embedding models")
    try:
        model = llm_settings.clean_ai_query_models([(payload or {}).get("model") or ""])[0]
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Give the embedding model's name (1 to 200 printable characters)")

    def work():
        try:
            return {"dimension": len(ai_llm.embed(model, ["hello"], timeout=60, any_model=True, user=user, feature="embedding_test")[0])}
        except ai_llm.AiQueryError as exc:
            raise VectorIndexError(str(exc)) from None
    return await _http(work)


@router.get("/api/vector-indexes/{catalog}/{schema}/{table}")
async def vector_list(catalog: str, schema: str, table: str, user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(list_for, user, f"{catalog}.{schema}.{table}")


@router.post("/api/vector-indexes/{catalog}/{schema}/{table}")
async def vector_create(catalog: str, schema: str, table: str, payload: Dict[str, Any] = Body(...),
                        user: Dict[str, Any] = Depends(get_current_user)):
    ref = f"{catalog}.{schema}.{table}"

    def work():
        ix = create(user, ref, str((payload or {}).get("column") or ""), str((payload or {}).get("model") or ""))
        return view(ix, True)
    return await _http(work)


@router.delete("/api/vector-indexes/{index_id}")
async def vector_delete(index_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(delete, user, index_id)


@router.post("/api/vector-indexes/{index_id}/rebuild")
async def vector_rebuild(index_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(lambda: view(rebuild(user, index_id), True))
