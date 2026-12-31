"""Scheduled data quality checks on a table (design docs/superpowers/specs/2026-12-23-data-quality-checks-design.md).

A table's rules (row count, not null, unique, range, accepted values, freshness, custom condition) run together as one RUN: as the
table's check owner (resolved again at every run), every query through `enforce_sql_permissions` and the query gateway, on a fresh
read-only connection, in a worker thread. A rule that cannot run is ERROR, never PASS. Store: `.metadata/quality.db`."""
import datetime
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.quality")

KINDS = ("row_count", "not_null", "unique", "range", "accepted_values", "freshness", "custom")
LOAD_KINDS = ("not_null", "range", "accepted_values", "custom")          # rules that can judge one row: checked while a file loads
LOAD_ACTIONS = ("off", "warn", "skip", "stop")
STATES = ("OK", "FAILING", "ERROR", "UNKNOWN")
MAX_RUNS = 500                  # runs kept per table
MAX_LOAD_RUNS = 100             # of which load checks (a busy pipeline must not push the scheduled runs out)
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
        if "on_load" not in {r[1] for r in c.execute("PRAGMA table_info(quality_rules)")}:
            c.execute("ALTER TABLE quality_rules ADD COLUMN on_load TEXT NOT NULL DEFAULT 'off'")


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
    return node.sql(dialect="duckdb")


def _condition_sql(cond: str) -> str:
    """The stored condition as the engine must read it: written back by sqlglot (rules saved before that kept a trailing comment,
    which commented out the rest of the check's query)."""
    import sqlglot
    from sqlglot import exp
    try:
        return sqlglot.parse_one(cond, read="duckdb", into=exp.Condition).sql(dialect="duckdb")
    except Exception:
        raise QualityError("the condition cannot be read; save the rule again") from None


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
    on_load = str(data.get("on_load") or "off").strip().lower()
    if on_load not in LOAD_ACTIONS:
        raise QualityError(f"while loading must be one of {', '.join(LOAD_ACTIONS)}")
    if on_load != "off":
        if kind not in LOAD_KINDS:
            raise QualityError("only never empty, range, accepted values and custom rules can check rows while loading")
        if kind == "not_null" and params.get("max_pct"):
            raise QualityError("a percentage rule cannot judge single rows; set it to 0 % to check while loading")
    return {"kind": kind, "column": column, "params": params, "on_load": on_load}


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
         "params": json.loads(row["params"] or "{}"), "position": row["position"],
         "on_load": (row["on_load"] if "on_load" in row.keys() else None) or "off"}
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
        c.execute("UPDATE quality_tables SET owner = ? WHERE ref = ?", (user.get("username", "unknown"), ref))   # rules run as their author
        pos = c.execute("SELECT coalesce(max(position), 0) + 1 FROM quality_rules WHERE ref = ?", (ref,)).fetchone()[0]
        rid = uuid.uuid4().hex[:12]
        c.execute("INSERT INTO quality_rules (id, ref, kind, column_name, params, position, created_by, created_at, on_load) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (rid, ref, rule["kind"], rule["column"], json.dumps(rule["params"]), pos, user.get("username"), _now(), rule["on_load"]))
        row = c.execute("SELECT * FROM quality_rules WHERE id = ?", (rid,)).fetchone()
    _audit(user, "QUALITY_RULE_ADD", ref, rule["kind"])
    return _row_rule(row)


def load_rules(ref: str) -> List[Dict[str, Any]]:
    """The table's rules that check rows while a file loads (on_load other than off). A database without the rules table (opened
    by another module before the quality tables were made) has no rules: the load must not fail for that."""
    with _conn() as c:
        if c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quality_rules'").fetchone() is None:
            return []
        cols = {r[1] for r in c.execute("PRAGMA table_info(quality_rules)")}
    if "on_load" not in cols:                       # an older database: no rule checks while loading yet
        return []
    return [r for r in list_rules(ref) if r.get("on_load", "off") != "off" and r["kind"] in LOAD_KINDS]


def row_fails_sql(rule: Dict[str, Any], types: Dict[str, str]) -> str:
    """A DuckDB boolean expression, true when THIS row fails the rule (an empty value fails only never empty). `types`: the rows'
    column types (name -> type), for comparing accepted values as numbers on a number column, like the scheduled check."""
    kind, p = rule["kind"], rule.get("params") or {}
    c = quote(rule["column"]) if rule.get("column") else None
    if kind == "not_null":
        return f"({c} IS NULL)"
    if kind == "range":
        sides = []
        if p.get("min") is not None:
            sides.append(f"{c} < {_literal(p['min'])}")
        if p.get("max") is not None:
            sides.append(f"{c} > {_literal(p['max'])}")
        return f"({c} IS NOT NULL AND ({' OR '.join(sides) or 'false'}))"
    if kind == "accepted_values":
        ctype = next((v for k, v in (types or {}).items() if k.lower() == rule["column"].lower()), None)
        if _is_number_type(ctype):
            nums = []
            for v in p["values"]:
                try:
                    f = float(v)
                except ValueError:
                    continue
                if f == f and f not in (float("inf"), float("-inf")):
                    nums.append(f)
            cond = f"CAST({c} AS DOUBLE) NOT IN ({', '.join(_literal(x) for x in dict.fromkeys(nums))})" if nums else "true"
        else:
            cond = f"CAST({c} AS VARCHAR) NOT IN ({', '.join(_literal(v) for v in p['values'])})"
        return f"({c} IS NOT NULL AND {cond})"
    if kind == "custom":
        return f"(NOT coalesce(({_condition_sql(p['condition'])}), false))"
    raise QualityError(f"a {kind} rule cannot judge single rows")


def record_load_run(ref: str, pipeline_name: str, results: List[Dict[str, Any]]) -> Optional[str]:
    """A load check's results (rule_id, status PASS|FAIL|ERROR, value = failing rows, message) as a run marked load:<pipeline>, only
    when some rule did not pass. The table's state is NOT changed: it is about what the table holds, and skipped or stopped rows never
    reached it."""
    if not results or all(r.get("status") == "PASS" for r in results):
        return None
    ref = _ref(ref)
    run_id, now = uuid.uuid4().hex[:16], _now()
    with _conn() as c:
        c.execute("INSERT INTO quality_runs (id, ref, started_at, finished_at, triggered_by, state) VALUES (?, ?, ?, ?, ?, ?)",
                  (run_id, ref, now, now, f"load:{pipeline_name}"[:120], _state_of([r["status"] for r in results])))
        c.executemany("INSERT INTO quality_results (run_id, rule_id, status, value, message) VALUES (?, ?, ?, ?, ?)",
                      [(run_id, r["rule_id"], r["status"], r.get("value"), r.get("message")) for r in results])
        old = [r[0] for r in c.execute("SELECT id FROM quality_runs WHERE ref = ? AND triggered_by LIKE 'load:%' "
                                       "ORDER BY started_at DESC, rowid DESC LIMIT -1 OFFSET ?", (ref, MAX_LOAD_RUNS))]
        if old:
            c.executemany("DELETE FROM quality_results WHERE run_id = ?", [(r,) for r in old])
            c.executemany("DELETE FROM quality_runs WHERE id = ?", [(r,) for r in old])
    return run_id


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
        c.execute("UPDATE quality_rules SET kind = ?, column_name = ?, params = ?, on_load = ? WHERE id = ?",
                  (rule["kind"], rule["column"], json.dumps(rule["params"]), rule["on_load"], old["id"]))
        c.execute("UPDATE quality_tables SET owner = ? WHERE ref = ?", (user.get("username", "unknown"), old["ref"]))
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


_NUMBER_TYPES = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
                 "FLOAT", "REAL", "DOUBLE", "DECIMAL", "NUMERIC", "INT")


def _is_number_type(t: Optional[str]) -> bool:
    return bool(t) and str(t).upper().split("(")[0].strip() in _NUMBER_TYPES


def _measure(rule: Dict[str, Any], ref: str, owner: Dict[str, Any], cur, types: Optional[Dict[str, str]] = None) -> Tuple[Any, bool]:
    """(measured value, passes) of one rule; QualityError when it cannot run. `types`: the table's column types (name -> type)."""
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
        ctype = next((v for k, v in (types or {}).items() if k.lower() == rule["column"].lower()), None)
        if _is_number_type(ctype):
            # '1' accepts 1.0: compared as numbers; a listed value that is no number cannot match a number
            nums = []
            for v in p["values"]:
                try:
                    f = float(v)
                except ValueError:
                    continue
                if f == f and f not in (float("inf"), float("-inf")):
                    nums.append(f)
            cond = f"CAST({c} AS DOUBLE) NOT IN ({', '.join(_literal(x) for x in dict.fromkeys(nums))})" if nums else "true"
        else:
            cond = f"CAST({c} AS VARCHAR) NOT IN ({', '.join(_literal(v) for v in p['values'])})"
        n = _governed(f"SELECT count(*) FROM {t} WHERE {c} IS NOT NULL AND {cond}", owner, cur)[0][0]
        return n, n == 0
    if kind == "custom":
        n = _governed(f"SELECT count(*) FROM {t} WHERE NOT coalesce(({_condition_sql(p['condition'])}), false)", owner, cur)[0][0]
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
            newest_ms = newest_data_commit(hist)
            if newest_ms is None:
                raise QualityError("the table's history has no commit that changed data")
            hours = round(max(0.0, datetime.datetime.now(datetime.timezone.utc).timestamp() - newest_ms / 1000) / 3600, 1)
        return hours, hours <= p["max_hours"]
    raise QualityError(f"unknown rule kind {kind}")


def newest_data_commit(hist: List[Dict[str, Any]]) -> Optional[int]:
    """Epoch ms of the newest commit that changed data (OPTIMIZE, VACUUM and table properties are no new data); `hist` as
    time_travel_sql._history returns it (its first entry is a header)."""
    from web.time_travel_sql import _NO_DATA_CHANGE
    stamps = [h["timestamp"] for h in hist[1:] if h.get("timestamp") and str(h.get("operation") or "").upper() not in _NO_DATA_CHANGE]
    return max(stamps) if stamps else None


def _rule_columns(rule: Dict[str, Any], cols: Dict[str, str]) -> List[str]:
    """The table's columns a rule reads."""
    if rule["kind"] == "custom":
        import sqlglot
        from sqlglot import exp
        try:
            node = sqlglot.parse_one(rule["params"].get("condition") or "", read="duckdb", into=exp.Condition)
            named = {c.name.lower() for c in node.find_all(exp.Column)}
        except Exception:
            return list(cols)
        return [k for k in cols if k.lower() in named]
    if rule.get("column"):
        return [k for k in cols if k.lower() == rule["column"].lower()]
    return []


def _state_of(statuses: List[str]) -> str:
    if "FAIL" in statuses:
        return "FAILING"
    if "ERROR" in statuses:
        return "ERROR"
    return "OK" if statuses else "UNKNOWN"


def run_table(ref: str, account: Dict[str, Any], triggered_by: str, timeout_s: Optional[float] = None) -> Dict[str, Any]:
    """Run every rule of the table now as `account` (re-resolved). {run_id, state, old_state, results: [{rule_id, status, value,
    message}]}. QualityError when the table has no checks or a run of it is going on. With `timeout_s`, a run still going after
    that many seconds has its query interrupted and every rule not done yet is ERROR; the run is recorded and the table freed."""
    ref = _ref(ref)
    with _conn() as c:
        got = c.execute("UPDATE quality_tables SET running = 1 WHERE ref = ? AND running = 0", (ref,)).rowcount
        if not got:
            exists = c.execute("SELECT 1 FROM quality_tables WHERE ref = ?", (ref,)).fetchone()
            raise QualityError("the checks of this table are running already" if exists else "this table has no quality checks")
        old_state = c.execute("SELECT state FROM quality_tables WHERE ref = ?", (ref,)).fetchone()[0]
    t_start = time.monotonic()
    started = _now()
    results: List[Dict[str, Any]] = []
    duck = None
    timer = None
    out_of_time = threading.Event()
    late = "the checks ran out of time"
    try:
        rules = list_rules(ref)
        problem = None
        masked: set = set()
        try:
            owner = _owner_account(account)
            from web import table_access
            cat, sch, tbl = parse_ref(ref)
            if not table_access.can_access_table(owner, cat, sch, tbl, "READ"):
                raise QualityError("the checks' owner may not read this table")
            duck = _open_connection()
            cur = duck.con.cursor()
            if timeout_s:
                def _stop():
                    out_of_time.set()
                    try:
                        cur.interrupt()
                    except Exception:
                        pass
                left = timeout_s - (time.monotonic() - t_start)
                if left <= 0:
                    _stop()
                else:
                    timer = threading.Timer(left, _stop)
                    timer.daemon = True
                    timer.start()
            try:
                cols = table_columns(ref, owner, cur)
            except QualityError:
                raise
            except Exception:
                raise QualityError("the table cannot be read") from None
            from web.governance import policies
            masked = {m.column.lower() for m in policies.masks_for_table(
                cat, sch, tbl, [{"column": k, "type": v} for k, v in cols.items()], policies.Principal.from_user(owner))}
        except QualityError as exc:
            problem = str(exc)
        except Exception as exc:
            logger.warning("quality: could not prepare the checks of %s: %s", ref, exc)
            problem = f"the checks could not start ({type(exc).__name__})"
        for rule in rules:
            status, value, message = "ERROR", None, problem
            if problem is None and out_of_time.is_set():
                message = late
            elif problem is None:
                try:
                    if rule.get("column") and not any(k.lower() == rule["column"].lower() for k in cols):
                        raise QualityError(f"the column {rule['column']} is no longer in the table")
                    hidden = [k for k in _rule_columns(rule, cols) if k.lower() in masked]
                    if hidden:
                        raise QualityError(f"the column {hidden[0]} is masked for the checks' owner, so the rule cannot check it")
                    value, ok = _measure(rule, ref, owner, cur, cols)
                    status, message = ("PASS" if ok else "FAIL"), None
                    if out_of_time.is_set():
                        status, value, message = "ERROR", None, late
                except QualityError as exc:
                    message = late if out_of_time.is_set() else str(exc)
                except Exception as exc:
                    if out_of_time.is_set():
                        results.append({"rule_id": rule["id"], "status": "ERROR", "value": None, "message": late})
                        continue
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
        if timer is not None:
            timer.cancel()
        if duck is not None:
            try:
                duck.close()
            except Exception:
                pass
        with _conn() as c:
            c.execute("UPDATE quality_tables SET running = 0 WHERE ref = ?", (ref,))


# ---------------------------------------------------------------- schedule, view
def clean_schedule(value: Any) -> str:
    """off | hourly | every_<1-23>h | daily@HH:MM | cron:<5 fields>; QualityError otherwise."""
    import re
    s = str(value or "off").strip().lower()
    if s in ("off", "hourly"):
        return s
    m = re.fullmatch(r"every_(\d{1,2})h", s)
    if m and 1 <= int(m.group(1)) <= 23:
        return s
    m = re.fullmatch(r"daily@(\d{2}):(\d{2})", s)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return s
    if s.startswith("cron:"):
        expr = " ".join(s[5:].split())
        try:
            from croniter import croniter
            ok = len(expr.split()) == 5 and croniter.is_valid(expr)
        except Exception:
            ok = False
        if ok:
            return "cron:" + expr
    raise QualityError("the schedule must be off, hourly, every N hours, daily at HH:MM or a five-field cron line")


def _table_row(ref: str) -> Optional[sqlite3.Row]:
    with _conn() as c:
        return c.execute("SELECT * FROM quality_tables WHERE ref = ?", (ref,)).fetchone()


def set_schedule(ref: str, data: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    from web import alerts
    ref = _ref(ref)
    _may_manage(user, ref)
    _columns_as(ref, user)                       # the table exists and the user reads it
    schedule = clean_schedule(data.get("schedule"))
    row = _table_row(ref)
    stored = json.loads(row["notifications"]) if row else []
    try:
        notes = alerts.clean_notifications(data.get("notifications", stored), user, stored)
    except alerts.AlertError as exc:
        raise QualityError(str(exc).replace("An alert", "A table")) from None
    enabled = 1 if data.get("enabled", True) else 0
    with _conn() as c:
        _ensure_table_row(c, ref, user)
        c.execute("UPDATE quality_tables SET owner = ?, schedule = ?, enabled = ?, notifications = ? WHERE ref = ?",
                  (user.get("username", "unknown"), schedule, enabled, json.dumps(notes), ref))
    _audit(user, "QUALITY_SCHEDULE", ref, schedule)
    return {"ref": ref, "schedule": schedule, "enabled": bool(enabled), "owner": user.get("username")}


def show_values(ref: str, user: Dict[str, Any], columns: Dict[str, str]) -> bool:
    """A measured value is shown to who manages the checks, or to a viewer no mask and no row filter applies to on this table."""
    from web.permissions import can_user_manage_catalog
    from web.governance import policies, row_filters
    cat, sch, tbl = parse_ref(ref)
    if can_user_manage_catalog(user, cat):
        return True
    principal = policies.Principal.from_user(user)
    cols = [{"column": k, "type": v} for k, v in columns.items()]
    try:
        return not policies.masks_for_table(cat, sch, tbl, cols, principal) and \
            not row_filters.filters_for_table(cat, sch, tbl, cols, principal)
    except Exception as exc:
        logger.warning("quality: could not resolve the policies of %s (%s)", ref, type(exc).__name__)
        return False


def view(ref: str, user: Dict[str, Any]) -> Dict[str, Any]:
    """The table's checks as `user` may see them; LookupError when the table is unknown or unreadable."""
    from web.permissions import can_user_manage_catalog
    ref = _ref(ref)
    try:
        cols = _columns_as(ref, user)
    except QualityError:
        raise LookupError(ref) from None
    values = show_values(ref, user, cols)
    manage = can_user_manage_catalog(user, parse_ref(ref)[0])
    row = _table_row(ref)
    rules = list_rules(ref)
    with _conn() as c:
        for rule in rules:
            hist = c.execute("SELECT r.status, r.value, r.message, q.started_at, q.triggered_by FROM quality_results r JOIN quality_runs q "
                             "ON q.id = r.run_id WHERE r.rule_id = ? ORDER BY q.started_at DESC, q.rowid DESC LIMIT 30",
                             (rule["id"],)).fetchall()
            items = []
            for h in hist:
                # the reason can name a policy or describe what the owner may see: managers only
                msg = h["message"] if manage else ("the check could not run" if h["status"] == "ERROR" else None)
                item = {"at": h["started_at"], "status": h["status"], "message": msg,
                        "load": str(h["triggered_by"] or "").startswith("load:")}          # a check while a file loaded
                if values:
                    item["value"] = h["value"]
                items.append(item)
            # the rule's status is about what the table holds: skipped or stopped rows of a load never reached it
            last = next((i for i in items if not i["load"]), None)
            if last is None:                          # older than the 30 marks shown: look it up on its own
                h = c.execute("SELECT r.status, r.value, r.message, q.started_at FROM quality_results r JOIN quality_runs q "
                              "ON q.id = r.run_id WHERE r.rule_id = ? AND coalesce(q.triggered_by, '') NOT LIKE 'load:%' "
                              "ORDER BY q.started_at DESC, q.rowid DESC LIMIT 1", (rule["id"],)).fetchone()
                if h is not None:
                    msg = h["message"] if manage else ("the check could not run" if h["status"] == "ERROR" else None)
                    last = {"at": h["started_at"], "status": h["status"], "message": msg, "load": False}
                    if values:
                        last["value"] = h["value"]
            rule["last"] = last
            rule["history"] = items
    out = {"ref": ref, "can_manage": manage, "values_shown": values, "rules": rules,
           "schedule": row["schedule"] if row else "off", "enabled": bool(row["enabled"]) if row else True,
           "owner": row["owner"] if row else None, "state": row["state"] if row else "UNKNOWN",
           "state_since": row["state_since"] if row else None, "last_run_at": row["last_run_at"] if row else None,
           "running": bool(row["running"]) if row else False}
    if manage:
        out["notifications"] = json.loads(row["notifications"]) if row else []
    return out


def states_for(user: Dict[str, Any]) -> Dict[str, str]:
    """ref -> state of every table with a run that `user` may read."""
    from web import table_access
    with _conn() as c:
        rows = c.execute("SELECT ref, state FROM quality_tables WHERE last_run_at IS NOT NULL").fetchall()
    out = {}
    for r in rows:
        try:
            cat, sch, tbl = parse_ref(r["ref"])
        except QualityError:
            continue
        if table_access.can_access_table(user, cat, sch, tbl, "READ"):
            out[r["ref"]] = r["state"]
    return out


# ---------------------------------------------------------------- HTTP (/api/quality/*)
from fastapi import APIRouter, Body, Depends, HTTPException    # noqa: E402
from web.auth import get_current_user                         # noqa: E402

router = APIRouter(tags=["quality"])


async def _http(fn, *args):
    import asyncio
    try:
        return await asyncio.to_thread(fn, *args)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=404, detail="Table not found")
    except QualityError as exc:
        raise HTTPException(status_code=409 if "running already" in str(exc) else 400, detail=str(exc))


def _visible(ref: str, user: Dict[str, Any]) -> str:
    """The ref when `user` may read the table, else LookupError (404, like an unknown table)."""
    from web import table_access
    try:
        cat, sch, tbl = parse_ref(ref)
    except QualityError:
        raise LookupError(ref) from None
    if not table_access.can_access_table(user, cat, sch, tbl, "READ"):
        raise LookupError(ref)
    return f"{cat}.{sch}.{tbl}"


def _rule_of(ref: str, rule_id: str) -> str:
    row = _rule_row(rule_id)
    if row["ref"] != ref:
        raise LookupError(rule_id)
    return row["id"]


@router.get("/api/quality/states")
async def quality_states(user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(states_for, user)


@router.get("/api/quality/tables/{catalog}/{schema}/{table}")
async def quality_view(catalog: str, schema: str, table: str, user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(lambda: view(_visible(f"{catalog}.{schema}.{table}", user), user))


@router.put("/api/quality/tables/{catalog}/{schema}/{table}/schedule")
async def quality_schedule(catalog: str, schema: str, table: str, payload: Dict[str, Any] = Body(...),
                           user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(lambda: set_schedule(_visible(f"{catalog}.{schema}.{table}", user), payload or {}, user))


@router.post("/api/quality/tables/{catalog}/{schema}/{table}/rules")
async def quality_add_rule(catalog: str, schema: str, table: str, payload: Dict[str, Any] = Body(...),
                           user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(lambda: add_rule(_visible(f"{catalog}.{schema}.{table}", user), payload or {}, user))


@router.put("/api/quality/tables/{catalog}/{schema}/{table}/rules/{rule_id}")
async def quality_update_rule(catalog: str, schema: str, table: str, rule_id: str, payload: Dict[str, Any] = Body(...),
                              user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(lambda: update_rule(_rule_of(_visible(f"{catalog}.{schema}.{table}", user), rule_id), payload or {}, user))


@router.delete("/api/quality/tables/{catalog}/{schema}/{table}/rules/{rule_id}")
async def quality_delete_rule(catalog: str, schema: str, table: str, rule_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    return {"deleted": await _http(lambda: delete_rule(_rule_of(_visible(f"{catalog}.{schema}.{table}", user), rule_id), user))}


def _run_now(ref: str, user: Dict[str, Any]) -> Dict[str, Any]:
    _may_manage(user, ref)
    row = _table_row(ref)
    if row is None:
        raise QualityError("this table has no quality checks")
    out = run_table(ref, {"username": row["owner"]}, f"manual:{user.get('username')}")
    after_run(ref, out)
    return {"state": out["state"], "run_id": out["run_id"]}


def after_run(ref: str, out: Dict[str, Any]) -> None:
    """The messages a run's state change calls for."""
    row = _table_row(ref)
    if row is None:
        return
    texts = {r["id"]: r["text"] for r in list_rules(ref)}
    failing = [texts.get(r["rule_id"], "") for r in out.get("results", []) if r["status"] in ("FAIL", "ERROR")]
    _notify(dict(row), out.get("old_state") or "UNKNOWN", out["state"], failing)


def _notify(row: Dict[str, Any], old_state: str, new_state: str, failing: List[str]) -> None:
    """One message per channel when the state changes (a first OK is not news). It goes to other services, so it names the table,
    its state and the rules that did not pass, never a measured value. The owner's role is checked again at each send."""
    from web import alerts, auth
    changed = new_state != old_state and not (new_state == "OK" and old_state not in ("FAILING", "ERROR"))
    try:
        rules = json.loads(row.get("notifications") or "[]")
    except ValueError:
        rules = []
    if not changed or not rules:
        return
    owner = auth.get_user_by_username(row.get("owner") or "") if row.get("owner") else None
    if not owner or owner.get("is_active", 1) != 1 or owner.get("deleted_at") or owner.get("role") not in alerts.NOTIFY_ROLES:
        from web import deliveries                    # the owner may not send messages (any more): recorded, nothing sent
        deliveries.record_refused(rules, {"source": "quality", "source_id": row.get("ref", ""), "owner": row.get("owner") or ""})
        return
    import html
    ref = row["ref"]
    title = f"Data quality {ref}: {new_state}"
    text = f"The quality checks of {ref} are {new_state} (they were {old_state})."
    if failing:
        text += " Not passing: " + "; ".join(f for f in failing if f)[:1500] + "."
    delivery = {"source": "quality", "source_id": ref, "owner": owner.get("username", "")}
    for rule in rules:
        try:
            if rule.get("channel") == "email":
                from web import email_reports
                res = email_reports.send_email([a.strip() for a in rule["target"].split(",")], title, f"<p>{html.escape(text)}</p>", text,
                                               delivery=delivery)
            elif rule.get("channel") == "slack":
                from web import slack_integration
                res = slack_integration.send_notification(text, webhook_id=rule.get("target") or None, title=title,
                                                          color="#36a64f" if new_state == "OK" else "#d9534f", delivery=delivery)
            else:
                from web import webhook_alerts
                res = webhook_alerts.send_webhook(rule["target"], title, text, data={"table": ref, "state": new_state},
                                                  severity="info" if new_state == "OK" else "error", delivery=delivery)
            if not (res or {}).get("success"):
                logger.warning("quality %s: the %s message was not delivered", ref, rule.get("channel"))
        except Exception as exc:
            logger.warning("quality %s: the %s message failed (%s)", ref, rule.get("channel"), type(exc).__name__)


def _parse_time(text: Optional[str]) -> Optional[datetime.datetime]:
    try:
        return datetime.datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S") if text else None
    except ValueError:
        return None


def is_due(row: Dict[str, Any], now: datetime.datetime) -> bool:
    """Whether a table's scheduled run is due at `now` (server local time). The baseline is the last run, else the set's creation."""
    sched = str(row.get("schedule") or "off")
    if sched == "off" or not row.get("enabled") or row.get("running"):
        return False
    base = _parse_time(row.get("last_run_at")) or _parse_time(row.get("created_at")) or now
    if sched == "hourly" or sched.startswith("every_"):
        hours = 1 if sched == "hourly" else int(sched[6:-1])
        return now - base >= datetime.timedelta(hours=hours)
    if sched.startswith("daily@"):
        hh, mm = (int(x) for x in sched[6:].split(":"))
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if at > now:
            at -= datetime.timedelta(days=1)
        return at > base
    if sched.startswith("cron:"):
        try:
            from croniter import croniter
            return croniter(sched[5:], base).get_next(datetime.datetime) <= now
        except Exception:
            return False
    return False


def due_refs(now: datetime.datetime) -> List[str]:
    with _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM quality_tables WHERE schedule != 'off' AND enabled = 1 AND running = 0")]
    return [r["ref"] for r in rows if is_due(r, now)]


def _scheduled_run(ref: str) -> None:
    row = _table_row(ref)
    if row is None:
        return
    try:
        out = run_table(ref, {"username": row["owner"]}, "scheduler")
    except QualityError as exc:
        logger.info("quality %s: scheduled run skipped (%s)", ref, exc)
        return
    after_run(ref, out)


async def scheduler_loop() -> None:
    """Every 30 s: each due table's checks in a worker thread, one run per table at a time. A run left marked running by a stopped
    studio is cleared first."""
    import asyncio
    try:
        init_quality_db()
        with _conn() as c:
            c.execute("UPDATE quality_tables SET running = 0 WHERE running = 1")
    except Exception as exc:
        logger.warning("quality: the scheduler could not start (%s)", exc)
        return
    active: set = set()

    async def one(ref: str) -> None:
        try:
            await asyncio.to_thread(_scheduled_run, ref)
        except Exception as exc:
            logger.warning("quality %s: scheduled run failed (%s)", ref, type(exc).__name__)
        finally:
            active.discard(ref)

    while True:
        try:
            for ref in await asyncio.to_thread(due_refs, datetime.datetime.now()):
                if ref not in active:
                    active.add(ref)
                    asyncio.create_task(one(ref))
        except Exception as exc:
            logger.warning("quality: scheduler tick failed (%s)", type(exc).__name__)
        await asyncio.sleep(30)


@router.post("/api/quality/tables/{catalog}/{schema}/{table}/run")
async def quality_run(catalog: str, schema: str, table: str, user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(lambda: _run_now(_visible(f"{catalog}.{schema}.{table}", user), user))
