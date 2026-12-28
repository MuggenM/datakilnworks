"""App forms that write records (design docs/superpowers/specs/2026-12-28-app-forms-design.md).

A Form block on an app page (a dashboard with pages) carries its whole action in `widget["form"]`: target table, mode, key,
fields, fixed columns. The browser sends only values, key, `before` and a request id; the server builds every write from the
SAVED definition and runs it as the viewer. Dashboards without pages never get these blocks (user decision 2026-12-27).
"""
from __future__ import annotations

import datetime
import decimal
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.app_forms")

MODES = ("insert", "update", "upsert", "delete")
FIELD_TYPES = ("text", "number", "integer", "date", "datetime", "boolean", "select")
VARIABLES = ("$user", "$now", "$app", "$form")
MAX_FIELDS = 50
MAX_FIXED = 20
MAX_KEY = 4
MAX_OPTIONS = 200
MAX_OPTION_LEN = 200
MAX_TEXT = 10000
DEFAULT_TEXT = 500
MAX_LITERAL = 500
MAX_FORMS_PER_APP = 20

_NAME_RE = re.compile(r"[A-Za-z0-9_]+")
_INT_RANGE = {"byte": 2 ** 7, "short": 2 ** 15, "integer": 2 ** 31, "long": 2 ** 63}
_DECIMAL_RE = re.compile(r"decimal\((\d+),\s*(\d+)\)")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MIDNIGHT_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]00:00(:00(\.0+)?)?")


class FormError(ValueError):
    """A definition or a submitted value that is not acceptable; the message is safe to show."""
    status = 400


class FormRefused(FormError):
    """The caller may not do this (rights, governance)."""
    status = 403


class FormConflict(FormError):
    """The row or the table changed meanwhile; reload and try again."""
    status = 409


class FormFailed(FormError):
    """Something unexpected went wrong on the server (audited with its class only); nothing is known to be written."""
    status = 500


# --------------------------------------------------------------------------------------------------------------------
# The target table
# --------------------------------------------------------------------------------------------------------------------

def parse_ref(ref: Any) -> Tuple[str, str, str]:
    parts = str(ref or "").strip().split(".")
    if len(parts) != 3 or not all(_NAME_RE.fullmatch(p) for p in parts):
        raise FormError("The target must be a table named catalog.schema.table.")
    return parts[0].lower(), parts[1].lower(), parts[2].lower()


def _type_name(t: Any) -> Optional[str]:
    """The Delta type of a column as text (long, string, decimal(12,2), timestamp, ...); None for a list, map or struct."""
    if type(t).__name__ != "PrimitiveType":
        return None
    return str(getattr(t, "type", "") or "").lower() or None


def table_schema(ref: str) -> Tuple[str, Optional[Dict[str, str]], Dict[str, Tuple[str, Optional[str], bool]]]:
    """(location, storage_options, {lower name: (name, delta type or None, nullable)}) of a writable Delta table."""
    from web import autoloader
    from web.permissions import is_reserved_schema
    cat, sch, tbl = parse_ref(ref)
    if cat == "portal":
        raise FormError("Forms cannot write to the portal catalog.")
    if is_reserved_schema(cat, sch) or sch.startswith("."):
        raise FormError(f"{cat}.{sch} is not a schema a form can write to.")
    try:
        location, opts = autoloader.resolve_target(cat, sch, tbl)
    except autoloader.TargetError as exc:
        raise FormError(str(exc)) from None
    from deltalake import DeltaTable
    if not opts and "://" not in location:
        from web import scan_pins
        if not os.path.isdir(location) and not os.path.islink(location):
            raise FormError(f"The table {cat}.{sch}.{tbl} does not exist.")
        try:
            scan_pins.check_table(location)      # a link in the table's folder (planted by a kernel or a dbt run) is never followed
        except scan_pins.PinError:
            raise FormError(f"The table {cat}.{sch}.{tbl} cannot be written by a form: its folder contains a link.") from None
    try:
        dt = DeltaTable(location, storage_options=opts) if opts else DeltaTable(location)
    except Exception:
        raise FormError(f"The table {cat}.{sch}.{tbl} does not exist.") from None
    cols = {f.name.lower(): (f.name, _type_name(f.type), bool(f.nullable)) for f in dt.schema().fields}
    return location, opts, cols


# --------------------------------------------------------------------------------------------------------------------
# Field types against column types
# --------------------------------------------------------------------------------------------------------------------

def _kind(delta_type: Optional[str]) -> Optional[str]:
    if not delta_type:
        return None
    if delta_type == "string":
        return "string"
    if delta_type in _INT_RANGE:
        return "int"
    if delta_type in ("double", "float") or _DECIMAL_RE.fullmatch(delta_type):
        return "float"
    if delta_type == "boolean":
        return "boolean"
    if delta_type == "date":
        return "date"
    if delta_type in ("timestamp", "timestamp_ntz"):
        return "timestamp"
    return None


_FITS = {"text": {"string"}, "number": {"int", "float"}, "integer": {"int"}, "date": {"date"}, "datetime": {"timestamp"},
         "boolean": {"boolean"}, "select": {"string", "int", "float"}}


def _field_type_for(delta_type: Optional[str]) -> Optional[str]:
    """The natural field type of a column (for parsing a fixed literal)."""
    return {"string": "text", "int": "integer", "float": "number", "boolean": "boolean", "date": "date",
            "timestamp": "datetime"}.get(_kind(delta_type) or "")


# --------------------------------------------------------------------------------------------------------------------
# Values
# --------------------------------------------------------------------------------------------------------------------

def _empty(raw: Any) -> bool:
    return raw is None or (isinstance(raw, str) and raw.strip() == "")


def _number(raw: Any, label: str) -> decimal.Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise FormError(f"{label}: give a number.")
    try:
        d = decimal.Decimal(str(raw).strip())
    except decimal.InvalidOperation:
        raise FormError(f"{label}: give a number.") from None
    if not d.is_finite():
        raise FormError(f"{label}: give a finite number.")
    return d


def _column_number(d: decimal.Decimal, delta_type: str, label: str) -> Any:
    if delta_type in _INT_RANGE:
        if d != d.to_integral_value():
            raise FormError(f"{label}: give a whole number.")
        n = int(d)
        lim = _INT_RANGE[delta_type]
        if not -lim <= n < lim:
            raise FormError(f"{label}: the number is too large for this column.")
        return n
    m = _DECIMAL_RE.fullmatch(delta_type)
    if m:
        precision, scale = int(m.group(1)), int(m.group(2))
        exp = d.as_tuple().exponent
        if isinstance(exp, int) and -exp > scale:
            raise FormError(f"{label}: at most {scale} decimals.")
        if len(d.quantize(decimal.Decimal(1).scaleb(-scale)).as_tuple().digits) > precision:
            raise FormError(f"{label}: the number is too large for this column.")
        return d
    f = float(d)
    if not math.isfinite(f):
        raise FormError(f"{label}: the number is too large for this column.")
    return f


def parse_value(field: Dict[str, Any], delta_type: str, raw: Any) -> Any:
    """A submitted value as the typed Python value for the column; FormError when it does not fit. Never coerced beyond parsing."""
    label = field.get("label") or field.get("column") or "A field"
    ftype = field.get("type")
    if ftype != "boolean" and _empty(raw):
        if field.get("required"):
            raise FormError(f"{label} is required.")
        return None
    if ftype == "boolean":
        if raw is None or raw == "":
            if field.get("required"):
                raise FormError(f"{label} is required.")
            return None
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
            return raw.strip().lower() == "true"
        raise FormError(f"{label}: give true or false.")
    if ftype == "text":
        if not isinstance(raw, str):
            raise FormError(f"{label}: give text.")
        if "\x00" in raw:
            raise FormError(f"{label}: the text contains a character that cannot be stored.")
        limit = min(int(field.get("max_length") or DEFAULT_TEXT), MAX_TEXT)
        if len(raw) > limit:
            raise FormError(f"{label}: at most {limit} characters.")
        return raw
    if ftype == "select":
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise FormError(f"{label}: choose one of the options.")
        text = str(raw)
        if text not in (field.get("options") or []):
            raise FormError(f"{label}: choose one of the options.")
        if _kind(delta_type) == "string":
            return text
        return _column_number(_number(text, label), delta_type, label)
    if ftype in ("number", "integer"):
        d = _number(raw, label)
        if ftype == "integer" and d != d.to_integral_value():
            raise FormError(f"{label}: give a whole number.")
        for bound, op in (("min", "<"), ("max", ">")):
            b = field.get(bound)
            if b is not None and ((op == "<" and d < decimal.Decimal(str(b))) or (op == ">" and d > decimal.Decimal(str(b)))):
                raise FormError(f"{label}: at {'least' if bound == 'min' else 'most'} {b}.")
        return _column_number(d, delta_type, label)
    if ftype == "date":
        if isinstance(raw, str) and _MIDNIGHT_RE.fullmatch(raw.strip()):
            raw = raw.strip()[:10]      # a DATE read back from a query row comes as a datetime at midnight
        if not isinstance(raw, str) or not _DATE_RE.fullmatch(raw.strip()):
            raise FormError(f"{label}: give a date (YYYY-MM-DD).")
        try:
            return datetime.date.fromisoformat(raw.strip())
        except ValueError:
            raise FormError(f"{label}: give a date (YYYY-MM-DD).") from None
    if ftype == "datetime":
        if not isinstance(raw, str):
            raise FormError(f"{label}: give a date and time.")
        try:
            v = datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            raise FormError(f"{label}: give a date and time.") from None
        if delta_type == "timestamp":
            v = v.replace(tzinfo=datetime.timezone.utc) if v.tzinfo is None else v.astimezone(datetime.timezone.utc)
        elif v.tzinfo is not None:
            v = v.replace(tzinfo=None)
        return v
    raise FormError(f"{label}: unknown field type.")


def ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _same(col_sql: str, delta_type: str, value: Any) -> str:
    """Null-safe equality as delta-rs accepts it for every column type: `IS NOT DISTINCT FROM` with a text literal fails on a
    timestamp without zone ("Invalid comparison operation: Timestamp <= Utf8"), `=` does not; for a value both mean the same."""
    if value is None:
        return f"({col_sql} IS NULL)"
    if isinstance(value, float) and value != value:     # NaN equals nothing, itself included
        return f"(isnan({col_sql}))"
    m = _DECIMAL_RE.fullmatch(delta_type or "")
    if m:
        # as text at the column's scale: next to another condition delta-rs prunes files by their decimal statistics, which it
        # reads as floats, and a decimal with many digits then matched no file at all
        q = decimal.Decimal(value).quantize(decimal.Decimal(1).scaleb(-int(m.group(2))))
        return f"(CAST({col_sql} AS VARCHAR) = '{format(q, 'f')}')"
    return f"({col_sql} = {literal(delta_type, value)})"


_NON_FINITE = {"NaN": float("nan"), "Infinity": float("inf"), "-Infinity": float("-inf")}


def _row_value(field: Dict[str, Any], delta_type: str, raw: Any) -> Any:
    """A value as an editable table's row carries it (`before`, an unchanged field): like parse_value, plus the texts a row uses
    for what JSON cannot carry exactly (dashboards.exact_value: NaN / Infinity of a float column)."""
    if raw is None:
        return None
    if _kind(delta_type) == "float" and isinstance(raw, str) and raw in _NON_FINITE:
        return _NON_FINITE[raw]
    return parse_value(dict(field, required=False, min=None, max=None, max_length=MAX_TEXT), delta_type, raw)


def literal(delta_type: str, value: Any) -> str:
    """A SQL literal (delta-rs predicates) of a parsed value of this column type."""
    if value is None:
        return "NULL"
    kind = _kind(delta_type)
    if kind == "string":
        return "'" + str(value).replace("'", "''") + "'"
    if kind == "boolean":
        return "true" if value else "false"
    if kind == "int":
        return str(int(value))
    m = _DECIMAL_RE.fullmatch(delta_type or "")
    if m:
        # arrow_cast, not CAST: delta-rs compares a CAST('...' AS DECIMAL) through a float, so a decimal with many digits
        # never matched its own row (a false "changed meanwhile")
        return f"arrow_cast('{format(decimal.Decimal(value), 'f')}', 'Decimal128({m.group(1)}, {m.group(2)})')"
    if kind == "float":
        f = float(value)
        if not math.isfinite(f):          # only from a table row (NaN, Infinity): delta-rs reads these casts
            return "CAST('NaN' AS DOUBLE)" if f != f else ("CAST('Infinity' AS DOUBLE)" if f > 0 else "CAST('-Infinity' AS DOUBLE)")
        return repr(f)
    if kind == "date":
        return f"CAST('{value.isoformat()}' AS DATE)"
    if kind == "timestamp":
        # delta-rs cannot compare a CAST(... AS TIMESTAMP) with a time-zone column; an ISO text literal it casts itself
        if delta_type == "timestamp":
            v = value.astimezone(datetime.timezone.utc) if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
            return "'" + v.replace(tzinfo=None).isoformat() + "Z'"
        return "'" + (value.replace(tzinfo=None) if value.tzinfo else value).isoformat() + "'"
    raise FormError("This column type cannot be compared.")


# --------------------------------------------------------------------------------------------------------------------
# Cleaning the definition
# --------------------------------------------------------------------------------------------------------------------

def _text(v: Any, what: str, limit: int) -> str:
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > limit or "\x00" in v:
        raise FormError(f"{what} must be text of at most {limit} characters.")
    return v.strip()


def _bound(v: Any, what: str) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise FormError(f"{what} must be a number.")
    try:
        f = float(v)
    except ValueError:
        raise FormError(f"{what} must be a number.") from None
    if not math.isfinite(f):
        raise FormError(f"{what} must be a finite number.")
    return int(f) if f == int(f) else f


def _column(cols: Dict[str, Tuple[str, Optional[str], bool]], name: Any, what: str) -> Tuple[str, Optional[str], bool]:
    if not isinstance(name, str) or not name.strip():
        raise FormError(f"{what}: name a column.")
    c = cols.get(name.strip().lower())
    if c is None:
        raise FormError(f"{what}: the table has no column '{name.strip()[:64]}'.")
    return c


def clean_form(w: Dict[str, Any], user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The cleaned `form` part of a Form block. `user` given = that user must be allowed to WRITE the target."""
    f = w.get("form")
    if not isinstance(f, dict):
        raise FormError("A form needs its definition (target table, mode and fields).")
    cat, sch, tbl = parse_ref(f.get("target"))
    target = f"{cat}.{sch}.{tbl}"
    _loc, _opts, cols = table_schema(target)
    if user is not None:
        from web.table_access import can_access_table
        if not can_access_table(user, cat, sch, tbl, "WRITE"):
            raise FormRefused(f"You may not write to {target}, so a form cannot point at it.")
    mode = f.get("mode")
    if mode not in MODES:
        raise FormError(f"The form's mode must be one of {', '.join(MODES)}.")
    used: Dict[str, str] = {}

    def take(name: str, what: str) -> None:
        if name.lower() in used:
            raise FormError(f"The column '{name}' is used twice in the form.")
        used[name.lower()] = what

    key: List[str] = []
    raw_key = f.get("key") or []
    if mode == "insert":
        if raw_key:
            raise FormError("An insert form has no key.")
    else:
        if not isinstance(raw_key, list) or not 1 <= len(raw_key) <= MAX_KEY:
            raise FormError(f"A{'n' if mode in ('update', 'upsert') else ''} {mode} form needs 1 to {MAX_KEY} key columns.")
        for k in raw_key:
            name, dtype, _n = _column(cols, k, "Key")
            if _kind(dtype) is None:
                raise FormError(f"The key column '{name}' has a type a form cannot compare.")
            take(name, "key")
            key.append(name)

    raw_fields = f.get("fields") or []
    if not isinstance(raw_fields, list) or len(raw_fields) > MAX_FIELDS:
        raise FormError(f"A form has at most {MAX_FIELDS} fields.")
    if mode != "delete" and not raw_fields:
        raise FormError("The form needs at least one field.")
    if mode == "delete" and raw_fields:
        raise FormError("A delete form has no fields: it removes the row by its key.")
    fields: List[Dict[str, Any]] = []
    for i, rf in enumerate(raw_fields):
        if not isinstance(rf, dict):
            raise FormError("Each field must be an object.")
        name, dtype, nullable = _column(cols, rf.get("column"), f"Field {i + 1}")
        ftype = rf.get("type")
        if ftype not in FIELD_TYPES:
            raise FormError(f"Field '{name}': the type must be one of {', '.join(FIELD_TYPES)}.")
        kind = _kind(dtype)
        if kind is None or kind not in _FITS[ftype]:
            raise FormError(f"Field '{name}': a {ftype} field cannot write a column of type {dtype or 'list / map / struct'}.")
        take(name, "field")
        c: Dict[str, Any] = {"column": name, "label": _text(rf.get("label"), f"Field '{name}' label", 80) or name,
                             "type": ftype, "required": bool(rf.get("required")) or not nullable}   # a column that cannot be empty
        if ftype in ("number", "integer"):
            c["min"], c["max"] = _bound(rf.get("min"), f"Field '{name}' minimum"), _bound(rf.get("max"), f"Field '{name}' maximum")
            if c["min"] is not None and c["max"] is not None and c["min"] > c["max"]:
                raise FormError(f"Field '{name}': the minimum is above the maximum.")
        if ftype == "text":
            ml = rf.get("max_length")
            if ml in (None, ""):
                ml = DEFAULT_TEXT
            if isinstance(ml, bool) or not isinstance(ml, int) or not 1 <= ml <= MAX_TEXT:
                raise FormError(f"Field '{name}': the length limit must be 1 to {MAX_TEXT}.")
            c["max_length"] = ml
        if ftype == "select":
            opts = rf.get("options")
            if not isinstance(opts, list) or not 1 <= len(opts) <= MAX_OPTIONS:
                raise FormError(f"Field '{name}': give 1 to {MAX_OPTIONS} options.")
            clean_opts = []
            for o in opts:
                if isinstance(o, bool) or not isinstance(o, (str, int, float)) or len(str(o)) > MAX_OPTION_LEN or "\x00" in str(o):
                    raise FormError(f"Field '{name}': each option is a text of at most {MAX_OPTION_LEN} characters.")
                text = str(o).strip()
                if kind != "string":
                    _column_number(_number(text, f"Field '{name}' option"), dtype, f"Field '{name}' option")
                if text and text not in clean_opts:
                    clean_opts.append(text)
            if not clean_opts:
                raise FormError(f"Field '{name}': give at least one option.")
            c["options"] = clean_opts
        fields.append(c)

    raw_fixed = f.get("fixed") or {}
    if not isinstance(raw_fixed, dict) or len(raw_fixed) > MAX_FIXED:
        raise FormError(f"A form has at most {MAX_FIXED} fixed columns.")
    if mode == "delete" and raw_fixed:
        raise FormError("A delete form has no fixed columns.")
    fixed: Dict[str, Any] = {}
    for col, val in raw_fixed.items():
        name, dtype, _n = _column(cols, col, "Fixed column")
        kind = _kind(dtype)
        take(name, "fixed")
        if isinstance(val, str) and val.startswith("$"):
            if val not in VARIABLES:
                raise FormError(f"Fixed column '{name}': {val[:20]} is not one of {', '.join(VARIABLES)}.")
            if val == "$now" and kind not in ("timestamp", "date"):
                raise FormError(f"Fixed column '{name}': $now needs a date or timestamp column.")
            if val != "$now" and kind != "string":
                raise FormError(f"Fixed column '{name}': {val} needs a text column.")
            fixed[name] = val
            continue
        if isinstance(val, str) and (len(val) > MAX_LITERAL or "\x00" in val):
            raise FormError(f"Fixed column '{name}': at most {MAX_LITERAL} characters.")
        ftype = _field_type_for(dtype)
        if ftype is None or val is None or not isinstance(val, (str, int, float, bool)):
            raise FormError(f"Fixed column '{name}': the value does not fit the column.")
        try:
            parse_value({"column": name, "label": f"Fixed column '{name}'", "type": ftype}, dtype, val)
        except FormError:
            raise FormError(f"Fixed column '{name}': the value does not fit the column.") from None
        fixed[name] = val

    own = f.get("own_rows_column")
    own_col = None
    if own not in (None, ""):
        if mode == "insert":
            raise FormError("An insert form has no own-rows column (use a fixed $user column).")
        name, dtype, _n = _column(cols, own, "Own-rows column")
        if _kind(dtype) != "string":
            raise FormError(f"The own-rows column '{name}' must be a text column.")
        own_col = name

    if mode == "delete" and not f.get("allow_delete"):
        raise FormError("A delete form must be switched on explicitly (allow deleting rows).")
    if mode in ("insert", "upsert"):
        for lname, (name, dtype, nullable) in cols.items():
            if nullable:
                continue
            req = any(x["column"] == name and x["required"] for x in fields) or name in fixed or name in key
            if not req:
                raise FormError(f"The column '{name}' cannot be empty: make it a required field or a fixed column.")
    return {"target": target, "mode": mode, "key": key, "fields": fields, "fixed": fixed, "own_rows_column": own_col,
            "allow_delete": bool(f.get("allow_delete")) if mode == "delete" else False,
            "allow_subject_writes": bool(f.get("allow_subject_writes")),
            "submit_label": _text(f.get("submit_label"), "The button text", 40) or ("Delete" if mode == "delete" else "Save")}


def clean_editable(w: Dict[str, Any], form_ids: Dict[str, str]) -> Dict[str, Any]:
    """The edit / delete form references of an Editable table block. `form_ids`: id -> mode of the app's form blocks."""
    edit, delete = w.get("edit_form") or None, w.get("delete_form") or None
    if not edit and not delete:
        raise FormError("An editable table needs the form it edits with (an update or upsert form) or a delete form.")
    out: Dict[str, Any] = {}
    if edit:
        if edit not in form_ids:
            raise FormError("The editable table's edit form is not a form block of this app.")
        if form_ids[edit] not in ("update", "upsert"):
            raise FormError("The editable table edits with an update or upsert form.")
        out["edit_form"] = edit
    if delete:
        if delete not in form_ids:
            raise FormError("The editable table's delete form is not a form block of this app.")
        if form_ids[delete] != "delete":
            raise FormError("The editable table's delete form must be a delete form.")
        out["delete_form"] = delete
    return out


# --------------------------------------------------------------------------------------------------------------------
# Request ids (a double click or a retry writes once)
# --------------------------------------------------------------------------------------------------------------------

import json
import os
import sqlite3
import threading
import time
import uuid

REQUEST_DAYS = 7
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_FORM_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_FORM_LOCKS_GUARD = threading.Lock()


def _db_path() -> str:
    wh = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
    return os.path.join(wh, ".metadata", "app_forms.db")


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_db_path()), exist_ok=True)
    c = sqlite3.connect(_db_path(), timeout=30)
    c.execute("""CREATE TABLE IF NOT EXISTS form_requests (
        dashboard_id TEXT NOT NULL, widget_id TEXT NOT NULL, username TEXT NOT NULL, request_id TEXT NOT NULL,
        answer TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (dashboard_id, widget_id, username, request_id))""")
    return c


def init_db() -> None:
    _conn().close()


def prune() -> int:
    """Drops request ids older than REQUEST_DAYS (called from the cron loop)."""
    if not os.path.exists(_db_path()):
        return 0
    c = _conn()
    try:
        with c:
            return c.execute("DELETE FROM form_requests WHERE created_at < ?", (time.time() - REQUEST_DAYS * 86400,)).rowcount
    finally:
        c.close()


def _stored_answer(dash_id: str, wid: str, username: str, rid: str) -> Optional[Dict[str, Any]]:
    if not os.path.exists(_db_path()):
        return None
    c = _conn()
    try:
        row = c.execute("SELECT answer FROM form_requests WHERE dashboard_id = ? AND widget_id = ? AND username = ? AND request_id = ?",
                        (dash_id, wid, username, rid)).fetchone()
    finally:
        c.close()
    return json.loads(row[0]) if row else None


def _store_answer(dash_id: str, wid: str, username: str, rid: str, answer: Dict[str, Any]) -> None:
    c = _conn()
    try:
        with c:
            c.execute("INSERT OR REPLACE INTO form_requests VALUES (?, ?, ?, ?, ?, ?)",
                      (dash_id, wid, username, rid, json.dumps(answer), time.time()))
    finally:
        c.close()


def _lock_for(target: str) -> threading.Lock:
    """One lock per TABLE: two forms (or apps) writing the same table check and write one after the other, so an upsert of a
    key another form is adding at the same moment sees that row."""
    with _FORM_LOCKS_GUARD:
        return _FORM_LOCKS.setdefault(target.strip().lower(), threading.Lock())


HISTORY_LOOKBACK = 50


def _written_before(target: str, dash_id: str, wid: str, username: str, rid: str, mode: str) -> Optional[Dict[str, Any]]:
    """The answer of a request that was already committed (its id is in the commit's metadata) although its answer was never
    stored: a retry then writes nothing again."""
    from deltalake import DeltaTable
    try:
        location, opts, _cols = table_schema(target)
        dt = DeltaTable(location, storage_options=opts) if opts else DeltaTable(location)
        for h in dt.history(limit=HISTORY_LOOKBACK):
            if (h.get("dkw.request"), h.get("dkw.form"), h.get("dkw.app"), h.get("dkw.user")) == (rid, wid, dash_id, username):
                v = int(h.get("version"))
                return {"success": True, "mode": mode, "rows": 1, "version": v,
                        "message": f"Saved: this was already written. The table is at version {v}."}
    except FormError:
        raise
    except Exception as exc:
        logger.warning("app form history lookup failed: %s", type(exc).__name__)
    return None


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
        logger.warning("app form audit not written: %s", type(exc).__name__)


# --------------------------------------------------------------------------------------------------------------------
# The write
# --------------------------------------------------------------------------------------------------------------------

def _natural(name: str, dtype: str, required: bool) -> Dict[str, Any]:
    return {"column": name, "label": name, "type": _field_type_for(dtype) or "text", "required": required, "max_length": MAX_TEXT}


def _fixed_value(var: Any, dtype: str, dash_id: str, wid: str, user: Dict[str, Any], name: str) -> Any:
    if var == "$user":
        return user.get("username") or ""
    if var == "$app":
        return dash_id
    if var == "$form":
        return wid
    if var == "$now":
        now = datetime.datetime.now(datetime.timezone.utc)
        return now.date() if _kind(dtype) == "date" else (now if dtype == "timestamp" else now.replace(tzinfo=None))
    return parse_value(_natural(name, dtype, False), dtype, var)


def _expr(dtype: str, col: str, value: Any):
    import pyarrow as pa
    import pyarrow.dataset as ds
    if value is None:
        return ds.field(col).is_null()
    if _kind(dtype) == "timestamp" and getattr(value, "tzinfo", None) is None and dtype == "timestamp":
        value = value.replace(tzinfo=datetime.timezone.utc)
    return ds.field(col) == pa.scalar(value)


def _count(dt, conditions: List[Tuple[str, str, Any]]) -> int:
    expr = None
    for col, dtype, value in conditions:
        e = _expr(dtype, col, value)
        expr = e if expr is None else (expr & e)
    return dt.to_pyarrow_dataset().count_rows(filter=expr) if expr is not None else dt.to_pyarrow_dataset().count_rows()


def _current_row(dt, conditions: List[Tuple[str, str, Any]]) -> Dict[str, Any]:
    expr = None
    for col, dtype, value in conditions:
        e = _expr(dtype, col, value)
        expr = e if expr is None else (expr & e)
    rows = dt.to_pyarrow_dataset().to_table(filter=expr).to_pylist()
    return rows[0] if rows else {}


def _is_conflict(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "commitfailed" in text or "conflict" in text or "concurrent" in text


def access(user: Dict[str, Any], form: Dict[str, Any], cols) -> Tuple[List[Any], bool]:
    """Raises FormRefused when `user` may not submit this form; else (the row filters applying to the user, subject?).
    Rights = the SQL editor's table rights (READ and WRITE). A masked field / key / own-rows column is never written; a user
    under masks or row filters on the table writes only when the form allows it (`allow_subject_writes`, set by an admin)."""
    from web.governance import policies, row_filters
    from web.table_access import can_access_table
    cat, sch, tbl = parse_ref(form["target"])
    if not (can_access_table(user, cat, sch, tbl, "READ") and can_access_table(user, cat, sch, tbl, "WRITE")):
        raise FormRefused(f"You may not write to {form['target']}.")
    principal = policies.Principal.from_user(user)
    columns = [{"column": n, "type": d or "unknown"} for n, d, _x in cols.values()]
    masked = {m.column.lower() for m in policies.masks_for_table(cat, sch, tbl, columns, principal)}
    written = [f["column"] for f in form["fields"]] + list(form["key"]) + ([form["own_rows_column"]] if form.get("own_rows_column") else [])
    hit = [c for c in written if c.lower() in masked]
    if hit:
        raise FormRefused(f"The column '{hit[0]}' is masked for you, and a masked column cannot be written.")
    filters = row_filters.filters_for_table(cat, sch, tbl, columns, principal)
    subject = bool(masked or filters)
    if subject and not form.get("allow_subject_writes"):
        raise FormRefused("Your access to this table is limited (masked columns or row filters), and this form does not accept "
                          "writes from limited access. An administrator can allow it on the form.")
    return filters, subject


def _visible_count(user: Dict[str, Any], form: Dict[str, Any], by_name, key_vals: Dict[str, Any]) -> int:
    """How many rows with this key `user` SEES (governed read on its own read-only connection)."""
    from fastapi import HTTPException
    from web.governance import gateway
    from web.permissions import enforce_sql_permissions
    from web.quality import _open_connection
    cat, sch, tbl = parse_ref(form["target"])
    where = " AND ".join(f"({ident(k)} = {literal(by_name[k][1], v)})" for k, v in key_vals.items())
    sql = f"SELECT count(*) FROM {ident(cat)}.{ident(sch)}.{ident(tbl)} WHERE {where}"
    duck = _open_connection()
    try:
        cur = duck.con.cursor()
        try:
            enforce_sql_permissions(sql, user, action="READ")
        except HTTPException:
            return 0
        governed = gateway.govern_sql(sql, user, client="app_form", con=cur)
        if governed.blocked:
            return 0
        return int(cur.execute(governed.sql).fetchall()[0][0])
    finally:
        try:
            duck.close()
        except Exception:
            pass


def _inside_filters(filters: List[Any], schema, row: Dict[str, Any]) -> bool:
    """Whether one row passes every row-filter predicate (private in-memory DuckDB over that row only)."""
    import duckdb
    import pyarrow as pa
    con = duckdb.connect()
    try:
        con.register("form_row", pa.Table.from_pylist([row], schema=schema))
        for spec in filters:
            n = con.execute(f"SELECT count(*) FROM form_row WHERE ({spec.predicate})").fetchall()[0][0]
            if n != 1:
                return False
        return True
    except Exception as exc:
        logger.warning("row filter check of a form row failed: %s", type(exc).__name__)
        return False
    finally:
        con.close()


def submit(dashboard: Dict[str, Any], widget: Dict[str, Any], user: Dict[str, Any], body: Any, dry_run: bool = False) -> Dict[str, Any]:
    """One submit of a Form block as `user`: checks, then one Delta commit (or nothing, `dry_run`). FormError on refusal."""
    dash_id, wid = str(dashboard.get("id")), str(widget.get("id"))
    username = user.get("username") or ""
    target = str((widget.get("form") or {}).get("target") or "")
    try:
        if not isinstance(body, dict) or set(body) - {"values", "key", "before", "request_id"}:
            raise FormError("The request is not a form submission.")
        rid = str(body.get("request_id") or "")
        if not _UUID_RE.fullmatch(rid):
            raise FormError("The request needs a request id.")
        if not dry_run:
            stored = _stored_answer(dash_id, wid, username, rid)
            if stored is not None:
                return stored
        with _lock_for(target):
            if not dry_run:
                stored = _stored_answer(dash_id, wid, username, rid)
                if stored is not None:
                    return stored
                earlier = _written_before(target, dash_id, wid, username, rid, str((widget.get("form") or {}).get("mode") or ""))
                if earlier is not None:
                    return earlier
            answer = _submit(dash_id, wid, widget, user, body, rid, dry_run)
            if not dry_run:
                try:
                    _store_answer(dash_id, wid, username, rid, answer)
                except Exception as exc:       # written: say so; a retry finds the commit by its request id
                    logger.warning("app form answer could not be stored: %s", type(exc).__name__)
        _audit(user, "APP_WRITE_DRY_RUN" if dry_run else "APP_WRITE",
               {"app": dash_id, "form": wid, "mode": answer.get("mode"), "table": target, "rows": answer.get("rows"),
                "version": answer.get("version"), "request_id": rid})
        return answer
    except FormError as exc:
        _audit(user, "APP_WRITE_REFUSED", {"app": dash_id, "form": wid, "table": target, "reason": type(exc).__name__,
                                           "status": exc.status})
        raise
    except Exception as exc:          # never the text: an engine error can quote a value
        logger.warning("app form submit failed: %s", type(exc).__name__)
        _audit(user, "APP_WRITE_FAILED", {"app": dash_id, "form": wid, "table": target, "error": type(exc).__name__})
        raise FormFailed("The row could not be written.") from None


def audit_refusal(user: Dict[str, Any], dash_id: str, wid: str, status: int, reason: str, target: str = "") -> None:
    """A refusal the route makes before a submit starts (wrong format, too large, too many)."""
    _audit(user, "APP_WRITE_REFUSED", {"app": dash_id, "form": wid, "table": target, "reason": reason, "status": status})


def _submit(dash_id: str, wid: str, widget: Dict[str, Any], user: Dict[str, Any], body: Dict[str, Any], rid: str,
            dry_run: bool) -> Dict[str, Any]:
    from deltalake import CommitProperties, DeltaTable, write_deltalake
    try:
        form = clean_form(widget, None)          # the table as it is NOW
    except FormError as exc:
        raise FormError(f"The form no longer fits its table: {exc}") from None
    mode, target = form["mode"], form["target"]
    location, opts, cols = table_schema(target)
    by_name = {v[0]: v for v in cols.values()}
    values = body.get("values") or {}
    if not isinstance(values, dict):
        raise FormError("The values must be an object.")
    fixed_cols = {c.lower() for c in form["fixed"]}
    field_by = {f["column"].lower(): f for f in form["fields"]}
    for k in values:
        if str(k).lower() in fixed_cols:
            raise FormError(f"'{str(k)[:64]}' is filled in by the server, not by the form.")
        if str(k).lower() not in field_by:
            raise FormError(f"The form has no field '{str(k)[:64]}'.")
    given = {str(k).lower(): v for k, v in values.items()}
    before = body.get("before")
    if mode in ("update", "delete") and not isinstance(before, dict):
        raise FormError("This form changes an existing row: open it from its table.")
    before_vals: Optional[Dict[str, Any]] = None
    bl: Dict[str, Any] = {}
    if isinstance(before, dict) and mode != "insert":
        bl = {str(k).lower(): v for k, v in before.items()}
        before_vals = {}
        for f in form["fields"]:
            if f["column"].lower() not in bl:
                raise FormError("This form changes an existing row: open it from its table.")
            before_vals[f["column"]] = _row_value(_natural(f["column"], by_name[f["column"]][1], False), by_name[f["column"]][1],
                                                  bl[f["column"].lower()])
    new: Dict[str, Any] = {}
    for f in form["fields"]:
        raw = given.get(f["column"].lower())
        if before_vals is not None and raw is not None and raw == bl.get(f["column"].lower()):
            new[f["column"]] = before_vals[f["column"]]      # unchanged: the row's own value, also what JSON cannot carry
        else:
            new[f["column"]] = parse_value(f, by_name[f["column"]][1], raw)
    for col, var in form["fixed"].items():
        new[col] = _fixed_value(var, by_name[col][1], dash_id, wid, user, col)

    key_vals: Dict[str, Any] = {}
    if mode != "insert":
        raw_key = body.get("key") or {}
        if not isinstance(raw_key, dict) or {str(k).lower() for k in raw_key} != {k.lower() for k in form["key"]}:
            raise FormError("The row's key is missing.")
        rk = {str(k).lower(): v for k, v in raw_key.items()}
        for k in form["key"]:
            key_vals[k] = parse_value(_natural(k, by_name[k][1], True), by_name[k][1], rk[k.lower()])

    filters, _subject = access(user, form, cols)

    dt = DeltaTable(location, storage_options=opts) if opts else DeltaTable(location)
    key_cond = [(k, by_name[k][1], v) for k, v in key_vals.items()]
    existing = 0
    if mode != "insert":
        existing = _count(dt, key_cond)
        if existing > 1:
            raise FormError("The key matches several rows of the table, so the form cannot tell which one to change.")
        if existing == 0 and mode in ("update", "delete"):
            raise FormConflict("The row no longer exists. Reload the table.")
        own = form.get("own_rows_column")
        if own and existing == 1 and _count(dt, key_cond + [(own, by_name[own][1], user.get("username") or "")]) != 1:
            raise FormRefused("You may only change your own rows.")
    if filters:
        schema = dt.to_pyarrow_dataset().schema
        if existing == 1:
            if _visible_count(user, form, by_name, key_vals) != 1:
                raise FormRefused("You cannot see this row, so you cannot change it.")
            current = _current_row(dt, key_cond)
            if mode != "delete":
                changed = dict(current)
                changed.update(new)
                if not _inside_filters(filters, schema, changed):
                    raise FormRefused("This change would move the row outside the rows you may see, so it is refused.")
        else:
            row = {f.name: None for f in schema}
            row.update(key_vals)
            row.update(new)
            if not _inside_filters(filters, schema, row):
                raise FormRefused("This row would be outside the rows you may see, so it is refused.")
    if dry_run:
        n = 1
        verb = {"insert": "add", "update": "change", "delete": "delete", "upsert": "change" if existing else "add"}[mode]
        return {"success": True, "dry_run": True, "mode": mode, "rows": n, "message": f"Checked: this would {verb} 1 row. Nothing was written."}

    cp = CommitProperties(custom_metadata={"dkw.app": dash_id, "dkw.form": wid, "dkw.user": user.get("username") or "",
                                           "dkw.request": rid})
    # every condition in parentheses (delta-rs's parser binds IS ... looser than AND)
    pred = [_same(ident(k), by_name[k][1], v) for k, v in key_vals.items()]
    own = form.get("own_rows_column")
    if own:
        pred.append(f"({ident(own)} = {literal('string', user.get('username') or '')})")
    stale = [_same(ident(c), by_name[c][1], v) for c, v in (before_vals or {}).items()]
    try:
        if mode == "insert":
            import pyarrow as pa
            schema = dt.to_pyarrow_dataset().schema
            row = {f.name: None for f in schema}
            row.update(new)
            write_deltalake(location, pa.Table.from_pylist([row], schema=schema), mode="append",
                            storage_options=opts, commit_properties=cp)
            rows, verb = 1, "added"
        elif mode == "update":
            updates = {c: literal(by_name[c][1], v) for c, v in new.items()}
            m = dt.update(updates=updates, predicate=" AND ".join(pred + stale), commit_properties=cp)
            rows, verb = int(m.get("num_updated_rows") or 0), "changed"
            if rows == 0:
                raise FormConflict("Someone else changed this row meanwhile. Reload the table and try again.")
        elif mode == "delete":
            m = dt.delete(predicate=" AND ".join(pred + stale), commit_properties=cp)
            rows, verb = int(m.get("num_deleted_rows") or 0), "deleted"
            if rows == 0:
                raise FormConflict("Someone else changed this row meanwhile. Reload the table and try again.")
        else:   # upsert: one MERGE on the key
            import pyarrow as pa
            schema = dt.to_pyarrow_dataset().schema
            row = {f.name: None for f in schema}
            row.update(key_vals)
            row.update(new)
            src = pa.Table.from_pylist([row], schema=schema)
            on = " AND ".join(f"(t.{ident(k)} = s.{ident(k)})" for k in key_vals)
            matched_parts = [f"(t.{ident(own)} = {literal('string', user.get('username') or '')})"] if own else []
            matched_parts += [_same("t." + ident(c), by_name[c][1], v) for c, v in (before_vals or {}).items()]
            matched = " AND ".join(matched_parts)
            merger = dt.merge(source=src, predicate=on, source_alias="s", target_alias="t", commit_properties=cp)
            merger = merger.when_matched_update(updates={c: f"s.{ident(c)}" for c in new}, predicate=matched or None)
            m = merger.when_not_matched_insert_all().execute()
            upd, ins = int(m.get("num_target_rows_updated") or 0), int(m.get("num_target_rows_inserted") or 0)
            rows, verb = upd + ins, ("changed" if upd else "added")
            if rows == 0:
                raise FormConflict("Someone else changed this row meanwhile. Reload the table and try again.")
    except FormError:
        raise
    except Exception as exc:
        if _is_conflict(exc):
            raise FormConflict("Someone else changed the table at the same time. Try again.") from None
        logger.warning("app form write failed: %s: %s", type(exc).__name__, str(exc)[:300])
        raise FormError("The row could not be written.") from None
    version = int((DeltaTable(location, storage_options=opts) if opts else DeltaTable(location)).version())
    return {"success": True, "mode": mode, "rows": rows, "version": version,
            "message": f"Saved: 1 row {verb}. The table is now at version {version}."}



# --------------------------------------------------------------------------------------------------------------------
# Rules at save time and the submit rate
# --------------------------------------------------------------------------------------------------------------------

RATE_PER_MINUTE = 30
_RATE: Dict[Tuple[str, str, str], List[float]] = {}
_RATE_GUARD = threading.Lock()


def allow_rate(username: str, dash_id: str, wid: str) -> bool:
    now = time.time()
    key = (username, dash_id, wid)
    with _RATE_GUARD:
        hits = [t for t in _RATE.get(key, []) if now - t < 60]
        if len(hits) >= RATE_PER_MINUTE:
            _RATE[key] = hits
            return False
        hits.append(now)
        _RATE[key] = hits
        return True


def check_forms(before: List[Dict[str, Any]], after: List[Dict[str, Any]], user: Dict[str, Any]) -> None:
    """Every NEW or CHANGED form must point at a table the saving user may write; only an admin switches on writes from limited
    access (a non-admin's save keeps an existing switch, never sets it). FormError / FormRefused."""
    prev = {w.get("id"): w for w in before or []}
    for w in after:
        if w.get("type") != "form":
            continue
        p = prev.get(w.get("id"))
        p_form = (p or {}).get("form") if (p or {}).get("type") == "form" else None
        if p_form != w.get("form"):
            clean_form(w, user)
        same_table = str((p_form or {}).get("target") or "").lower() == str((w.get("form") or {}).get("target") or "").lower()
        if (w.get("form") or {}).get("allow_subject_writes") and user.get("role") != "admin" \
                and not ((p_form or {}).get("allow_subject_writes") and same_table):
            raise FormRefused("Only an administrator can let users with limited access (masked columns, row filters) write through a form.")
