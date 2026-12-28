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
    return q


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


def is_view(catalog: str, schema: str, name: str) -> bool:
    if not os.path.exists(_db_path()):
        return False
    return get(catalog, schema, name) is not None


def save(view: Dict[str, Any]) -> None:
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
