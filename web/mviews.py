"""Self-refreshing views (materialized views): `CREATE MATERIALIZED VIEW c.s.v [REFRESH ...] AS SELECT ...` keeps a Delta table at the
view's name that its owner's query refreshes (design docs/superpowers/specs/2026-12-28-materialized-views-design.md).

This file: the statement parser, the schedules and the definition store (`.metadata/mviews.db`)."""
import datetime
import json
import os
import re
import sqlite3
import threading
import uuid
from typing import Any, Dict, List, Optional

KEEP_REFRESHES = 200


class MviewError(ValueError):
    status = 400


class MviewRefused(MviewError):
    status = 403


class MviewConflict(MviewError):
    status = 409


class MviewMissing(MviewError):
    status = 404


# --------------------------------------------------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------------------------------------------------

_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_NAME = rf"{_IDENT}(?:\s*\.\s*{_IDENT}){{0,2}}"
_OURS = re.compile(r"(?:CREATE\s+(?:OR\s+REPLACE\s+)?|REFRESH\s+|DROP\s+|ALTER\s+)MATERIALIZED\s+VIEW\b", re.I)
_CREATE = re.compile(rf"CREATE\s+(?P<replace>OR\s+REPLACE\s+)?MATERIALIZED\s+VIEW\s+(?P<ine>IF\s+NOT\s+EXISTS\s+)?(?P<name>{_NAME})\s+"
                     r"(?:REFRESH\s+(?:(?P<change>ON\s+CHANGE)|EVERY\s+'(?P<every>[^']*)'|CRON\s+'(?P<cron>[^']*)')\s+)?"
                     r"AS\s+(?P<query>.+)\Z", re.I | re.S)
_REFRESH = re.compile(rf"REFRESH\s+MATERIALIZED\s+VIEW\s+(?P<name>{_NAME})\s*;?\s*\Z", re.I)
_DROP = re.compile(rf"DROP\s+MATERIALIZED\s+VIEW\s+(?P<ie>IF\s+EXISTS\s+)?(?P<name>{_NAME})\s*;?\s*\Z", re.I)
_ALTER = re.compile(rf"ALTER\s+MATERIALIZED\s+VIEW\s+(?P<name>{_NAME})\s+(?P<what>PAUSE|RESUME)\s*;?\s*\Z", re.I)

_UNITS = {"minute": (5, 10, 15, 20, 30), "hour": (1, 2, 3, 4, 6, 8, 12), "day": (1,)}
ALLOWED_INTERVALS = "5 minutes, 10 minutes, 15 minutes, 20 minutes, 30 minutes, 1 hour, 2 hours, 3 hours, 4 hours, 6 hours, 8 hours, 12 hours or 1 day"


def _strip_leading_comments(sql: str) -> str:
    s = sql or ""
    while True:
        t = s.lstrip()
        if t.startswith("--"):
            nl = t.find("\n")
            s = "" if nl < 0 else t[nl + 1:]
        elif t.startswith("/*"):
            end = t.find("*/")
            s = "" if end < 0 else t[end + 2:]
        else:
            return t


def _name_parts(name: str) -> List[str]:
    parts = [p.strip().lower() for p in name.split(".")]
    if len(parts) < 2:
        raise MviewError("Name the schema too: schema.view or catalog.schema.view.")
    return parts


def _interval(text: str) -> tuple:
    m = re.fullmatch(r"\s*(\d+)\s*(minute|minutes|hour|hours|day|days)\s*", text or "", re.I)
    unit = m.group(2).lower().rstrip("s") if m else ""
    n = int(m.group(1)) if m else 0
    if not m or n not in _UNITS[unit]:
        raise MviewError(f"REFRESH EVERY takes {ALLOWED_INTERVALS}; use REFRESH CRON '<minute hour day month weekday>' for anything else.")
    return n, unit


def _check_cron(expr: str) -> str:
    expr = " ".join((expr or "").split())
    from croniter import croniter
    if len(expr.split()) != 5 or not croniter.is_valid(expr):
        raise MviewError("REFRESH CRON needs five fields: minute hour day month weekday, for example '0 6 * * *'.")
    base = datetime.datetime(2026, 1, 5, 0, 0)
    it, prev = croniter(expr, base), None
    for _ in range(300):
        nxt = it.get_next(datetime.datetime)
        if prev is not None and (nxt - prev).total_seconds() < 300:
            raise MviewError("A view refreshes at most every 5 minutes.")
        prev = nxt
    return expr


def _check_query(query: str) -> str:
    import sqlglot
    from sqlglot import exp
    q = query.strip()
    while q.endswith(";"):
        q = q[:-1].rstrip()
    try:
        trees = [t for t in sqlglot.parse(q, read="duckdb") if t is not None]
    except Exception:
        raise MviewError("The view's query could not be read: it must be one SELECT.")
    query_types = (exp.Query,) if hasattr(exp, "Query") else (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)
    writes = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Copy) if hasattr(exp, "Copy") \
        else (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter)
    if len(trees) != 1 or not isinstance(trees[0], query_types) or any(trees[0].find_all(*writes)):
        raise MviewError("The view's query must be one SELECT that reads tables (no writes, no second statement).")
    _check_shape(trees[0])
    return q


BY_NAME = "A view reads tables by name only: no file scans or table functions (delta_scan, read_parquet, table_changes, ...)."


def _check_shape(tree) -> None:
    """Every FROM / JOIN reads a table by name (or a subquery, a CTE, VALUES), and every table is named in full: what the view reads is
    then exactly what its rights check, its sources, its tags and its triggers know about (a file scan would carry no tags)."""
    from sqlglot import exp
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for node in tree.find_all(exp.From, exp.Join):
        src = node.this
        if isinstance(src, (exp.Subquery, exp.Values)):
            continue
        if not isinstance(src, exp.Table) or not isinstance(src.this, exp.Identifier):
            raise MviewError(BY_NAME)
    for t in tree.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            raise MviewError(BY_NAME)
        if (t.db or "").lower() in ("information_schema", "pg_catalog"):
            raise MviewError(f"A view reads lakehouse tables only: '{t.sql(dialect='duckdb')}' is a system table.")
        if not (t.catalog and t.db) and not (not t.db and t.name.lower() in ctes):
            raise MviewError(f"Name every table of the view's query in full: catalog.schema.table ('{t.sql(dialect='duckdb')}' is not).")
        if t.catalog and t.db:
            from web import metric_views
            if f"{t.catalog}.{t.db}.{t.name}".lower() in metric_views.all_views():
                raise MviewError(f"A self-refreshing view cannot read metric view {t.catalog}.{t.db}.{t.name}: read its source tables.")


def parse(sql: str) -> Optional[Dict[str, Any]]:
    """The statement as a dict, None when it is no materialized-view statement; MviewError for a malformed one."""
    s = _strip_leading_comments(sql)
    if not _OURS.match(s):
        return None
    base = {"replace": False, "if_not_exists": False, "if_exists": False, "refresh": None, "query": ""}
    m = _CREATE.match(s)
    if m:
        if m.group("every") is not None:
            n, unit = _interval(m.group("every"))
            refresh = {"mode": "every", "value": " ".join(m.group("every").split()).lower()}
        elif m.group("cron") is not None:
            refresh = {"mode": "cron", "value": _check_cron(m.group("cron"))}
        else:
            refresh = {"mode": "on_change", "value": ""}
        return {**base, "action": "create", "name": _name_parts(m.group("name")), "replace": bool(m.group("replace")),
                "if_not_exists": bool(m.group("ine")), "refresh": refresh, "query": _check_query(m.group("query"))}
    for rx, action in ((_REFRESH, "refresh"), (_DROP, "drop"), (_ALTER, None)):
        m = rx.match(s)
        if m:
            act = action or m.group("what").lower()
            return {**base, "action": act, "name": _name_parts(m.group("name")),
                    "if_exists": bool(m.groupdict().get("ie"))}
    raise MviewError("Malformed statement. Use CREATE [OR REPLACE] MATERIALIZED VIEW c.s.v [REFRESH ON CHANGE | REFRESH EVERY '15 minutes' | "
                     "REFRESH CRON '0 6 * * *'] AS SELECT ..., REFRESH MATERIALIZED VIEW c.s.v, DROP MATERIALIZED VIEW c.s.v or "
                     "ALTER MATERIALIZED VIEW c.s.v PAUSE | RESUME.")


def schedule_cron(refresh: Dict[str, Any]) -> Optional[str]:
    """The cron of a schedule; None for ON CHANGE."""
    mode = (refresh or {}).get("mode")
    if mode == "cron":
        return refresh["value"]
    if mode != "every":
        return None
    n, unit = _interval(refresh["value"])
    if unit == "minute":
        return f"*/{n} * * * *"
    if unit == "hour":
        return "0 * * * *" if n == 1 else f"0 */{n} * * *"
    return "0 0 * * *"


def sources_of(query: str, catalog: str) -> List[str]:
    """`catalog.schema.table` of every table the query reads (CTE names left out), lower case, in order of first use."""
    import sqlglot
    from sqlglot import exp
    tree = sqlglot.parse_one(query, read="duckdb")
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out: List[str] = []
    for t in tree.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier) or not t.name:
            continue
        if not t.db and not t.catalog and t.name.lower() in ctes:
            continue
        ref = f"{(t.catalog or catalog).lower()}.{(t.db or 'dbo').lower()}.{t.name.lower()}"
        if ref not in out:
            out.append(ref)
    return out


# --------------------------------------------------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------------------------------------------------

_DB_LOCK = threading.Lock()


def _db_path() -> str:
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "mviews.db")


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_db_path()), exist_ok=True)
    c = sqlite3.connect(_db_path(), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS mviews (
        id TEXT PRIMARY KEY, catalog TEXT NOT NULL, schema_name TEXT NOT NULL, name TEXT NOT NULL, query TEXT NOT NULL,
        owner TEXT NOT NULL, refresh TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'new',
        last_refresh_at TEXT, rows INTEGER, message TEXT NOT NULL DEFAULT '', sources TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, UNIQUE (catalog, schema_name, name))""")
    c.execute("""CREATE TABLE IF NOT EXISTS mview_refreshes (
        view_id TEXT NOT NULL, at TEXT NOT NULL, status TEXT NOT NULL, rows INTEGER, error_class TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL DEFAULT '')""")
    c.execute("CREATE INDEX IF NOT EXISTS ix_mview_refreshes ON mview_refreshes (view_id, at)")
    return c


def init_db() -> None:
    with _DB_LOCK:
        c = _conn()
        c.commit()
        c.close()


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return "mv_" + uuid.uuid4().hex[:12]


def _row(r) -> Dict[str, Any]:
    return {"id": r["id"], "catalog": r["catalog"], "schema": r["schema_name"], "name": r["name"], "query": r["query"],
            "owner": r["owner"], "refresh": json.loads(r["refresh"]), "paused": bool(r["paused"]), "state": r["state"],
            "last_refresh_at": r["last_refresh_at"], "rows": r["rows"], "message": r["message"] or "",
            "sources": json.loads(r["sources"] or "[]"), "created_at": r["created_at"]}


def get(catalog: str, schema: str, name: str) -> Optional[Dict[str, Any]]:
    c = _conn()
    try:
        r = c.execute("SELECT * FROM mviews WHERE catalog=? AND schema_name=? AND name=?",
                      ((catalog or "").lower(), (schema or "").lower(), (name or "").lower())).fetchone()
        return _row(r) if r else None
    finally:
        c.close()


def get_by_id(vid: str) -> Optional[Dict[str, Any]]:
    c = _conn()
    try:
        r = c.execute("SELECT * FROM mviews WHERE id=?", (vid,)).fetchone()
        return _row(r) if r else None
    finally:
        c.close()


def list_all() -> List[Dict[str, Any]]:
    c = _conn()
    try:
        return [_row(r) for r in c.execute("SELECT * FROM mviews ORDER BY catalog, schema_name, name")]
    finally:
        c.close()


_REFS: Dict[str, Any] = {"sig": None, "refs": frozenset()}
_GEN = [0]                                       # bumped by save and delete (same process); the file's stat covers the rest


def _file_sig():
    out = []
    for p in (_db_path(), _db_path() + "-wal"):
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _view_refs() -> frozenset:
    """The views' names, read again only when the store changed: every changing statement asks (guard_write)."""
    sig = (_GEN[0], _file_sig())
    if _REFS["sig"] != sig:
        refs = frozenset(ref_of(v).lower() for v in list_all()) if os.path.exists(_db_path()) else frozenset()
        _REFS.update(sig=sig, refs=refs)
    return _REFS["refs"]


def is_view(catalog: str, schema: str, name: str) -> bool:
    if not os.path.exists(_db_path()):
        return False
    return f"{catalog}.{schema}.{name}".lower() in _view_refs()


def save(view: Dict[str, Any]) -> None:
    _GEN[0] += 1
    with _DB_LOCK:
        c = _conn()
        try:
            c.execute("""INSERT INTO mviews (id, catalog, schema_name, name, query, owner, refresh, paused, state, last_refresh_at, rows,
                         message, sources, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET catalog=excluded.catalog, schema_name=excluded.schema_name, name=excluded.name,
                         query=excluded.query, owner=excluded.owner, refresh=excluded.refresh, paused=excluded.paused,
                         state=excluded.state, last_refresh_at=excluded.last_refresh_at, rows=excluded.rows, message=excluded.message,
                         sources=excluded.sources""",
                      (view["id"], view["catalog"].lower(), view["schema"].lower(), view["name"].lower(), view["query"], view["owner"],
                       json.dumps(view["refresh"]), int(bool(view.get("paused"))), view.get("state") or "new",
                       view.get("last_refresh_at"), view.get("rows"), view.get("message") or "", json.dumps(view.get("sources") or []),
                       view.get("created_at") or _now()))
            c.commit()
        finally:
            c.close()


def set_state(vid: str, **fields) -> None:
    allowed = {"state", "last_refresh_at", "rows", "message", "paused", "owner", "query", "refresh", "sources"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    for k in ("refresh", "sources"):
        if k in sets:
            sets[k] = json.dumps(sets[k])
    if "paused" in sets:
        sets["paused"] = int(bool(sets["paused"]))
    with _DB_LOCK:
        c = _conn()
        try:
            c.execute(f"UPDATE mviews SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?", (*sets.values(), vid))
            c.commit()
        finally:
            c.close()


def delete(vid: str) -> None:
    _GEN[0] += 1
    with _DB_LOCK:
        c = _conn()
        try:
            c.execute("DELETE FROM mviews WHERE id=?", (vid,))
            c.execute("DELETE FROM mview_refreshes WHERE view_id=?", (vid,))
            c.commit()
        finally:
            c.close()


def record_refresh(vid: str, status: str, rows: Optional[int], error_class: str, message: str) -> None:
    with _DB_LOCK:
        c = _conn()
        try:
            c.execute("INSERT INTO mview_refreshes (view_id, at, status, rows, error_class, message) VALUES (?,?,?,?,?,?)",
                      (vid, _now(), status, rows, error_class or "", (message or "")[:2000]))
            c.execute("""DELETE FROM mview_refreshes WHERE view_id=? AND rowid NOT IN
                         (SELECT rowid FROM mview_refreshes WHERE view_id=? ORDER BY at DESC, rowid DESC LIMIT ?)""",
                      (vid, vid, KEEP_REFRESHES))
            c.commit()
        finally:
            c.close()


def refreshes(vid: str, limit: int = 20) -> List[Dict[str, Any]]:
    c = _conn()
    try:
        return [{"at": r["at"], "status": r["status"], "rows": r["rows"], "error_class": r["error_class"], "message": r["message"]}
                for r in c.execute("SELECT * FROM mview_refreshes WHERE view_id=? ORDER BY at DESC, rowid DESC LIMIT ?", (vid, limit))]
    finally:
        c.close()


# --------------------------------------------------------------------------------------------------------------------
# The refresh
# --------------------------------------------------------------------------------------------------------------------

import contextlib
import logging
import time

logger = logging.getLogger("localspark.mviews")

_RUNNING: set = set()
REFRESH_TIMEOUT = int(os.getenv("MVIEW_REFRESH_TIMEOUT", "1800") or 1800)
WATCH_SECONDS = int(os.getenv("MVIEW_WATCH_SECONDS", "60") or 60)
_RUN_LOCK = threading.Lock()
_WRITING = threading.local()
OWNER_GONE = "the owner's account is not active"


class _Refused(Exception):
    """A refresh the owner's rights refuse, an owner who is gone or a source that no longer exists: the view is emptied."""


def ref_of(view: Dict[str, Any]) -> str:
    return f"{view['catalog']}.{view['schema']}.{view['name']}"


def table_path(catalog: str, schema: str, name: str) -> str:
    """The folder of a view's table: local catalogs only (a view in a bucket is not in this version)."""
    wh = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
    if catalog == "warehouse":
        return os.path.join(wh, schema, name)
    from web.warehouses import load_catalogs
    cat = next((c for c in load_catalogs() if c.get("id") == catalog), None)
    if not cat:
        raise MviewError(f"A self-refreshing view must live in a local catalog; '{catalog}' is not one.")
    return os.path.join(cat.get("path") or os.path.join(wh, "catalogs", catalog), schema, name)


@contextlib.contextmanager
def writing(ref: str):
    """Lets this thread's own refresh pass the rule that nobody else writes a view's table."""
    prev = getattr(_WRITING, "ref", None)
    _WRITING.ref = ref.lower()
    try:
        yield
    finally:
        _WRITING.ref = prev


def refreshing(ref: str) -> bool:
    return getattr(_WRITING, "ref", None) == (ref or "").lower()


def _owner(view: Dict[str, Any]) -> Dict[str, Any]:
    from web import auth
    user = auth.get_user_by_username(view["owner"]) if view.get("owner") else None
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at") or user.get("role") not in ("admin", "power_user", "user"):
        raise _Refused(OWNER_GONE)
    return user


def _check_sources(view: Dict[str, Any], owner: Dict[str, Any]) -> None:
    from web import table_access
    from web.warehouses import load_catalogs
    local = {c.get("id") for c in load_catalogs()} | {"warehouse"}
    for src in view.get("sources") or []:
        cat, sch, tbl = src.split(".")
        if cat in local:
            try:
                path = table_path(cat, sch, tbl)
            except MviewError:
                path = ""
            if not os.path.isdir(os.path.join(path, "_delta_log")):
                raise _Refused(f"the source table {src} no longer exists")
        if not table_access.can_access_table(owner, cat, sch, tbl, "READ"):
            raise _Refused(f"the owner may no longer read {src}")


def _open_connection():
    import duckrun
    from web.warehouses import apply_warehouse_limits, sync_catalogs_with_duckrun
    from web.governance import gateway
    con = duckrun.connect(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), read_only=True)
    sync_catalogs_with_duckrun(con)
    apply_warehouse_limits(con, None)
    gateway.ensure_masks(con)
    return con


def _cursor(con):
    return getattr(con, "con", con).cursor()


def _read_result(view: Dict[str, Any], owner: Dict[str, Any], con):
    """The view's rows as the owner may read them (a pyarrow Table)."""
    from fastapi import HTTPException
    from web.permissions import enforce_sql_permissions
    from web.governance import gateway
    query, ref = view["query"], ref_of(view)
    try:
        enforce_sql_permissions(query, owner, action="READ", default_catalog=view["catalog"])
        with writing(ref):
            enforce_sql_permissions(f"CREATE OR REPLACE TABLE {ref} AS {query}", owner, action="WRITE", default_catalog=view["catalog"])
    except HTTPException as exc:
        raise _Refused(str(exc.detail)) from None
    governed = gateway.govern_sql(query, owner, catalog=view["catalog"], client="materialized_view", con=_cursor(con))
    if governed.blocked:
        raise _Refused(f"blocked by governance: {governed.blocked}")
    out_of_time = threading.Event()

    def stop():
        out_of_time.set()
        try:
            getattr(con, "con", con).interrupt()
        except Exception:
            pass
    timer = threading.Timer(REFRESH_TIMEOUT, stop)
    timer.daemon = True
    timer.start()
    try:
        rel = con.sql(governed.sql)
        return rel.to_arrow_table() if hasattr(rel, "to_arrow_table") else rel.arrow()
    except Exception as exc:
        if out_of_time.is_set():
            raise RuntimeError(f"the refresh ran out of time after {REFRESH_TIMEOUT} s") from None
        import duckdb
        if isinstance(exc, duckdb.CatalogException) and "does not exist" in str(exc):
            raise _Refused("a source table no longer exists") from None
        from web import scan_pins
        raise RuntimeError(scan_pins.public_text(str(exc))) from None
    finally:
        timer.cancel()


_NO_STATS = {"delta.dataSkippingNumIndexedCols": "0"}      # no column statistics: an emptied view's old values stay out of its log


def _write(view: Dict[str, Any], table) -> None:
    from deltalake import write_deltalake
    path = table_path(view["catalog"], view["schema"], view["name"])
    new = not os.path.isdir(os.path.join(path, "_delta_log"))
    write_deltalake(path, table, mode="overwrite", schema_mode="overwrite", configuration=_NO_STATS)
    if new:
        from web import table_changes
        table_changes.mark()


def empty(view: Dict[str, Any]) -> None:
    """0 rows, same columns, in a NEW log: neither time travel nor the table's history shows what it held (counts included)."""
    from deltalake import DeltaTable
    path = table_path(view["catalog"], view["schema"], view["name"])
    if not os.path.isdir(os.path.join(path, "_delta_log")):
        return
    _rebuild(path, DeltaTable(path).to_pyarrow_dataset().schema.empty_table())


def remove_history(view: Dict[str, Any]) -> None:
    """Only the current result, in a new log (after another owner replaced the view): nothing of the earlier owner's commits stays."""
    from deltalake import DeltaTable
    path = table_path(view["catalog"], view["schema"], view["name"])
    if os.path.isdir(os.path.join(path, "_delta_log")):
        _rebuild(path, DeltaTable(path).to_pyarrow_table())


def _rebuild(path: str, table) -> None:
    """The table at `path` as a new Delta table holding `table`: written next to it under a hidden name, then swapped in."""
    import shutil
    import uuid
    from deltalake import write_deltalake
    parent, name = os.path.split(path.rstrip("/"))
    tag = uuid.uuid4().hex[:8]
    fresh, old = os.path.join(parent, f".{name}.rebuild-{tag}"), os.path.join(parent, f".{name}.old-{tag}")
    write_deltalake(fresh, table, mode="overwrite", configuration=_NO_STATS)
    os.rename(path, old)
    os.rename(fresh, path)
    shutil.rmtree(old, ignore_errors=True)


def carry_tags(view: Dict[str, Any], raw_con, columns: List[str]) -> None:
    """The sources' rules follow the result: every column tag of each source column a view column derives from, and every table-level
    or inherited tag of every source, set on the view where they differ (the carry-over only adds)."""
    import sqlglot
    from sqlglot import exp
    from web.governance import enforce, propagate, tags
    from web.governance.policies import Principal
    cat, sch, name = view["catalog"], view["schema"], view["name"]
    stmt = sqlglot.parse_one(view["query"], read="duckdb")
    ctx = enforce._Ctx(raw_con, Principal.system(), False, False, False, cat, "dbo")
    plan = propagate._projection_plan(stmt, ctx)
    tagged = _sources_with_column_tags(view)
    if tagged and any(stmt.find_all(exp.Union, exp.Intersect, exp.Except)):
        raise _Refused("a view over tagged columns cannot use UNION, INTERSECT or EXCEPT: their tags could not follow "
                       f"(tagged columns in {', '.join(tagged)})")
    selects = {p.alias_or_name.lower(): p for p in getattr(stmt, "selects", [])}
    want_cols: Dict[tuple, str] = {}
    for col in columns:
        sources, _direct = plan.get(col) or next((v for k, v in plan.items() if k.lower() == col.lower()), ([], False))
        if tagged and not sources:
            proj = selects.get(col.lower())
            if proj is None or isinstance(proj, exp.Star) or any(proj.find_all(exp.Column)):    # count(*) is fine, SELECT * is not
                raise _Refused(f"the view's column '{col}' could not be traced to its sources, so their tags could not follow")
        for ident, src_col in sources:
            for key, v in tags.effective_tags(ident[0], ident[1], ident[2], [src_col]).get(src_col, {}).items():
                if v.get("level") == "column":
                    want_cols.setdefault((col.lower(), key), v["value"])
    want_table: Dict[str, str] = {}
    for src in view.get("sources") or []:
        c, s, t = src.split(".")
        for key, v in tags.effective_table_tags(c, s, t).items():
            want_table.setdefault(key, v.get("value") or "")
    have: Dict[tuple, str] = {}
    for a in tags.list_assignments(catalog=cat, limit=100000):
        if a.get("schema_name") == sch and a.get("table_name") == name:
            have[(a.get("column_name") or "", a["tag_key"])] = a.get("tag_value") or ""
    for key, value in want_table.items():
        if have.get(("", key)) != value:
            tags.set_tag(catalog=cat, schema_name=sch, table_name=name, tag_key=key, tag_value=value, actor="materialized-view",
                         source="propagated")
    for (col, key), value in want_cols.items():
        if have.get((col, key)) != value:
            tags.set_tag(catalog=cat, schema_name=sch, table_name=name, column_name=col, tag_key=key, tag_value=value,
                         actor="materialized-view", source="propagated")


def _sources_with_column_tags(view: Dict[str, Any]) -> List[str]:
    from web.governance import tags
    out = []
    for src in view.get("sources") or []:
        c, s, t = src.split(".")
        if any(a.get("schema_name") == s and a.get("table_name") == t and a.get("column_name")
               for a in tags.list_assignments(catalog=c, limit=100000)):
            out.append(src)
    return out


def _audit(actor: str, action: str, view: Dict[str, Any], detail: Optional[Dict[str, Any]] = None) -> None:
    try:
        from web.governance import store
        c = store.get_db()
        try:
            store.write_audit(c, actor or "?", action, ref_of(view), {"view": ref_of(view), **(detail or {})})
            c.commit()
        finally:
            c.close()
    except Exception as exc:
        logger.warning("materialized view audit not written: %s", type(exc).__name__)


def _history(view: Dict[str, Any], ms: float, rows: int, ok: bool, message: str) -> None:
    try:
        from web.audit import log_query
        log_query(query_text=view["query"], duration_ms=ms, rows_produced=rows, status="SUCCESS" if ok else "FAILED",
                  error_message=None if ok else message, client="MATERIALIZED_VIEW", is_mutation=True, user=view["owner"],
                  catalog=view["catalog"], executed_by="Studio (materialized view)")
    except Exception as exc:
        logger.warning("materialized view history not written: %s", type(exc).__name__)


def _lineage(view: Dict[str, Any]) -> None:
    try:
        from web import lineage
        lineage.record_query_lineage(f"CREATE OR REPLACE TABLE {ref_of(view)} AS {view['query']}", client="MATERIALIZED_VIEW",
                                     user=view["owner"], catalog=view["catalog"])
    except Exception as exc:
        logger.warning("materialized view lineage not recorded: %s", type(exc).__name__)


@contextlib.contextmanager
def _slot(vid: str):
    """A refresh, a replace and a drop of one view exclude each other."""
    with _RUN_LOCK:
        if vid in _RUNNING:
            raise MviewConflict("This view is refreshing already: try again when it is done.")
        _RUNNING.add(vid)
    try:
        yield
    finally:
        with _RUN_LOCK:
            _RUNNING.discard(vid)


def refresh(vid: str, actor: str = "system") -> Dict[str, Any]:
    """One refresh as the view's owner. A failure is recorded, never raised; MviewConflict while one runs, MviewMissing."""
    if not get_by_id(vid):
        raise MviewMissing("No such self-refreshing view.")
    with _slot(vid):
        return _refresh_locked(vid, actor)


def _refresh_locked(vid: str, actor: str) -> Dict[str, Any]:
    view = get_by_id(vid)
    if not view:
        raise MviewMissing("No such self-refreshing view.")
    t0 = time.perf_counter()
    rows, ok, message, cls = 0, False, "", ""
    try:
        set_state(vid, state="refreshing")
        try:
            owner = _owner(view)
            _check_sources(view, owner)
            con = _open_connection()
            try:
                table = _read_result(view, owner, con)
                try:                               # the rules first, then the rows: never a moment without them
                    carry_tags(view, _cursor(con), list(table.column_names))
                except _Refused:
                    raise
                except Exception as exc:
                    raise _Refused(f"the sources' tags could not be carried over ({type(exc).__name__})") from None
                _write(view, table)
                rows = table.num_rows
            finally:
                try:
                    con.close()
                except Exception:
                    pass
            ok = True
        except _Refused as exc:
            message, cls = str(exc), "refused"
            try:
                empty(view)
            except Exception as e_empty:
                logger.warning("could not empty the view %s: %s", ref_of(view), type(e_empty).__name__)
            _audit(actor, "MVIEW_REFRESH_REFUSED", view, {"reason": message})
        except Exception as exc:
            message, cls = str(exc) or type(exc).__name__, type(exc).__name__
        ms = round((time.perf_counter() - t0) * 1000, 2)
        state = ("paused" if (get_by_id(vid) or view).get("paused") else "ok") if ok else "failed"
        if ok:
            set_state(vid, state=state, rows=rows, last_refresh_at=_now(), message="")
            _lineage(view)
        else:
            set_state(vid, state=state, message=message, **({"rows": 0} if cls == "refused" else {}))
        record_refresh(vid, "ok" if ok else "failed", rows if ok else None, cls, message)
        _history(view, ms, rows, ok, message)
        return {"ok": ok, "rows": rows, "state": state, "message": message}
    finally:
        if (get_by_id(vid) or {}).get("state") == "refreshing":
            set_state(vid, state="failed", message="The refresh stopped unexpectedly.")


# --------------------------------------------------------------------------------------------------------------------
# Statements, the managed job, the write guard
# --------------------------------------------------------------------------------------------------------------------

GUARD_TEXT = ("This is a self-refreshing view: change its query with CREATE OR REPLACE MATERIALIZED VIEW, or drop it with "
              "DROP MATERIALIZED VIEW")
MAX_VIEW_DEPTH = 50


def guard_write(catalog: str, schema: str, table: str) -> None:
    """Nobody but the view's own refresh writes its table (admins included)."""
    ref = f"{(catalog or 'warehouse').lower()}.{(schema or 'dbo').lower()}.{(table or '').lower()}"
    if not refreshing(ref) and is_view(catalog or "warehouse", schema or "dbo", table):
        raise MviewRefused(GUARD_TEXT + ".")


def job_id_for(vid: str) -> str:
    return f"mview_{vid}"


def sync_job(view: Dict[str, Any]) -> Dict[str, Any]:
    from web import workflow
    jid = job_id_for(view["id"])
    cron = schedule_cron(view["refresh"])
    job = {"id": jid, "name": f"Self-refreshing view: {ref_of(view)}", "created_by": "system", "managed_by": "mview",
           "enabled": not view.get("paused"), "max_concurrent_runs": 1,
           "tasks": [{"id": "refresh", "name": "Refresh the view", "type": "refresh_view", "parameters": {"view_id": view["id"]}}]}
    if cron:
        job["schedule_cron"] = cron
    else:
        job["triggers"] = [{"type": "table", "table": src} for src in view.get("sources") or []]
    existing = workflow.get_job(jid)
    if existing and existing.get("created_at"):
        job["created_at"] = existing["created_at"]
    return workflow.create_or_update_job(job)


def delete_job(vid: str) -> None:
    from web import workflow
    try:
        workflow.delete_job(job_id_for(vid))
    except Exception as exc:
        logger.warning("could not delete the job of view %s: %s", vid, type(exc).__name__)


@contextlib.contextmanager
def catalog_views_held(catalog: str):
    """Holds the slot of every self-refreshing view that lives in `catalog` (MviewConflict, nothing held, when one is refreshing:
    its write would bring the deleted catalog's folder back) and yields them; `drop_catalog_views` inside it removes them."""
    views = [v for v in list_all() if v["catalog"] == (catalog or "").lower()]
    with contextlib.ExitStack() as stack:
        for v in views:
            stack.enter_context(_slot(v["id"]))
        yield views


def drop_catalog_views(views: List[Dict[str, Any]], actor: str) -> None:
    """The views of a deleted catalog: their refresh jobs and their records (the catalog's deletion removes the folders and tags)."""
    for v in views:
        delete_job(v["id"])
        delete(v["id"])
        _audit(actor, "MVIEW_DROP", v, {"reason": "catalog deleted"})


def may_manage(user: Dict[str, Any], view: Dict[str, Any]) -> bool:
    from web.permissions import can_user_manage_catalog
    return (user.get("role") == "admin" or (user.get("username") or "") == view.get("owner")
            or can_user_manage_catalog(user, view["catalog"]))


def _locate(parts: List[str], default_catalog: str) -> tuple:
    cat, sch, name = (parts if len(parts) == 3 else [default_catalog or "warehouse", *parts])
    from web.permissions import is_reserved_schema
    if is_reserved_schema(cat, sch):
        raise MviewError(f"'{sch}' is one of the warehouse's own folders, not a schema: choose another schema name.")
    return cat.lower(), sch.lower(), name.lower()


def _local_catalogs() -> set:
    from web.warehouses import load_catalogs
    return {c.get("id") for c in load_catalogs()} | {"warehouse"}


def _reads_itself(ref: str, sources: List[str]) -> bool:
    seen, todo = set(), list(sources)
    while todo and len(seen) < 10000:
        src = todo.pop()
        if src == ref:
            return True
        if src in seen:
            continue
        seen.add(src)
        c, s, t = src.split(".")
        other = get(c, s, t)
        if other:
            todo.extend(other.get("sources") or [])
    return False


def _dbt_schema(cat: str, sch: str) -> bool:
    try:
        from web import dbt_governance
        return dbt_governance._dest_catalog() == cat and sch in dbt_governance.output_schemas(dbt_governance.list_models())
    except Exception:
        return False


def filter_warnings(view: Dict[str, Any], columns: List[str]) -> List[str]:
    """One line per row filter that applies to a source and filters on a column the view leaves out (its readers see no rows)."""
    from web.governance import row_filters, tags
    cols = {c.lower() for c in columns}
    out: List[str] = []
    try:
        policies = row_filters.list_row_policies(enabled_only=True)
    except Exception:
        return out
    for src in view.get("sources") or []:
        c, s, t = src.split(".")
        eff = tags.effective_table_tags(c, s, t)
        for p in policies:
            col = (p.get("filter_column") or "").lower()
            tag = eff.get(p.get("tag_key"))
            if not tag or not col or col in cols or (p.get("tag_value") and p["tag_value"] != tag.get("value")):
                continue
            line = f"Readers under the row filter '{p.get('name')}' will see no rows: the view leaves out the column '{col}'."
            if line not in out:
                out.append(line)
    return out


def _check_rights(user: Dict[str, Any], ref: str, query: str, catalog: str) -> None:
    from fastapi import HTTPException
    from web.permissions import enforce_sql_permissions
    try:
        enforce_sql_permissions(query, user, action="READ", default_catalog=catalog)
        with writing(ref):
            enforce_sql_permissions(f"CREATE OR REPLACE TABLE {ref} AS {query}", user, action="WRITE", default_catalog=catalog)
    except HTTPException as exc:
        raise MviewRefused(str(exc.detail)) from None


def _purge_table(view: Dict[str, Any], actor: str) -> None:
    from web.app import _purge_dropped_table
    _purge_dropped_table(view["catalog"], view["schema"], view["name"], table_path(view["catalog"], view["schema"], view["name"]), actor)
    from web import table_changes
    table_changes.mark()


def _create(stmt: Dict[str, Any], user: Dict[str, Any], default_catalog: str) -> Dict[str, Any]:
    cat, sch, name = _locate(stmt["name"], default_catalog)
    ref, actor = f"{cat}.{sch}.{name}", user.get("username") or "?"
    existing = get(cat, sch, name)
    if existing and stmt["if_not_exists"]:
        return {"success": True, "message": f"The self-refreshing view {ref} exists already; nothing changed."}
    if existing and not stmt["replace"]:
        raise MviewConflict(f"The self-refreshing view {ref} exists already: use CREATE OR REPLACE MATERIALIZED VIEW to change it.")
    path = table_path(cat, sch, name)
    if not existing and os.path.exists(path):
        raise MviewConflict(f"A table named {ref} exists already: choose another name for the view.")
    if _dbt_schema(cat, sch):
        raise MviewError(f"The schema {cat}.{sch} holds dbt's output: put the view in another schema.")
    query = stmt["query"]
    sources = sources_of(query, cat)
    if ref in sources or _reads_itself(ref, sources):
        raise MviewError("A view may not read itself, directly or through other views.")
    if stmt["refresh"]["mode"] == "on_change":
        local = _local_catalogs()
        outside = [s for s in sources if s.split(".")[0] not in local]
        if outside:
            raise MviewError(f"REFRESH ON CHANGE watches tables of local catalogs only ({', '.join(outside)} is not one): use "
                             f"REFRESH EVERY '<interval>' or REFRESH CRON '<cron>' instead.")
    _check_rights(user, ref, query, cat)
    owner_changed = bool(existing) and existing["owner"] != actor
    vid = (existing or {}).get("id") or new_id()
    with _slot(vid):
        if existing and get_by_id(vid) != existing:
            raise MviewConflict(f"The view {ref} changed meanwhile: try again.")
        view = {**(existing or {}), "id": vid, "catalog": cat, "schema": sch, "name": name, "query": query, "owner": actor,
                "refresh": stmt["refresh"], "paused": False, "state": "new", "sources": sources, "message": ""}
        save(view)
        sync_job(view)
        r = _refresh_locked(vid, actor)
        if not r["ok"] and not existing:
            delete_job(vid)
            delete(vid)
            _purge_table(view, actor)              # its folder if one was written, and the tags set before the rows
            raise MviewError(f"The view was not created: its first refresh failed: {r['message']}")
        if owner_changed:
            (remove_history if r["ok"] else empty)(view)
    _audit(actor, "MVIEW_REPLACE" if existing else "MVIEW_CREATE", view, {"refresh": view["refresh"]["mode"]})
    if not r["ok"]:
        raise MviewError(f"The view's query was changed, but its refresh failed: {r['message']}")
    cols: List[str] = []
    try:
        from deltalake import DeltaTable
        cols = [f.name for f in DeltaTable(path).schema().fields]
    except Exception:
        pass
    how = {"on_change": "when a source changes", "every": f"every {view['refresh']['value']}",
           "cron": f"on the schedule '{view['refresh']['value']}'"}[view["refresh"]["mode"]]
    rows = r["rows"]
    return {"success": True, "message": f"The self-refreshing view {ref} holds {rows} row{'' if rows == 1 else 's'}; it refreshes {how}.",
            "warnings": filter_warnings(view, cols), "row_count": rows}


def execute_statement(stmt: Dict[str, Any], user: Dict[str, Any], default_catalog: str = "warehouse") -> Dict[str, Any]:
    """One parsed statement for the SQL editor's answer: {"success", "message", "warnings"}; MviewError subclasses for refusals."""
    if stmt["action"] == "create":
        return _create(stmt, user, default_catalog)
    cat, sch, name = _locate(stmt["name"], default_catalog)
    ref, actor = f"{cat}.{sch}.{name}", user.get("username") or "?"
    view = get(cat, sch, name)
    if not view:
        if stmt["action"] == "drop" and stmt["if_exists"]:
            return {"success": True, "message": f"There is no self-refreshing view {ref}; nothing dropped."}
        raise MviewMissing(f"There is no self-refreshing view named {ref}.")
    if not may_manage(user, view):
        raise MviewRefused(f"You may not change the view {ref}: only its owner, an admin or a manager of the catalog '{cat}' may.")
    if stmt["action"] == "refresh":
        r = refresh(view["id"], actor=actor)
        if not r["ok"]:
            raise MviewError(f"The refresh failed: {r['message']}")
        return {"success": True, "message": f"The view {ref} was refreshed: {r['rows']} row{'' if r['rows'] == 1 else 's'}.",
                "row_count": r["rows"]}
    if stmt["action"] == "drop":
        with _slot(view["id"]):
            delete_job(view["id"])
            delete(view["id"])
            _purge_table(view, actor)
        _audit(actor, "MVIEW_DROP", view)
        return {"success": True, "message": f"The self-refreshing view {ref} was dropped."}
    paused = stmt["action"] == "pause"
    state = "paused" if paused else ("ok" if view.get("last_refresh_at") and view.get("state") != "failed" else view.get("state"))
    if not paused and state == "paused":
        state = "ok"
    set_state(view["id"], paused=paused, state=state)
    sync_job({**view, "paused": paused})
    _audit(actor, "MVIEW_PAUSE" if paused else "MVIEW_RESUME", view)
    return {"success": True, "message": f"The view {ref} {'is paused' if paused else 'refreshes again'}."}


def guard_unreadable(sql: str) -> None:
    """A statement that changes something and whose targets cannot be told: refused when it names a view (fail closed)."""
    if not os.path.exists(_db_path()):
        return
    text = (sql or "").lower()
    try:                                         # names in comments do not count; strings stay (a quoted name can be a target)
        from sqlglot.tokens import Tokenizer
        text = " ".join(t.text for t in Tokenizer().tokenize(sql or "")).lower()
    except Exception:
        pass                                     # cannot be tokenized: the raw text, comments included (fail closed)
    for v in list_all():
        if refreshing(ref_of(v)):
            continue
        if re.search(rf"(?<![a-z0-9_]){re.escape(v['name'])}(?![a-z0-9_])", text):
            raise MviewRefused(GUARD_TEXT + ".")


# --------------------------------------------------------------------------------------------------------------------
# Watching what no table trigger sees: a dropped source, an owner who left or lost rights, a changed rule
# --------------------------------------------------------------------------------------------------------------------

_WATCH: Dict[str, int] = {}


def reset_stale() -> None:
    """At studio start: a refresh that was running when the studio stopped never finished."""
    if not os.path.exists(_db_path()):
        return
    with _DB_LOCK:
        c = _conn()
        try:
            c.execute("UPDATE mviews SET state='failed', message='A refresh was cut off by a restart of the studio.' WHERE state='refreshing'")
            c.commit()
        finally:
            c.close()


def watch_tick() -> List[str]:
    """Refreshes (and so empties or re-tags) every view whose owner or sources became a problem, or whose governance rules moved."""
    if not os.path.exists(_db_path()):
        return []
    from web.governance import store
    done = []
    for v in list_all():
        vid = v["id"]
        if v.get("paused") or vid in _RUNNING:
            continue
        try:
            problem = None
            try:
                _check_sources(v, _owner(v))
            except _Refused as exc:
                problem = str(exc)
            version = store.source_rules_version()
            last = _WATCH.get(vid)
            due = (problem and v["state"] != "failed") or (not problem and last is not None and last != version)
            if due:
                refresh(vid)
                done.append(vid)
            _WATCH[vid] = store.source_rules_version()
        except MviewError:
            continue
        except Exception as exc:
            logger.warning("watching the view %s failed: %s", ref_of(v), type(exc).__name__)
    return done


async def watch_loop() -> None:
    import asyncio
    try:
        reset_stale()
    except Exception as exc:
        logger.warning("could not reset interrupted view refreshes: %s", type(exc).__name__)
    while True:
        try:
            await asyncio.to_thread(watch_tick)
        except Exception as exc:
            logger.warning("self-refreshing view watch failed: %s", type(exc).__name__)
        await asyncio.sleep(WATCH_SECONDS)


def dbt_clashes() -> List[str]:
    """The views a dbt run would overwrite: a table / incremental model whose (schema, alias) in dbt's catalog is a view's."""
    if not os.path.exists(_db_path()):
        return []
    from web import dbt_governance
    views = list_all()
    if not views:
        return []
    cat = dbt_governance._dest_catalog()
    if not cat:
        return []
    mine = {(v["schema"].lower(), v["name"].lower()): ref_of(v) for v in views if v["catalog"] == cat}
    out = set()
    for m in dbt_governance.list_models():
        if m.get("materialized") in dbt_governance.OUTPUT_MATERIALIZATIONS:
            key = ((m.get("schema") or "").lower(), (m.get("alias") or m.get("name") or "").lower())
            if key in mine:
                out.add(mine[key])
    return sorted(out)
