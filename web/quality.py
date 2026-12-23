"""Scheduled data quality checks on a table (design docs/superpowers/specs/2026-12-23-data-quality-checks-design.md).

A table's rules (row count, not null, unique, range, accepted values, freshness, custom condition) run together as one RUN: as the
table's check owner (resolved again at every run), every query through `enforce_sql_permissions` and the query gateway, on a fresh
read-only connection, in a worker thread. A rule that cannot run is ERROR, never PASS. Store: `.metadata/quality.db`."""
import datetime
import json
import logging
import os
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.quality")

KINDS = ("row_count", "not_null", "unique", "range", "accepted_values", "freshness", "custom")
STATES = ("OK", "FAILING", "ERROR", "UNKNOWN")
MAX_RUNS = 500                  # runs kept per table
MAX_RULES = 50                  # rules per table
MAX_VALUES = 200                # accepted values per rule
OWNER_ROLES = ("admin", "power_user", "user")


class QualityError(ValueError):
    """A user-safe reason: a rule that is not valid, a table that is not there, a run already going."""


def _db_path() -> str:
    return os.path.join(os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "quality.db")


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_quality_db() -> None:
    os.makedirs(os.path.dirname(_db_path()), exist_ok=True)
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS quality_tables (
            ref TEXT PRIMARY KEY, owner TEXT NOT NULL, schedule TEXT NOT NULL DEFAULT 'off', enabled INTEGER NOT NULL DEFAULT 1,
            notifications TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'UNKNOWN', state_since TEXT, last_run_at TEXT,
            running INTEGER NOT NULL DEFAULT 0, created_at TEXT);
        CREATE TABLE IF NOT EXISTS quality_rules (
            id TEXT PRIMARY KEY, ref TEXT NOT NULL, kind TEXT NOT NULL, column_name TEXT, params TEXT NOT NULL DEFAULT '{}',
            position INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT);
        CREATE INDEX IF NOT EXISTS ix_quality_rules_ref ON quality_rules(ref);
        CREATE TABLE IF NOT EXISTS quality_runs (
            id TEXT PRIMARY KEY, ref TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, triggered_by TEXT, state TEXT);
        CREATE INDEX IF NOT EXISTS ix_quality_runs_ref ON quality_runs(ref, started_at);
        CREATE TABLE IF NOT EXISTS quality_results (
            run_id TEXT NOT NULL, rule_id TEXT NOT NULL, status TEXT NOT NULL, value REAL, message TEXT);
        CREATE INDEX IF NOT EXISTS ix_quality_results_run ON quality_results(run_id);
        """)


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- names
def parse_ref(ref: str) -> Tuple[str, str, str]:
    parts = str(ref or "").strip().lower().split(".")
    if len(parts) != 3 or not all(parts) or any(len(p) > 128 or not all(ch.isalnum() or ch in "_-" for ch in p) for p in parts):
        raise QualityError("name the table as catalog.schema.table")
    return parts[0], parts[1], parts[2]


def _ref(ref: str) -> str:
    return ".".join(parse_ref(ref))


def quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _table_sql(ref: str) -> str:
    return ".".join(quote(p) for p in parse_ref(ref))


def _literal(value: Any) -> str:
    from sqlglot import exp
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return exp.Literal.string(str(value)).sql(dialect="duckdb")
    return exp.Literal.number(value).sql(dialect="duckdb")


# ---------------------------------------------------------------- rules
def _number(value: Any, what: str) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise QualityError(f"{what} must be a number")
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise QualityError(f"{what} must be a number") from None
    if n != n or n in (float("inf"), float("-inf")):
        raise QualityError(f"{what} must be a number")
    return int(n) if n.is_integer() else n


def _column(data: Dict[str, Any], columns: Dict[str, str]) -> str:
    name = str(data.get("column") or "").strip()
    if not name:
        raise QualityError("choose a column")
    match = next((c for c in columns if c.lower() == name.lower()), None)
    if match is None:
        raise QualityError(f"the table has no column {name!r}")
    return match


def _check_condition(cond: str, columns: Dict[str, str]) -> str:
    from sqlglot import exp
    from web import semantics
    from web.governance.enforce import FILE_SCAN_FUNCS, SANDBOX_TABLE_FUNCS
    try:
        text = semantics.check_condition(cond)
    except Exception as exc:
        raise QualityError(str(exc) or "the condition must be one expression over the table's columns") from None
    if not text:
        raise QualityError("write the condition every row must meet")
    import sqlglot
    node = sqlglot.parse_one(text, read="duckdb", into=exp.Condition)
    banned = {f.lower() for f in FILE_SCAN_FUNCS | SANDBOX_TABLE_FUNCS}
    for fn in node.find_all(exp.Func):
        name = (fn.name if isinstance(fn, exp.Anonymous) else fn.sql_name()).lower()
        if name in banned or name.startswith("read_") or name.endswith("_scan"):
            raise QualityError(f"the condition may not call {name}()")
    names = {c.lower() for c in columns}
    for col in node.find_all(exp.Column):
        if col.table or col.name.lower() not in names:
            raise QualityError(f"the table has no column {col.sql()!r}")
    return text


def clean_rule(data: Dict[str, Any], columns: Dict[str, str]) -> Dict[str, Any]:
    """{kind, column, params} of a valid rule for a table with these columns (name -> type); QualityError otherwise."""
    if not isinstance(data, dict):
        raise QualityError("a rule needs a kind")
    kind = str(data.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise QualityError(f"the kind must be one of {', '.join(KINDS)}")
    p = data.get("params") or {}
    if not isinstance(p, dict):
        raise QualityError("the rule's settings must be an object")
    column = None
    params: Dict[str, Any] = {}
    if kind == "row_count":
        lo, hi = _number(p.get("min"), "the minimum"), _number(p.get("max"), "the maximum")
        if lo is None and hi is None:
            raise QualityError("give a minimum or a maximum number of rows")
        if (lo is not None and lo < 0) or (lo is not None and hi is not None and hi < lo):
            raise QualityError("the minimum must be 0 or more and not above the maximum")
        params = {"min": lo if lo is not None else 0, "max": hi}
    elif kind == "not_null":
        column = _column(data, columns)
        pct = _number(p.get("max_pct"), "the percentage")
        if pct is not None and not 0 <= pct <= 100:
            raise QualityError("the percentage must be between 0 and 100")
        params = {"max_pct": pct or 0}
    elif kind == "unique":
        column = _column(data, columns)
    elif kind == "range":
        column = _column(data, columns)
        lo, hi = _number(p.get("min"), "the minimum"), _number(p.get("max"), "the maximum")
        if lo is None and hi is None:
            raise QualityError("give a minimum, a maximum or both")
        if lo is not None and hi is not None and hi < lo:
            raise QualityError("the minimum must not be above the maximum")
        params = {"min": lo, "max": hi}
    elif kind == "accepted_values":
        column = _column(data, columns)
        values = p.get("values")
        if not isinstance(values, list) or not values or len(values) > MAX_VALUES:
            raise QualityError(f"list 1 to {MAX_VALUES} accepted values")
        clean = [str(v) for v in values if v is not None and str(v) != "" and len(str(v)) <= 500]
        if len(clean) != len(values):
            raise QualityError("each accepted value must be text of at most 500 characters")
        params = {"values": list(dict.fromkeys(clean))}
    elif kind == "freshness":
        hours = _number(p.get("max_hours"), "the hours")
        if hours is None or hours <= 0:
            raise QualityError("give the most hours new data may take")
        if data.get("column"):
            column = _column(data, columns)
            if not any(t in (columns[column] or "").upper() for t in ("TIMESTAMP", "DATE")):
                raise QualityError(f"{column} is not a date or time column")
        params = {"max_hours": hours}
    elif kind == "custom":
        params = {"condition": _check_condition(str(p.get("condition") or ""), columns)}
    return {"kind": kind, "column": column, "params": params}


def _fmt(n: Any) -> str:
    return f"{n:g}" if isinstance(n, float) else str(n)


def describe_rule(rule: Dict[str, Any]) -> str:
    kind, col, p = rule.get("kind"), rule.get("column"), rule.get("params") or {}
    if kind == "row_count":
        lo, hi = p.get("min") or 0, p.get("max")
        return f"Between {_fmt(lo)} and {_fmt(hi)} rows" if hi is not None else f"At least {_fmt(lo)} rows"
    if kind == "not_null":
        pct = p.get("max_pct") or 0
        return f"{col} is never empty" if not pct else f"{col} is empty in at most {_fmt(pct)} % of rows"
    if kind == "unique":
        return f"{col} is unique"
    if kind == "range":
        lo, hi = p.get("min"), p.get("max")
        if lo is not None and hi is not None:
            return f"{col} between {_fmt(lo)} and {_fmt(hi)}"
        return f"{col} at least {_fmt(lo)}" if lo is not None else f"{col} at most {_fmt(hi)}"
    if kind == "accepted_values":
        return f"{col} in ({', '.join(p.get('values') or [])})"
    if kind == "freshness":
        return (f"Newest {col} at most {_fmt(p.get('max_hours'))} hours old" if col
                else f"New data at least every {_fmt(p.get('max_hours'))} hours")
    if kind == "custom":
        return f"Every row: {p.get('condition')}"
    return str(kind)


def _row_rule(row: sqlite3.Row) -> Dict[str, Any]:
    d = {"id": row["id"], "ref": row["ref"], "kind": row["kind"], "column": row["column_name"],
         "params": json.loads(row["params"] or "{}"), "position": row["position"]}
    d["text"] = describe_rule(d)
    return d


def list_rules(ref: str) -> List[Dict[str, Any]]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM quality_rules WHERE ref = ? ORDER BY position, created_at", (_ref(ref),)).fetchall()
    return [_row_rule(r) for r in rows]


def _may_manage(user: Dict[str, Any], ref: str) -> None:
    from web.permissions import can_user_manage_catalog
    if not can_user_manage_catalog(user, parse_ref(ref)[0]):
        raise PermissionError("Only who manages the catalog may set up its quality checks.")


def _audit(user: Dict[str, Any], action: str, ref: str, detail: str = "") -> None:
    try:
        from web.governance import store
        with store.get_db() as gc:
            store.write_audit(gc, (user or {}).get("username", "unknown"), action, ref, detail)
    except Exception as exc:
        logger.warning("quality: could not audit %s on %s (%s)", action, ref, type(exc).__name__)


def _ensure_table_row(c: sqlite3.Connection, ref: str, user: Dict[str, Any]) -> None:
    c.execute("INSERT OR IGNORE INTO quality_tables (ref, owner, created_at, state_since) VALUES (?, ?, ?, ?)",
              (ref, user.get("username", "unknown"), _now(), _now()))


def add_rule(ref: str, data: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    ref = _ref(ref)
    _may_manage(user, ref)
    rule = clean_rule(data, _columns_as(ref, user))
    with _conn() as c:
        if c.execute("SELECT count(*) FROM quality_rules WHERE ref = ?", (ref,)).fetchone()[0] >= MAX_RULES:
            raise QualityError(f"a table has at most {MAX_RULES} rules")
        _ensure_table_row(c, ref, user)
        pos = c.execute("SELECT coalesce(max(position), 0) + 1 FROM quality_rules WHERE ref = ?", (ref,)).fetchone()[0]
        rid = uuid.uuid4().hex[:12]
        c.execute("INSERT INTO quality_rules (id, ref, kind, column_name, params, position, created_by, created_at) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (rid, ref, rule["kind"], rule["column"], json.dumps(rule["params"]), pos, user.get("username"), _now()))
        row = c.execute("SELECT * FROM quality_rules WHERE id = ?", (rid,)).fetchone()
    _audit(user, "QUALITY_RULE_ADD", ref, rule["kind"])
    return _row_rule(row)


def _rule_row(rule_id: str) -> sqlite3.Row:
    with _conn() as c:
        row = c.execute("SELECT * FROM quality_rules WHERE id = ?", (str(rule_id),)).fetchone()
    if row is None:
        raise QualityError("no such rule")
    return row


def update_rule(rule_id: str, data: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    old = _rule_row(rule_id)
    _may_manage(user, old["ref"])
    rule = clean_rule(data, _columns_as(old["ref"], user))
    with _conn() as c:
        c.execute("UPDATE quality_rules SET kind = ?, column_name = ?, params = ? WHERE id = ?",
                  (rule["kind"], rule["column"], json.dumps(rule["params"]), old["id"]))
        row = c.execute("SELECT * FROM quality_rules WHERE id = ?", (old["id"],)).fetchone()
    _audit(user, "QUALITY_RULE_UPDATE", old["ref"], rule["kind"])
    return _row_rule(row)


def delete_rule(rule_id: str, user: Dict[str, Any]) -> bool:
    old = _rule_row(rule_id)
    _may_manage(user, old["ref"])
    with _conn() as c:
        c.execute("DELETE FROM quality_rules WHERE id = ?", (old["id"],))
    _audit(user, "QUALITY_RULE_DELETE", old["ref"], old["kind"])
    return True


def purge(catalog: str, schema: Optional[str] = None, table: Optional[str] = None) -> None:
    """Everything of a dropped table (or of every table of a deleted catalog / schema)."""
    prefix = ".".join(p.lower() for p in (catalog, schema, table) if p)
    like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ("" if table else ".%")
    op = "=" if table else "LIKE"
    esc = "" if table else " ESCAPE '\\'"
    arg = prefix if table else like
    with _conn() as c:
        runs = [r[0] for r in c.execute(f"SELECT id FROM quality_runs WHERE ref {op} ?{esc}", (arg,))]
        c.executemany("DELETE FROM quality_results WHERE run_id = ?", [(r,) for r in runs])
        for t in ("quality_runs", "quality_rules", "quality_tables"):
            c.execute(f"DELETE FROM {t} WHERE ref {op} ?{esc}", (arg,))


# ---------------------------------------------------------------- running
def _open_connection():
    """A fresh read-only connection with every catalog attached and the default warehouse's limits (background work)."""
    import duckrun
    from web.warehouses import apply_warehouse_limits, sync_catalogs_with_duckrun
    duck = duckrun.connect(os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse"), read_only=True)
    sync_catalogs_with_duckrun(duck)
    apply_warehouse_limits(duck, None)
    from web.governance import gateway
    gateway.ensure_masks(duck)
    return duck


def _governed_sql(sql: str, owner: Dict[str, Any], cur) -> str:
    """`sql` as `owner` may run it: the editor's catalog rules, then masks and row filters. QualityError with a safe reason."""
    from fastapi import HTTPException
    from web.permissions import enforce_sql_permissions
    from web.governance import gateway
    try:
        enforce_sql_permissions(sql, owner, action="READ")
    except HTTPException as exc:
        raise QualityError(str(exc.detail)) from None
    governed = gateway.govern_sql(sql, owner, client="quality", con=cur)
    if governed.blocked:
        raise QualityError(f"blocked by governance: {governed.blocked}")
    return governed.sql


def _governed(sql: str, owner: Dict[str, Any], cur) -> List[tuple]:
    return cur.execute(_governed_sql(sql, owner, cur)).fetchall()


def table_columns(ref: str, owner: Dict[str, Any], cur) -> Dict[str, str]:
    """name -> type of the table as `owner` sees it (governed)."""
    governed = _governed_sql(f"SELECT * FROM {_table_sql(ref)} LIMIT 0", owner, cur)
    return {r[0]: str(r[1]) for r in cur.execute(f"DESCRIBE {governed}").fetchall()}


def _columns_as(ref: str, user: Dict[str, Any]) -> Dict[str, str]:
    from web import table_access
    cat, sch, tbl = parse_ref(ref)
    if not table_access.can_access_table(user, cat, sch, tbl, "READ"):
        raise QualityError(f"no table {ref}")
    duck = _open_connection()
    try:
        return table_columns(ref, user, duck.con.cursor())
    except QualityError:
        raise
    except Exception:
        raise QualityError(f"no table {ref}") from None
    finally:
        try:
            duck.close()
        except Exception:
            pass


def _owner_account(account: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The owner's live account (resolved at every run), never a fallback identity."""
    from web import auth
    name = (account or {}).get("username")
    user = auth.get_user_by_username(name) if name else None
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at") or user.get("role") not in OWNER_ROLES:
        raise QualityError("the checks' owner has no active studio account")
    return user


def _hours_since(value: Any) -> float:
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    elif isinstance(value, datetime.date):
        value = datetime.datetime(value.year, value.month, value.day)
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    else:
        raise QualityError("the column holds no date or time")
    return round(max(0.0, (now - value).total_seconds() / 3600), 1)


def _measure(rule: Dict[str, Any], ref: str, owner: Dict[str, Any], cur) -> Tuple[Any, bool]:
    """(measured value, passes) of one rule; QualityError when it cannot run."""
    kind, p, t = rule["kind"], rule["params"], _table_sql(ref)
    c = quote(rule["column"]) if rule.get("column") else None
    if kind == "row_count":
        n = _governed(f"SELECT count(*) FROM {t}", owner, cur)[0][0]
        return n, n >= (p.get("min") or 0) and (p.get("max") is None or n <= p["max"])
    if kind == "not_null":
        n, nn = _governed(f"SELECT count(*), count({c}) FROM {t}", owner, cur)[0]
        pct = 0 if not n else round(100.0 * (n - nn) / n, 2)
        return pct, pct <= (p.get("max_pct") or 0)
    if kind == "unique":
        d = _governed(f"SELECT count({c}) - count(DISTINCT {c}) FROM {t}", owner, cur)[0][0]
        return d, d == 0
    if kind == "range":
        sides = []
        if p.get("min") is not None:
            sides.append(f"{c} < {_literal(p['min'])}")
        if p.get("max") is not None:
            sides.append(f"{c} > {_literal(p['max'])}")
        n = _governed(f"SELECT count(*) FROM {t} WHERE {c} IS NOT NULL AND ({' OR '.join(sides)})", owner, cur)[0][0]
        return n, n == 0
    if kind == "accepted_values":
        vals = ", ".join(_literal(v) for v in p["values"])
        n = _governed(f"SELECT count(*) FROM {t} WHERE {c} IS NOT NULL AND CAST({c} AS VARCHAR) NOT IN ({vals})", owner, cur)[0][0]
        return n, n == 0
    if kind == "custom":
        n = _governed(f"SELECT count(*) FROM {t} WHERE NOT coalesce(({p['condition']}), false)", owner, cur)[0][0]
        return n, n == 0
    if kind == "freshness":
        if c:
            newest = _governed(f"SELECT max({c}) FROM {t}", owner, cur)[0][0]
            if newest is None:
                raise QualityError("the table has no rows with a time in that column")
            hours = _hours_since(newest)
        else:
            from web import time_travel_sql
            ident = parse_ref(ref)
            try:
                hist = time_travel_sql._history(time_travel_sql._table_path(ident, cur), ident)
            except time_travel_sql.TimeTravelError as exc:
                raise QualityError(str(exc)) from None
            stamps = [h["timestamp"] for h in hist[1:] if h.get("timestamp")]
            if not stamps:
                raise QualityError("the table's history has no commit time")
            newest_ms = max(stamps)
            hours = round(max(0.0, datetime.datetime.now(datetime.timezone.utc).timestamp() - newest_ms / 1000) / 3600, 1)
        return hours, hours <= p["max_hours"]
    raise QualityError(f"unknown rule kind {kind}")


def _state_of(statuses: List[str]) -> str:
    if "FAIL" in statuses:
        return "FAILING"
    if "ERROR" in statuses:
        return "ERROR"
    return "OK" if statuses else "UNKNOWN"


def run_table(ref: str, account: Dict[str, Any], triggered_by: str) -> Dict[str, Any]:
    """Run every rule of the table now as `account` (re-resolved). {run_id, state, old_state, results: [{rule_id, status, value,
    message}]}. QualityError when the table has no checks or a run of it is going on."""
    ref = _ref(ref)
    with _conn() as c:
        got = c.execute("UPDATE quality_tables SET running = 1 WHERE ref = ? AND running = 0", (ref,)).rowcount
        if not got:
            exists = c.execute("SELECT 1 FROM quality_tables WHERE ref = ?", (ref,)).fetchone()
            raise QualityError("the checks of this table are running already" if exists else "this table has no quality checks")
        old_state = c.execute("SELECT state FROM quality_tables WHERE ref = ?", (ref,)).fetchone()[0]
    started = _now()
    rules = list_rules(ref)
    results: List[Dict[str, Any]] = []
    duck = None
    try:
        problem = None
        try:
            owner = _owner_account(account)
            from web import table_access
            cat, sch, tbl = parse_ref(ref)
            if not table_access.can_access_table(owner, cat, sch, tbl, "READ"):
                raise QualityError("the checks' owner may not read this table")
            duck = _open_connection()
            cur = duck.con.cursor()
            try:
                cols = table_columns(ref, owner, cur)
            except QualityError:
                raise
            except Exception:
                raise QualityError("the table cannot be read") from None
        except QualityError as exc:
            problem = str(exc)
        for rule in rules:
            status, value, message = "ERROR", None, problem
            if problem is None:
                try:
                    if rule.get("column") and not any(k.lower() == rule["column"].lower() for k in cols):
                        raise QualityError(f"the column {rule['column']} is no longer in the table")
                    value, ok = _measure(rule, ref, owner, cur)
                    status, message = ("PASS" if ok else "FAIL"), None
                except QualityError as exc:
                    message = str(exc)
                except Exception as exc:
                    logger.info("quality: rule %s on %s failed: %s", rule["id"], ref, exc)
                    message = f"the check's query failed ({type(exc).__name__})"
            results.append({"rule_id": rule["id"], "status": status, "value": value, "message": message})
        state = _state_of([r["status"] for r in results])
        run_id = uuid.uuid4().hex[:16]
        finished = _now()
        with _conn() as c:
            c.execute("INSERT INTO quality_runs (id, ref, started_at, finished_at, triggered_by, state) VALUES (?, ?, ?, ?, ?, ?)",
                      (run_id, ref, started, finished, str(triggered_by)[:120], state))
            c.executemany("INSERT INTO quality_results (run_id, rule_id, status, value, message) VALUES (?, ?, ?, ?, ?)",
                          [(run_id, r["rule_id"], r["status"], r["value"], r["message"]) for r in results])
            if state != old_state:
                c.execute("UPDATE quality_tables SET state = ?, state_since = ? WHERE ref = ?", (state, finished, ref))
            c.execute("UPDATE quality_tables SET last_run_at = ? WHERE ref = ?", (finished, ref))
            old = [r[0] for r in c.execute("SELECT id FROM quality_runs WHERE ref = ? ORDER BY started_at DESC, rowid DESC "
                                           "LIMIT -1 OFFSET ?", (ref, MAX_RUNS))]
            if old:
                c.executemany("DELETE FROM quality_results WHERE run_id = ?", [(r,) for r in old])
                c.executemany("DELETE FROM quality_runs WHERE id = ?", [(r,) for r in old])
        return {"run_id": run_id, "state": state, "old_state": old_state, "results": results}
    finally:
        if duck is not None:
            try:
                duck.close()
            except Exception:
                pass
        with _conn() as c:
            c.execute("UPDATE quality_tables SET running = 0 WHERE ref = ?", (ref,))
