"""The read-only rule of the Postgres gateway (design docs/superpowers/specs/2026-12-15-postgres-gateway-design.md, part 3).

`classify(sql)` accepts exactly one statement of a reading kind and refuses everything else (fail closed: unknown, unparsable, several
statements). Allowed roots are SELECT (also WITH ... SELECT and FROM-first), set operations, VALUES, EXPLAIN of such a query (not
ANALYZE), SHOW and DESCRIBE (both answered from the per-user catalogue, never from the real catalogs). The whole tree is walked, because a
DuckDB statement can hide a write under a reading root (`WITH d AS (DELETE ... RETURNING *) SELECT ...` parses as a SELECT, `CHECKPOINT`
as a column name). The session statements clients send (BEGIN / COMMIT / ROLLBACK, a short list of SETs, SHOW of a reported parameter,
DISCARD ALL, DEALLOCATE) are recognised first and answered by the gateway without running anything.

`bind(sql, values)` replaces `$n` placeholders, found by DuckDB's tokenizer (never inside a string or a comment), with typed SQL literals
in parentheses, so a value can never become SQL and every later check sees the final statement. The database is the last line behind
this: the gateway's connections and catalogs are read-only."""
import datetime
import decimal
import logging
import math
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

MAX_SQL = 256 * 1024


class ReadOnlyError(ValueError):
    """The statement is refused; the text is safe to show to the client. `sqlstate`: 25006 (read-only: something that writes or is not
    a reading statement), 42601 (not understood), 22023 (a parameter value)."""
    def __init__(self, message: str, sqlstate: str = "25006"):
        super().__init__(message)
        self.sqlstate = sqlstate


@dataclass
class Statement:
    kind: str                         # query | explain | show | describe | session
    sql: str
    session: Optional[Dict[str, str]] = None


# ------------------------------------------------------------------ session statements

_LEADING = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)+", re.S)
_TX = re.compile(r"(?is)(begin|start\s+transaction|commit|end|rollback|abort)(?:\s+(?:work|transaction))?(?:\s+[a-z ,]+)?")
_TX_NOOP = re.compile(r"(?is)set\s+(?:session\s+characteristics\s+as\s+)?transaction\s+[a-z ,]+")
_SET = re.compile(r"(?is)set\s+(?:session\s+|local\s+)?([a-z_]+)\s*(?:=|\s+to\s+)\s*(.+)")
_VALUE = re.compile(r"'((?:[^']|'')*)'|([A-Za-z0-9_./+:-]+)")
_SHOW = re.compile(r"(?is)show\s+(transaction\s+isolation\s+level|[a-z_]+)")
_DISCARD = re.compile(r"(?is)discard\s+all")
_DEALLOCATE = re.compile(r"(?is)deallocate\s+(?:prepare\s+)?(?:all|[a-z_][a-z0-9_]*)")

# What a client may SET (each value checked), and what SHOW answers: the parameters the gateway reports at start, nothing of DuckDB.
_SETTABLE = {
    "extra_float_digits": lambda v: re.fullmatch(r"-?\d{1,2}", v) is not None and -15 <= int(v) <= 3,
    "application_name": lambda v: len(v) <= 64 and v.isprintable(),
    "client_encoding": lambda v: v.lower().replace("-", "") in ("utf8", "unicode"),
    "datestyle": lambda v: re.fullmatch(r"(?i)iso(\s*,\s*(mdy|dmy|ymd))?", v) is not None,
    "timezone": lambda v: re.fullmatch(r"[A-Za-z0-9_/+:-]{1,64}", v) is not None,
    "search_path": lambda v: re.fullmatch(r"[A-Za-z0-9_\", $]{1,200}", v) is not None,
    "statement_timeout": lambda v: re.fullmatch(r"\d{1,10}(ms|s|min)?", v) is not None,
}
SHOWABLE = ("server_version", "server_encoding", "client_encoding", "datestyle", "timezone", "integer_datetimes",
            "standard_conforming_strings", "application_name", "extra_float_digits", "search_path", "statement_timeout",
            "transaction_isolation", "transaction_read_only", "default_transaction_read_only", "max_identifier_length", "is_superuser")


def _strip(sql: str) -> str:
    s = _LEADING.sub("", sql or "", count=1).rstrip()
    if s.endswith(";"):
        s = s[:-1].rstrip()
    return s


def _session(s: str) -> Optional[Dict[str, str]]:
    m = _TX.fullmatch(s)
    if m:
        word = m.group(1).split()[0].lower()
        return {"action": {"begin": "begin", "start": "begin", "commit": "commit", "end": "commit"}.get(word, "rollback")}
    if _TX_NOOP.fullmatch(s):
        return {"action": "noop"}
    if _DISCARD.fullmatch(s):
        return {"action": "discard"}
    if _DEALLOCATE.fullmatch(s):
        return {"action": "deallocate"}
    m = _SHOW.fullmatch(s)
    if m:
        name = "transaction_isolation" if len(m.group(1).split()) > 1 else m.group(1).lower()   # SHOW TRANSACTION ISOLATION LEVEL
        if name in SHOWABLE:
            return {"action": "show", "name": name}
        return None                                          # SHOW TABLES and friends: a catalogue statement
    m = _SET.fullmatch(s)
    if m:
        name = m.group(1).lower()
        v = _VALUE.fullmatch(m.group(2).strip())
        if name not in _SETTABLE or not v:
            raise ReadOnlyError(f"SET {name} is not supported here (read-only gateway).")
        value = v.group(1).replace("''", "'") if v.group(1) is not None else v.group(2)
        if not _SETTABLE[name](value):
            raise ReadOnlyError(f"That value of {name} is not supported here.")
        return {"action": "set", "name": name, "value": value}
    return None


# ------------------------------------------------------------------ queries

_DENY_NODES = tuple(t for t in (getattr(__import__("sqlglot").exp, n, None) for n in (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Copy", "Command", "Pragma", "Into", "Set", "Use", "Transaction",
    "Commit", "Rollback", "TruncateTable", "Attach", "Detach", "Install", "Load", "Export", "Grant", "Revoke", "Analyze", "Summarize",
    "Describe", "Show", "Cache", "Uncache", "Refresh", "LoadData")) if t is not None)
_DENY_FUNCS = {"nextval", "setval", "currval", "checkpoint", "force_checkpoint"}


def _parse_one(sql: str):
    import sqlglot
    log = logging.getLogger("sqlglot")
    level = log.level
    log.setLevel(logging.ERROR)                               # "falling back to a Command" warnings: such a statement is refused anyway
    try:
        found = [p for p in sqlglot.parse(sql, read="duckdb") if p is not None]
    except Exception:
        raise ReadOnlyError("This statement could not be understood; only single read queries are accepted.", "42601")
    finally:
        log.setLevel(level)
    if len(found) != 1:
        raise ReadOnlyError("Send one statement at a time." if found else "Empty query.")
    return found[0]


def _check_tree(root) -> None:
    from sqlglot import exp
    for node in root.walk():
        if node is not root and isinstance(node, _DENY_NODES):
            raise ReadOnlyError("Only reading is allowed here: the statement contains a part that writes or changes something.")
        if isinstance(node, exp.Func):
            name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if name in _DENY_FUNCS:
                raise ReadOnlyError(f"The function {name} is not allowed here.")


def classify(sql: str) -> Statement:
    """The kind of one statement, or ReadOnlyError."""
    from sqlglot import exp
    if not isinstance(sql, str) or len(sql) > MAX_SQL or "\x00" in sql:
        raise ReadOnlyError("Query too long or not text.")
    s = _strip(sql)
    if not s:
        raise ReadOnlyError("Empty query.")
    ses = _session(s)
    if ses is not None:
        return Statement("session", sql, ses)
    m = re.match(r"(?is)explain\s+", s)
    if m:
        rest = s[m.end():]
        if re.match(r"(?is)analy[sz]e\b", rest):
            raise ReadOnlyError("EXPLAIN ANALYZE is not allowed here.")
        if classify(rest).kind != "query":
            raise ReadOnlyError("EXPLAIN is allowed for read queries only.")
        return Statement("explain", sql)
    root = _parse_one(s)
    if isinstance(root, (exp.Select, exp.SetOperation, exp.Values)):
        kind = "query"
    elif isinstance(root, exp.Show):
        kind = "show"
    elif isinstance(root, exp.Describe):
        kind = "describe"
    else:
        raise ReadOnlyError("Only reading is allowed here (SELECT, WITH, VALUES, EXPLAIN, SHOW, DESCRIBE).")
    _check_tree(root)
    return Statement(kind, sql)


# ------------------------------------------------------------------ parameters

def _placeholder_spans(sql: str):
    import sqlglot
    try:
        tokens = sqlglot.Dialect.get_or_raise("duckdb").tokenize(sql)
    except Exception:
        raise ReadOnlyError("This statement could not be understood.", "42601")
    spans = []
    for a, b in zip(tokens, tokens[1:]):
        if a.token_type.name == "PARAMETER" and a.text == "$" and b.token_type.name == "NUMBER" and b.start == a.end + 1 \
                and b.text.isdigit():
            spans.append((a.start, b.end + 1, int(b.text)))
    return spans


def placeholders(sql: str) -> List[int]:
    return sorted({n for _, _, n in _placeholder_spans(sql)})


def literal(v: Any) -> str:
    """A value as a DuckDB literal that is a value and nothing else."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int):
        return str(v) if v >= 0 else f"({v})"
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ReadOnlyError("NaN and infinite numbers are not accepted as parameters.", "22023")
        return repr(v) if v >= 0 else f"({v!r})"
    if isinstance(v, decimal.Decimal):
        if not v.is_finite():
            raise ReadOnlyError("NaN and infinite numbers are not accepted as parameters.", "22023")
        return str(v) if v >= 0 else f"({v})"
    if isinstance(v, str):
        if "\x00" in v:
            raise ReadOnlyError("A parameter contains a NUL character.", "22023")
        return "'" + v.replace("'", "''") + "'"
    if isinstance(v, datetime.datetime):
        return f"TIMESTAMPTZ '{v.isoformat(sep=' ')}'" if v.tzinfo else f"TIMESTAMP '{v.isoformat(sep=' ')}'"
    if isinstance(v, datetime.date):
        return f"DATE '{v.isoformat()}'"
    if isinstance(v, datetime.time):
        return f"TIME '{v.isoformat()}'"
    if isinstance(v, uuid.UUID):
        return f"'{v}'::UUID"
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"from_hex('{bytes(v).hex()}')"
    raise ReadOnlyError(f"Parameters of type {type(v).__name__} are not supported.", "22023")


def bind(sql: str, values: List[Any]) -> str:
    """`sql` with every `$n` replaced by literal(values[n-1])."""
    spans = _placeholder_spans(sql)
    lits = [literal(v) for v in values]                       # every value checked, also unused ones
    out = sql
    for start, end, n in sorted(spans, reverse=True):
        if not 1 <= n <= len(lits):
            raise ReadOnlyError(f"No value was sent for parameter ${n}.", "22023")
        out = out[:start] + lits[n - 1] + out[end:]
    return out
