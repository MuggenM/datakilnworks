"""
Time travel inside a query: `t VERSION AS OF n`, `t TIMESTAMP AS OF <time>` and `t AT (VERSION => n | TIMESTAMP => <time>)`.

DuckDB knows none of these forms. `expand()` turns each such reference to a Delta table into `delta_scan('<table path>', version
=> n)` BEFORE governance runs (web/governance/enforce.py `govern`), so the scan is checked like any scan of that table's files:
the caller needs the rights of that table, today's masks and row filters apply to the old rows, and the log that is read is a
checked, pinned copy (web/scan_pins.py). The path comes from the table's own view definition (the same text governance reads).

A time is a literal ('2026-12-01 10:00', with an optional offset; without one it is UTC), a TIMESTAMP / DATE literal or cast,
or current_timestamp / now() / current_date with intervals added or subtracted; it resolves to the last version committed at or
before it. Anything else (a subquery, a column, a function) is refused.

The versions and commit times are read from a pinned copy of the log, never from the table's own folder (a link planted in the
log is refused there), and errors name the version range, never a file's content.

Notebook kernels load this file too (web/kernel_time_travel.py, as `dkw_time_travel_sql`): it imports nothing of `web` at module
level, and with PIN_HISTORY = False reads the log in place, as the kernel's own user (who may read the table's files anyway).
"""
import datetime
import logging
import re
from typing import Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp

logger = logging.getLogger("localspark.time_travel_sql")

_HINT = re.compile(r"\bAS\s+OF\b|\bAT\s*\(|\bBEFORE\s*\(|\btable_changes\s*\(", re.IGNORECASE)
MAX_CHANGE_VERSIONS = 50                       # versions one table_changes() call may cover (each costs two scans)
PIN_HISTORY = True                             # False in a notebook kernel (web/kernel_time_travel.py): it reads as its own user
_NO_DATA_CHANGE = {"OPTIMIZE", "VACUUM START", "VACUUM END", "SET TBLPROPERTIES", "UNSET TBLPROPERTIES"}
_TIME_NODES = (exp.Literal, exp.Cast, exp.TryCast, exp.Interval, exp.Add, exp.Sub, exp.Paren, exp.Neg, exp.CurrentTimestamp,
               exp.CurrentDate, exp.DataType, exp.Var, exp.Identifier)
_NOW_NAMES = {"now", "current_timestamp", "get_current_timestamp", "current_date", "today"}


class TimeTravelError(ValueError):
    """A time-travel reference that cannot be read; the text is meant for the user."""


def has_time_travel(sql: str) -> bool:
    """True when `sql` contains a versioned table reference."""
    if not sql or not _HINT.search(sql):
        return False
    try:
        return any(_versioned(t) for s in sqlglot.parse(sql, read="duckdb") if s is not None for t in s.find_all(exp.Table))
    except Exception:
        return False


def _versioned(tbl: exp.Table):
    return tbl.args.get("version") or tbl.args.get("when") or (
        isinstance(tbl.this, exp.Anonymous) and tags_norm(tbl.this.name) == "table_changes")


def expand(sql: str, con, default_catalog: str = "warehouse") -> str:
    """`sql` with every versioned table reference replaced by a `delta_scan(..., version => n)` of that table; `sql` itself when
    there is none (or it does not parse: the engine then reports the syntax). Raises TimeTravelError."""
    if not sql or not _HINT.search(sql):
        return sql
    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except Exception:
        return sql
    changed = False
    for stmt in statements:
        if stmt is None:
            continue
        ctes = {tags_norm(c.alias_or_name) for c in stmt.find_all(exp.CTE)}
        for tbl in list(stmt.find_all(exp.Table)):
            node = _versioned(tbl)
            if not node:
                continue
            if node is True:
                tbl.replace(_changes_for(tbl, con, default_catalog))
            else:
                tbl.replace(_scan_for(tbl, node, con, default_catalog, ctes))
            changed = True
    if not changed:
        return sql
    return ";\n".join(s.sql(dialect="duckdb") for s in statements if s is not None)


def tags_norm(name: Optional[str]) -> str:
    return (name or "").strip().lower()


def _label(ident: Tuple[str, str, str]) -> str:
    return ".".join(ident)


def _scan_for(tbl: exp.Table, node: exp.Expression, con, default_catalog: str, ctes) -> exp.Table:
    if not isinstance(tbl.this, exp.Identifier):
        raise TimeTravelError("Time travel needs a table name, not a function or a file.")
    name = tags_norm(tbl.name)
    if not tbl.catalog and not tbl.db and name in ctes:
        raise TimeTravelError(f"'{tbl.name}' is a query of this statement (WITH), not a Delta table: it has no versions.")
    ident = (tags_norm(tbl.catalog) or tags_norm(default_catalog) or "warehouse", tags_norm(tbl.db) or "dbo", name)
    path = _table_path(ident, con)
    if isinstance(node, exp.Version):
        kind = str(node.this or "").upper()
        if str(node.args.get("kind") or "").upper() != "AS OF":
            raise TimeTravelError("Only VERSION AS OF and TIMESTAMP AS OF are supported (no ranges).")
    else:
        kind = str(node.args.get("kind") or "").upper()
        if str(node.this or "").upper() != "AT":
            raise TimeTravelError("Only AT (VERSION => n) and AT (TIMESTAMP => ...) are supported.")
    expression = node.args.get("expression")
    history = _history(path, ident)
    if kind == "VERSION":
        version = _version_number(expression)
    elif kind == "TIMESTAMP":
        version = _version_at(_time_ms(expression), history, ident)
    else:
        raise TimeTravelError(f"Unknown time travel kind '{kind}': use VERSION or TIMESTAMP.")
    _check_version(version, history, path, ident)
    alias = tbl.args.get("alias")
    alias_sql = alias.sql(dialect="duckdb") if alias is not None else exp.to_identifier(ident[2]).sql(dialect="duckdb")
    lit = exp.Literal.string(path).sql(dialect="duckdb")
    return sqlglot.parse_one(f"SELECT * FROM delta_scan({lit}, version => {version}) AS {alias_sql}", read="duckdb").find(exp.Table)


def _table_path(ident: Tuple[str, str, str], con) -> str:
    """The local folder of a Delta table, from its view definition. Raises TimeTravelError."""
    try:
        row = con.execute("SELECT sql FROM duckdb_views() WHERE lower(database_name) = ? AND lower(schema_name) = ? "
                          "AND lower(view_name) = ? AND NOT internal", list(ident)).fetchone()
    except Exception:
        row = None
    not_delta = TimeTravelError(f"'{_label(ident)}' is not a Delta table of the lakehouse: time travel needs one.")
    if not row or not row[0]:
        raise not_delta
    try:
        created = sqlglot.parse_one(row[0], read="duckdb")
        body = created.args.get("expression") if isinstance(created, exp.Create) else created
    except Exception:
        raise not_delta from None
    scans = [t for t in body.find_all(exp.Table)] if isinstance(body, exp.Select) else []
    if len(scans) != 1 or not isinstance(scans[0].this, exp.Anonymous) or tags_norm(scans[0].this.name) != "delta_scan":
        raise not_delta
    args = scans[0].this.expressions
    if len(args) != 1 or not isinstance(args[0], exp.Literal) or not args[0].is_string:
        raise not_delta
    path = args[0].this
    if "/.metadata/remote_logs/" in path and PIN_HISTORY:
        # a table in a bucket: its view reads a checked copy of its log (web/remote_logs.py); bring it up to date and scan that copy
        # at the version (never the bucket's own log). Governance maps the copy back to the table for rights, masks and filters.
        from web import remote_logs, scan_pins
        url = remote_logs.url_of(path)
        if not url:
            raise not_delta
        try:
            return remote_logs.mirror(url, con)
        except scan_pins.PinError as exc:
            raise TimeTravelError(remote_logs.public_text(str(exc))) from None
    if not path.startswith("/") or "/.metadata/" in path:
        raise TimeTravelError(f"Time travel is available here for tables stored in the lakehouse; '{_label(ident)}' is in a bucket "
                              "(in the SQL editor it works).")
    return path


def _history(path: str, ident: Tuple[str, str, str]) -> List[Dict]:
    """[{version, timestamp ms}] from a checked, pinned copy of the table's log (oldest first)."""
    from deltalake import DeltaTable
    if "/.metadata/remote_logs/" in path:
        pinned = path                         # a bucket table's log: already a checked copy (_table_path), its paths full addresses
    elif PIN_HISTORY:
        from web import scan_pins
        try:
            pinned = scan_pins.pin(path, delta=True)
        except scan_pins.PinError as exc:
            raise TimeTravelError(scan_pins.public_text(str(exc))) from None
    else:
        pinned = path
    try:
        dt = DeltaTable(pinned)
        latest = dt.version()
        out = []
        for h in dt.history():
            if h.get("version") is not None:
                out.append({"version": int(h["version"]), "timestamp": int(h.get("timestamp") or 0),
                            "operation": str(h.get("operation") or "").upper()})
    except Exception as exc:
        logger.info("time travel: the log of %s could not be read: %s", _label(ident), exc)
        raise TimeTravelError(f"The history of '{_label(ident)}' cannot be read.") from None
    out.sort(key=lambda h: h["version"])
    return [{"latest": latest, "pinned": pinned}] + out


def _version_number(expression) -> int:
    if isinstance(expression, exp.Literal) and not expression.is_string and re.fullmatch(r"\d{1,12}", expression.this or ""):
        return int(expression.this)
    raise TimeTravelError("VERSION AS OF needs a version number (0, 1, 2, ...).")


def _time_ms(expression) -> int:
    """Epoch milliseconds of a time expression (literal, TIMESTAMP / DATE cast, now() +/- intervals); else TimeTravelError."""
    if expression is None:
        raise TimeTravelError("TIMESTAMP AS OF needs a time.")
    for node in expression.walk():
        if isinstance(node, exp.Anonymous) and tags_norm(node.name) in _NOW_NAMES:
            continue
        if isinstance(node, exp.Func) and not isinstance(node, (exp.Cast, exp.TryCast, exp.CurrentTimestamp, exp.CurrentDate)):
            raise TimeTravelError("The time must be a literal time or current_timestamp with intervals, not a function or a query.")
        if not isinstance(node, _TIME_NODES + (exp.Anonymous,)):
            raise TimeTravelError("The time must be a literal time or current_timestamp with intervals, not a column or a query.")
    import duckdb
    con = duckdb.connect()
    try:
        con.execute("SET TimeZone = 'UTC'")
        value = con.execute(f"SELECT epoch_ms(CAST({expression.sql(dialect='duckdb')} AS TIMESTAMPTZ))").fetchone()[0]
    except Exception:
        raise TimeTravelError(f"{expression.sql(dialect='duckdb')} is not a time (use e.g. '2026-12-01 10:30:00').") from None
    finally:
        con.close()
    return int(value)


def _iso(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _version_at(ms: int, history: List[Dict], ident) -> int:
    commits = history[1:]
    before = [h for h in commits if h["timestamp"] <= ms]
    if not before:
        first = commits[0] if commits else None
        raise TimeTravelError(f"{_iso(ms)} is before the first version of '{_label(ident)}'"
                              + (f" ({_iso(first['timestamp'])})." if first else "."))
    return max(h["version"] for h in before)


def _check_version(version: int, history: List[Dict], path: str, ident) -> None:
    latest = history[0]["latest"]
    if version > latest:
        raise TimeTravelError(f"'{_label(ident)}' has no version {version}: it has versions 0 to {latest}.")
    from deltalake import DeltaTable
    try:
        DeltaTable(history[0]["pinned"], version=version)
    except Exception:
        raise TimeTravelError(f"Version {version} of '{_label(ident)}' is no longer available: its history was cleaned up.") from None


# ---------------------------------------------------------------- the change feed: table_changes('c.s.t', start [, end])

def _changes_for(tbl: exp.Table, con, default_catalog: str) -> exp.Expression:
    """`table_changes('c.s.t', start [, end])` -> the rows each version inserted and deleted, as a subquery of versioned scans
    (an update is a delete of the old row and an insert of the new one). start / end: a version number or a time."""
    args = list(tbl.this.expressions)
    if not 2 <= len(args) <= 3 or not isinstance(args[0], exp.Literal) or not args[0].is_string:
        raise TimeTravelError("Write it as table_changes('catalog.schema.table', start [, end]): the table's name as text, "
                              "then a version number or a time.")
    try:
        named = exp.to_table(args[0].this, dialect="duckdb")
    except Exception:
        raise TimeTravelError(f"'{args[0].this}' is not a table name.") from None
    ident = (tags_norm(named.catalog) or tags_norm(default_catalog) or "warehouse", tags_norm(named.db) or "dbo", tags_norm(named.name))
    path = _table_path(ident, con)
    history = _history(path, ident)
    latest, commits = history[0]["latest"], history[1:]
    start = _bound(args[1], commits, ident, first=True)
    end = _bound(args[2], commits, ident, first=False) if len(args) == 3 else latest
    if start > latest:
        raise TimeTravelError(f"'{_label(ident)}' has no version {start}: it has versions 0 to {latest}.")
    if end > latest:
        raise TimeTravelError(f"'{_label(ident)}' has no version {end}: it has versions 0 to {latest}.")
    if end < start:
        raise TimeTravelError(f"The end ({end}) is before the start ({start}).")
    if end - start + 1 > MAX_CHANGE_VERSIONS:
        raise TimeTravelError(f"table_changes covers at most {MAX_CHANGE_VERSIONS} versions at once; ask for {start} to "
                              f"{start + MAX_CHANGE_VERSIONS - 1}, then the next ones.")
    columns = _columns_by_version(history[0]["pinned"], range(max(start - 1, 0), end + 1), ident)
    if len({columns[v] for v in columns}) > 1:
        changed = next(v for v in sorted(columns) if v > min(columns) and columns[v] != columns[v - 1])
        raise TimeTravelError(f"The columns of '{_label(ident)}' changed at version {changed}: ask for the versions before "
                              f"it or after it.")
    stamps = {h["version"]: h["timestamp"] for h in commits}
    ops = {h["version"]: h["operation"] for h in commits}
    lit = exp.Literal.string(path).sql(dialect="duckdb")
    scan = lambda v: f"SELECT * FROM delta_scan({lit}, version => {v})"
    extra = lambda kind, v: f"'{kind}' AS _change_type, {v} AS _commit_version, epoch_ms({int(stamps.get(v, 0))}) AS _commit_timestamp"
    parts = []
    for v in range(start, end + 1):
        if v > 0 and ops.get(v) in _NO_DATA_CHANGE:
            continue
        if v == 0:
            parts.append(f"SELECT *, {extra('insert', 0)} FROM ({scan(0)})")
            continue
        parts.append(f"SELECT *, {extra('insert', v)} FROM ({scan(v)} EXCEPT ALL {scan(v - 1)})")
        parts.append(f"SELECT *, {extra('delete', v)} FROM ({scan(v - 1)} EXCEPT ALL {scan(v)})")
    if not parts:
        parts.append(f"SELECT *, {extra('insert', end)} FROM ({scan(end)}) WHERE false")
    alias = tbl.args.get("alias")
    alias_sql = alias.sql(dialect="duckdb") if alias is not None else "table_changes"
    wrapped = sqlglot.parse_one(f"SELECT * FROM ({' UNION ALL '.join(parts)}) AS {alias_sql}", read="duckdb")
    return wrapped.find(exp.From).this


def _bound(arg, commits: List[Dict], ident, *, first: bool) -> int:
    """A version number, or a time: the first version at or after it (start) / the last at or before it (end)."""
    if isinstance(arg, exp.Literal) and not arg.is_string:
        return _version_number(arg)
    ms = _time_ms(arg)
    if first:
        later = [h["version"] for h in commits if h["timestamp"] >= ms]
        if not later:
            raise TimeTravelError(f"No version of '{_label(ident)}' was committed after {_iso(ms)}.")
        return min(later)
    return _version_at(ms, [{}] + commits, ident)


def _columns_by_version(pinned: str, versions, ident) -> Dict[int, tuple]:
    from deltalake import DeltaTable
    out = {}
    for v in versions:
        try:
            schema = DeltaTable(pinned, version=v).schema()
        except Exception:
            raise TimeTravelError(f"Version {v} of '{_label(ident)}' is no longer available: its history was cleaned up.") from None
        out[v] = tuple((f.name, str(f.type)) for f in schema.fields)
    return out
