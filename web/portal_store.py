"""
The supplier portal's store (proposals/supplier-portal.md §6, §7, §10): `portal.db` in `$WAREHOUSE_DIR/.metadata/` with the
audiences' schema slugs, the dataset definitions with their release state, the builds of their copies, and the append-only audit
trail; plus the `portal` catalog the copies live in.

* `portal_audit` cannot be changed or emptied: SQLite triggers abort every UPDATE and DELETE, and no code path tries. Each row is
  mirrored into `governance_audit` (action `PORTAL_<EVENT>`) for the existing audit views.
* The `portal` catalog is read-only and lives in `$WAREHOUSE_DIR/.portal` (root-only, like `.metadata`; `harden_permissions`
  never opens it to the data group), so a notebook kernel cannot read or alter a copy on disk. Only the release builds write it
  (web/portal_build.py, directly through delta-rs); SQL that would write it is refused for everyone (`permissions`).
* Grants naming `portal.*` are guarded (`check_portal_grant`): only an audience's own group, only SELECT, only on its own schema
  (or a table in it); no catalog-level permission on `portal` at all.
"""

import datetime
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger("localspark.portal_store")

CATALOG_ID = "portal"
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
DEFAULT_ROW_CAP = 100_000
MAX_ROW_CAP = 1_000_000
DEFAULT_SCHEDULE = "0 6 * * *"
STATES = ("draft", "pending_review", "approved", "published", "needs_reapproval", "withdrawn")


def _wh() -> str:
    return os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")


def db_path() -> str:
    return os.path.join(_wh(), ".metadata", "portal.db")


def catalog_path() -> str:
    return os.path.join(_wh(), ".portal")


def _now() -> int:
    return int(time.time())


def _conn() -> sqlite3.Connection:
    """portal.db; read-only in the supplier portal's process (DKW_STUDIO_DATA_READONLY): it writes its audit rows to its own outbox."""
    from web.secrets_store import connect_sqlite, studio_data_readonly
    if not studio_data_readonly():
        os.makedirs(os.path.dirname(db_path()), exist_ok=True)
    c = connect_sqlite(db_path(), timeout=30)
    c.row_factory = sqlite3.Row
    return c


_OLD_UNIQUE = re.compile(r",\s*UNIQUE\s*\(\s*audience_group_id\s*,\s*name\s*\)", re.I)


def _migrate_dataset_names(c: sqlite3.Connection) -> None:
    """An older portal.db has UNIQUE(audience_group_id, name) over withdrawn datasets too, so a withdrawn name could never be used again.
    SQLite cannot drop a constraint: the table is rebuilt from its own stored DDL without it, in one transaction (the studio and the
    portal may both get here: the second finds it done)."""
    def ddl():
        r = c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'portal_datasets'").fetchone()
        return r[0] if r else ""
    if not _OLD_UNIQUE.search(ddl()):
        return
    c.commit()
    c.execute("BEGIN IMMEDIATE")                              # Python's sqlite3 opens no transaction for DDL by itself
    try:
        sql = ddl()
        if _OLD_UNIQUE.search(sql):
            new = re.sub(r"^CREATE TABLE\s+\"?portal_datasets\"?", "CREATE TABLE portal_datasets_new", _OLD_UNIQUE.sub("", sql), count=1)
            cols = ", ".join(r[1] for r in c.execute("PRAGMA table_info(portal_datasets)").fetchall())
            c.execute(new)
            c.execute(f"INSERT INTO portal_datasets_new ({cols}) SELECT {cols} FROM portal_datasets")
            if c.execute("SELECT (SELECT count(*) FROM portal_datasets) - (SELECT count(*) FROM portal_datasets_new)").fetchone()[0] != 0:
                raise RuntimeError("portal_datasets could not be copied completely")
            c.execute("DROP TABLE portal_datasets")
            c.execute("ALTER TABLE portal_datasets_new RENAME TO portal_datasets")
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise


def init_portal_db() -> None:
    from web.secrets_store import studio_data_readonly
    if studio_data_readonly():
        return
    c = _conn()
    try:
        with c:
            c.execute("""CREATE TABLE IF NOT EXISTS portal_audiences (group_id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS portal_datasets (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, audience_group_id TEXT NOT NULL, source_sql TEXT NOT NULL, columns TEXT NOT NULL,
                row_cap INTEGER NOT NULL, schedule TEXT NOT NULL, downloadable INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'draft',
                submitted_by TEXT, submitted_at INTEGER, decided_by TEXT, decided_at INTEGER, gdpr_ref TEXT,
                approved_profile TEXT, approved_hash TEXT, pending_profile TEXT, pending_hash TEXT,
                created_by TEXT, created_at INTEGER NOT NULL, updated_at INTEGER)""")
            if "reminded_at" not in {r[1] for r in c.execute("PRAGMA table_info(portal_datasets)")}:   # last review reminder (web/portal_notify.py)
                c.execute("ALTER TABLE portal_datasets ADD COLUMN reminded_at INTEGER")
            _migrate_dataset_names(c)
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_portal_datasets_live_name ON portal_datasets(audience_group_id, name) WHERE state != 'withdrawn'")
            c.execute("""CREATE TABLE IF NOT EXISTS portal_builds (
                id INTEGER PRIMARY KEY AUTOINCREMENT, dataset_id TEXT NOT NULL, started_at INTEGER NOT NULL, finished_at INTEGER,
                status TEXT NOT NULL, rows INTEGER, delta_version INTEGER, gov_version INTEGER, state_hash TEXT, source_hash TEXT,
                profile_hash TEXT, error TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_portal_builds_ds ON portal_builds(dataset_id, id)")
            c.execute("""CREATE TABLE IF NOT EXISTS portal_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, actor_id TEXT, actor_name TEXT, event TEXT NOT NULL,
                audience TEXT, dataset TEXT, profile_hash TEXT, gdpr_ref TEXT, outcome TEXT NOT NULL DEFAULT 'ok', detail TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_portal_audit_ds ON portal_audit(dataset, id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_portal_audit_aud ON portal_audit(audience, id)")
            c.execute("""CREATE TRIGGER IF NOT EXISTS portal_audit_no_update BEFORE UPDATE ON portal_audit
                         BEGIN SELECT RAISE(ABORT, 'portal_audit is append-only'); END""")
            c.execute("""CREATE TRIGGER IF NOT EXISTS portal_audit_no_delete BEFORE DELETE ON portal_audit
                         BEGIN SELECT RAISE(ABORT, 'portal_audit is append-only'); END""")
    finally:
        c.close()


# ---------------------------------------------------------------- audit

def audit(actor: Any, event: str, *, audience: Optional[str] = None, dataset: Optional[str] = None, profile_hash: Optional[str] = None,
          gdpr_ref: Optional[str] = None, outcome: str = "ok", detail: Optional[Dict[str, Any]] = None, subject: Optional[str] = None,
          ts: Optional[int] = None) -> None:
    """One append-only row in portal_audit (actor id and name as they are now) plus a mirror row in governance_audit (object
    `subject`, e.g. user:<name>, else portal:<dataset or audience>). A supplier's event (an `external` actor: the supplier portal,
    which may not write the studio's files) goes to the portal store's outbox instead; the studio moves it in with its own time
    (web/portal_state.py)."""
    if isinstance(actor, dict):
        actor_id, actor_name = actor.get("id") or "", actor.get("username") or ""
    else:
        actor_id, actor_name = "", str(actor or "system")
    detail_json = json.dumps(detail, default=str) if detail is not None else None
    if isinstance(actor, dict) and actor.get("role") == "external":
        from web import portal_state
        portal_state.outbox_add("audit", {"actor_id": actor_id, "actor_name": actor_name, "event": event, "audience": audience, "dataset": dataset,
                                          "profile_hash": profile_hash, "gdpr_ref": gdpr_ref, "outcome": outcome, "detail": detail_json,
                                          "subject": subject}, ts=ts)
        return
    init_portal_db()
    c = _conn()
    try:
        with c:
            c.execute("""INSERT INTO portal_audit (ts, actor_id, actor_name, event, audience, dataset, profile_hash, gdpr_ref, outcome, detail)
                         VALUES (?,?,?,?,?,?,?,?,?,?)""",
                      (int(ts or _now()), actor_id, actor_name, event, audience, dataset, profile_hash, gdpr_ref, outcome, detail_json))
    finally:
        c.close()
    try:
        from web.governance import store
        store.init_governance_db()
        g = store.get_db()
        try:
            store.write_audit(g, actor_name or "system", f"PORTAL_{event.upper()}", subject or f"portal:{dataset or audience or ''}",
                              {k: v for k, v in (("audience", audience), ("dataset", dataset), ("outcome", outcome)) if v})
            g.commit()
        finally:
            g.close()
    except Exception as exc:
        logger.warning(f"could not mirror portal audit event {event}: {exc}")


def audit_rows(dataset: Optional[str] = None, audience: Optional[str] = None, events: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    from web import portal_state
    try:
        portal_state.ingest()                       # the supplier portal's latest events first (its outbox)
    except Exception as exc:
        logger.warning(f"portal outbox not moved in: {exc}")
    init_portal_db()
    q, p = "SELECT * FROM portal_audit WHERE 1=1", []
    if dataset:
        q += " AND dataset = ?"; p.append(dataset)
    if audience:
        q += " AND audience = ?"; p.append(audience)
    if events:
        q += f" AND event IN ({','.join('?' * len(events))})"; p += list(events)
    c = _conn()
    try:
        return [{**dict(r), "detail": json.loads(r["detail"]) if r["detail"] else None} for r in c.execute(q + " ORDER BY id", p)]
    finally:
        c.close()


# ---------------------------------------------------------------- the catalog and the audiences' schemas

def ensure_portal_catalog() -> Dict[str, Any]:
    """The read-only `portal` catalog at $WAREHOUSE_DIR/.portal (readable by root and the portal's group only). Idempotent."""
    from web import warehouses
    path = catalog_path()
    os.makedirs(path, exist_ok=True)
    from web.kernel_isolation import share_with_portal
    share_with_portal(path, 0o750)
    cats = warehouses.load_catalogs()
    cur = next((c for c in cats if c["id"] == CATALOG_ID), None)
    if cur is None:
        cats.append({"id": CATALOG_ID, "name": "Supplier portal (released copies)", "path": path, "is_default": False, "read_only": True,
                     "description": "Materialized copies released to supplier audiences. Written only by approved release builds.",
                     "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "owner": "system", "created_by": "system"})
        warehouses.save_catalogs(cats)
    elif cur.get("path") != path or cur.get("read_only") is not True:
        cur.update(path=path, read_only=True)
        warehouses.save_catalogs(cats)
    return warehouses.get_catalog(CATALOG_ID)


def slug_for_name(name: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", (name or "").strip().lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "a_" + s
    return s[:63]


def register_audience(group_id: str, name: str) -> str:
    """Fixes the audience's schema slug (from its name at creation; a later rename keeps it) and returns it."""
    init_portal_db()
    c = _conn()
    try:
        r = c.execute("SELECT slug FROM portal_audiences WHERE group_id = ?", (group_id,)).fetchone()
        if r:
            return r["slug"]
        slug = slug_for_name(name)
        if c.execute("SELECT 1 FROM portal_audiences WHERE slug = ?", (slug,)).fetchone():
            raise ValueError(f"An audience with the schema name '{slug}' already exists; choose another name.")
        with c:
            c.execute("INSERT INTO portal_audiences (group_id, slug, created_at) VALUES (?,?,?)", (group_id, slug, _now()))
        return slug
    finally:
        c.close()


def audience_slug(group_id: str) -> Optional[str]:
    init_portal_db()
    c = _conn()
    try:
        r = c.execute("SELECT slug FROM portal_audiences WHERE group_id = ?", (group_id,)).fetchone()
        return r["slug"] if r else None
    finally:
        c.close()


def audience_by_slug(slug: str) -> Optional[str]:
    init_portal_db()
    c = _conn()
    try:
        r = c.execute("SELECT group_id FROM portal_audiences WHERE slug = ?", (slug,)).fetchone()
        return r["group_id"] if r else None
    finally:
        c.close()


def forget_audience(group_id: str) -> None:
    c = _conn()
    try:
        with c:
            c.execute("DELETE FROM portal_audiences WHERE group_id = ?", (group_id,))
    finally:
        c.close()


def check_portal_grant(resource_type: str, resource_id: str, principal: str, permission: str) -> None:
    """Raises ValueError unless a grant naming `portal.*` is an audience's own group getting SELECT on its own schema (or a table in
    it). Called by groups.grant for every table/schema grant (the SQL GRANT statement goes through it too)."""
    if resource_type not in ("schema", "table") or not str(resource_id).lower().startswith(CATALOG_ID + "."):
        return
    parts = str(resource_id).lower().split(".")
    gid = audience_by_slug(parts[1]) if len(parts) > 1 else None
    if not principal.startswith("group:") or gid is None or principal[len("group:"):] != gid:
        raise ValueError("Grants on the portal catalog are given only to the audience the schema belongs to.")
    if (permission or "").upper() != "SELECT":
        raise ValueError("The portal catalog is read-only: only SELECT can be granted on it.")


# ---------------------------------------------------------------- datasets

def _parse_select(sql: str):
    import sqlglot
    from sqlglot import exp
    try:
        stmts = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except Exception as exc:
        raise ValueError(f"The source SQL does not parse: {str(exc)[:200]}")
    if len(stmts) != 1:
        raise ValueError("The source SQL must be exactly one statement.")
    stmt = stmts[0]
    if not isinstance(stmt, exp.Query):
        raise ValueError("The source SQL must be one read-only SELECT.")
    for node in stmt.walk():
        if isinstance(node, (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Merge, exp.Command)):
            raise ValueError("The source SQL must be one read-only SELECT.")
    for sel in stmt.find_all(exp.Select):
        for e in sel.expressions:
            if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
                raise ValueError("List the columns explicitly: SELECT * (or t.*) is refused (data minimisation).")
    for t in stmt.find_all(exp.Table):
        if (t.catalog or "").lower() == CATALOG_ID:
            raise ValueError("A dataset cannot be built from the portal catalog itself.")
    return stmt


def validate_dataset(raw: Dict[str, Any], audience_gid: str) -> Dict[str, Any]:
    """The cleaned definition, or ValueError with a message the admin can act on."""
    from web import groups
    g = groups.get_group(audience_gid) if audience_gid else None
    if not g or g.get("kind") != "audience":
        raise ValueError("That audience does not exist.")
    name = str(raw.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("The dataset name must be 1-63 characters: lower-case letters, digits and '_', starting with a letter.")
    sql = str(raw.get("source_sql") or "").strip().rstrip(";").strip()
    if not sql:
        raise ValueError("The source SQL is required.")
    stmt = _parse_select(sql)
    columns = raw.get("columns")
    if not isinstance(columns, list) or not columns or not all(isinstance(c, str) and c for c in columns):
        raise ValueError("List the dataset's columns explicitly (the names the source SQL returns).")
    out_names = list(stmt.named_selects)
    if [c.lower() for c in out_names] != [c.lower() for c in columns]:
        raise ValueError(f"The source SQL returns {', '.join(out_names) or 'no named columns'}; the column list says {', '.join(columns)}.")
    try:
        row_cap = int(raw.get("row_cap", DEFAULT_ROW_CAP))
    except (TypeError, ValueError):
        raise ValueError("The row cap must be a number.")
    if not 1 <= row_cap <= MAX_ROW_CAP:
        raise ValueError(f"The row cap must be between 1 and {MAX_ROW_CAP:,}.")
    schedule = str(raw.get("schedule") or DEFAULT_SCHEDULE).strip()
    from croniter import croniter
    if not croniter.is_valid(schedule) or len(schedule.split()) != 5:
        raise ValueError("The schedule must be a cron expression with five fields, e.g. '0 6 * * *'.")
    return {"name": name, "audience_group_id": audience_gid, "source_sql": sql, "columns": list(columns), "row_cap": row_cap,
            "schedule": schedule, "downloadable": bool(raw.get("downloadable", False))}


def _row(r) -> Dict[str, Any]:
    d = dict(r)
    d["columns"] = json.loads(d["columns"])
    d["downloadable"] = bool(d["downloadable"])
    for k in ("approved_profile", "pending_profile"):
        d[k] = json.loads(d[k]) if d.get(k) else None
    return d


def get_dataset(dataset_id: str) -> Optional[Dict[str, Any]]:
    init_portal_db()
    c = _conn()
    try:
        r = c.execute("SELECT * FROM portal_datasets WHERE id = ?", (dataset_id,)).fetchone()
        return _row(r) if r else None
    finally:
        c.close()


def list_datasets(audience: Optional[str] = None) -> List[Dict[str, Any]]:
    init_portal_db()
    c = _conn()
    try:
        if audience:
            rows = c.execute("SELECT * FROM portal_datasets WHERE audience_group_id = ? ORDER BY name", (audience,))
        else:
            rows = c.execute("SELECT * FROM portal_datasets ORDER BY audience_group_id, name")
        return [_row(r) for r in rows]
    finally:
        c.close()


def create_dataset(raw: Dict[str, Any], actor: Dict[str, Any]) -> Dict[str, Any]:
    v = validate_dataset(raw, str(raw.get("audience_group_id") or ""))
    init_portal_db()
    did = "ds_" + uuid.uuid4().hex[:10]
    c = _conn()
    try:
        if c.execute("SELECT 1 FROM portal_datasets WHERE audience_group_id = ? AND name = ? AND state != 'withdrawn'", (v["audience_group_id"], v["name"])).fetchone():
            raise ValueError(f"The audience already has a dataset named '{v['name']}'.")
        with c:
            c.execute("""INSERT INTO portal_datasets (id, name, audience_group_id, source_sql, columns, row_cap, schedule, downloadable, state,
                         created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,'draft',?,?,?)""",
                      (did, v["name"], v["audience_group_id"], v["source_sql"], json.dumps(v["columns"]), v["row_cap"], v["schedule"],
                       int(v["downloadable"]), actor.get("username"), _now(), _now()))
    finally:
        c.close()
    audit(actor, "dataset_created", audience=v["audience_group_id"], dataset=did, detail={"name": v["name"]})
    return get_dataset(did)


def update_dataset(dataset_id: str, raw: Dict[str, Any], actor: Dict[str, Any]) -> Dict[str, Any]:
    """Any edit of the definition returns the release to draft (an approval covers exactly the profile it was given for)."""
    cur = get_dataset(dataset_id)
    if not cur:
        raise LookupError("Dataset not found.")
    if cur["state"] == "withdrawn":
        raise ValueError("A withdrawn dataset cannot be edited; create a new one (it may have the same name).")
    merged = {k: cur[k] for k in ("name", "source_sql", "columns", "row_cap", "schedule", "downloadable")}
    merged.update({k: v for k, v in raw.items() if k in merged})
    v = validate_dataset(merged, cur["audience_group_id"])
    c = _conn()
    try:
        if v["name"] != cur["name"] and c.execute("SELECT 1 FROM portal_datasets WHERE audience_group_id = ? AND name = ? AND id != ? AND state != 'withdrawn'",
                                                  (cur["audience_group_id"], v["name"], dataset_id)).fetchone():
            raise ValueError(f"The audience already has a dataset named '{v['name']}'.")
        with c:
            c.execute("""UPDATE portal_datasets SET name = ?, source_sql = ?, columns = ?, row_cap = ?, schedule = ?, downloadable = ?,
                         state = 'draft', pending_profile = NULL, pending_hash = NULL, submitted_by = NULL, submitted_at = NULL, updated_at = ?
                         WHERE id = ?""",
                      (v["name"], v["source_sql"], json.dumps(v["columns"]), v["row_cap"], v["schedule"], int(v["downloadable"]), _now(), dataset_id))
    finally:
        c.close()
    audit(actor, "dataset_edited", audience=cur["audience_group_id"], dataset=dataset_id, detail={"was_state": cur["state"]})
    return get_dataset(dataset_id)


def copy_location(dataset: Dict[str, Any]) -> str:
    slug = audience_slug(dataset["audience_group_id"])
    if not slug:
        raise LookupError("The dataset's audience has no schema.")
    return os.path.join(catalog_path(), slug, dataset["name"])


def copy_table_name(dataset: Dict[str, Any]) -> str:
    return f"{CATALOG_ID}.{audience_slug(dataset['audience_group_id'])}.{dataset['name']}"
