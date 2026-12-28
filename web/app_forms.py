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


class FormError(ValueError):
    """A definition or a submitted value that is not acceptable; the message is safe to show."""
    status = 400


class FormRefused(FormError):
    """The caller may not do this (rights, governance)."""
    status = 403


class FormConflict(FormError):
    """The row or the table changed meanwhile; reload and try again."""
    status = 409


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
        return f"CAST('{decimal.Decimal(value)}' AS DECIMAL({m.group(1)},{m.group(2)}))"
    if kind == "float":
        return repr(float(value))
    if kind == "date":
        return f"CAST('{value.isoformat()}' AS DATE)"
    if kind == "timestamp":
        v = value.astimezone(datetime.timezone.utc).replace(tzinfo=None) if value.tzinfo else value
        return f"CAST('{v.isoformat(sep=' ')}' AS TIMESTAMP)"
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
                             "type": ftype, "required": bool(rf.get("required"))}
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
