"""Postgres protocol 3.0 messages and value codecs for the gateway (pg_gateway/gateway.py).

Results come from the studio as Arrow; each column gets a Postgres type (`column_type`) and is sent in text or binary format as the client
asks. Parameters arrive from the client in text or binary format with the type the client declared at Parse; they go to the studio as
{t, v} (type name + text), which `web/pg_wire._value` turns into a typed literal. Anything outside the supported types is refused with
the type's name."""
import datetime
import decimal
import json
import math
import re
import struct
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pyarrow as pa

# ------------------------------------------------------------------ messages

def msg(kind: bytes, body: bytes = b"") -> bytes:
    return kind + struct.pack(">i", len(body) + 4) + body


def cstr(s: str) -> bytes:
    return s.replace("\0", "").encode("utf-8") + b"\0"


def error(sqlstate: str, message: str, fatal: bool = False) -> bytes:
    sev = "FATAL" if fatal else "ERROR"
    return msg(b"E", b"S" + cstr(sev) + b"V" + cstr(sev) + b"C" + cstr(sqlstate[:5]) + b"M" + cstr(message[:4000]) + b"\0")


def parameter_status(name: str, value: str) -> bytes:
    return msg(b"S", cstr(name) + cstr(value))


def ready(status: str) -> bytes:
    return msg(b"Z", status.encode()[:1] or b"I")


def command_complete(tag: str) -> bytes:
    return msg(b"C", cstr(tag))


class Reader:
    """Reads the fields of one message body."""

    def __init__(self, body: bytes):
        self.b, self.i = body, 0

    def int16(self) -> int:
        v = struct.unpack_from(">h", self.b, self.i)[0]
        self.i += 2
        return v

    def int32(self) -> int:
        v = struct.unpack_from(">i", self.b, self.i)[0]
        self.i += 4
        return v

    def byte(self) -> bytes:
        v = self.b[self.i:self.i + 1]
        if not v:
            raise ValueError("message too short")
        self.i += 1
        return v

    def cstr(self) -> str:
        end = self.b.index(b"\0", self.i)
        v = self.b[self.i:end].decode("utf-8")
        self.i = end + 1
        return v

    def bytes(self, n: int) -> bytes:
        if n < 0 or self.i + n > len(self.b):
            raise ValueError("message too short")
        v = self.b[self.i:self.i + n]
        self.i += n
        return v


# ------------------------------------------------------------------ types

OID = {"bool": 16, "bytea": 17, "int8": 20, "int2": 21, "int4": 23, "text": 25, "oid": 26, "json": 114, "float4": 700, "float8": 701,
       "varchar": 1043, "date": 1082, "time": 1083, "timestamp": 1114, "timestamptz": 1184, "interval": 1186, "numeric": 1700,
       "uuid": 2950, "name": 19, "char": 18, "bpchar": 1042, "unknown": 705, "jsonb": 3802}
_ARRAY_OID = {"bool": 1000, "bytea": 1001, "int2": 1005, "int4": 1007, "text": 1009, "int8": 1016, "float4": 1021, "float8": 1022,
              "date": 1182, "time": 1183, "timestamp": 1115, "timestamptz": 1185, "interval": 1187, "numeric": 1231, "uuid": 2951,
              "json": 199}
_LEN = {"bool": 1, "int2": 2, "int4": 4, "int8": 8, "float4": 4, "float8": 8, "date": 4, "time": 8, "timestamp": 8, "timestamptz": 8,
        "uuid": 16, "interval": 16}
_NAMES = {v: k for k, v in OID.items()}
_NAMES.update({v: f"{k}[]" for k, v in _ARRAY_OID.items()})
_EPOCH_DATE = datetime.date(2000, 1, 1)
_EPOCH = datetime.datetime(2000, 1, 1)
_EPOCH_TZ = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)


class Column:
    """How one result column goes to the client: its Postgres type and its encoders."""

    def __init__(self, name: str, kind: str, element: Optional[str] = None, typmod: int = -1):
        self.name, self.kind, self.element, self.typmod = name, kind, element, typmod
        self.oid = _ARRAY_OID[element] if kind == "array" else OID[kind]
        self.typlen = _LEN.get(kind, -1)

    def text(self, v: Any) -> bytes:
        if self.kind == "array":
            return _array_text(self.element, v).encode("utf-8")
        return _TEXT[self.kind](v).encode("utf-8")

    def binary(self, v: Any) -> bytes:
        if self.kind == "array":
            return _array_binary(self.element, v)
        return _BINARY[self.kind](v)


def _scalar_kind(t: pa.DataType) -> Tuple[Optional[str], int]:
    if pa.types.is_dictionary(t):
        return _scalar_kind(t.value_type)
    if pa.types.is_boolean(t):
        return "bool", -1
    if pa.types.is_int8(t) or pa.types.is_int16(t) or pa.types.is_uint8(t):
        return "int2", -1
    if pa.types.is_int32(t) or pa.types.is_uint16(t):
        return "int4", -1
    if pa.types.is_int64(t) or pa.types.is_uint32(t):
        return "int8", -1
    if pa.types.is_uint64(t):
        return "numeric", -1
    if pa.types.is_float16(t) or pa.types.is_float32(t):
        return "float4", -1
    if pa.types.is_float64(t):
        return "float8", -1
    if pa.types.is_decimal(t):
        return "numeric", ((t.precision << 16) | t.scale) + 4
    if pa.types.is_string(t) or pa.types.is_large_string(t) or getattr(pa.types, "is_string_view", lambda _: False)(t) or pa.types.is_null(t):
        return "text", -1
    if isinstance(t, pa.ExtensionType) and getattr(t, "extension_name", "") == "arrow.uuid":
        return "uuid", -1
    if pa.types.is_binary(t) or pa.types.is_large_binary(t) or pa.types.is_fixed_size_binary(t):
        return "bytea", -1
    if pa.types.is_date(t):
        return "date", -1
    if pa.types.is_timestamp(t):
        return ("timestamptz" if t.tz else "timestamp"), -1
    if pa.types.is_time(t):
        return "time", -1
    if pa.types.is_duration(t) or t == pa.month_day_nano_interval():
        return "interval", -1
    return None, -1


def column_type(field: pa.Field) -> Column:
    t = field.type
    kind, typmod = _scalar_kind(t)
    if kind:
        return Column(field.name, kind, typmod=typmod)
    if pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t):
        inner, _ = _scalar_kind(t.value_type)
        if inner:
            return Column(field.name, "array", element=inner)
    return Column(field.name, "json")              # structs, maps, nested lists, anything else: JSON text


# ------------------------------------------------------------------ text format

def _float_text(v: float, single: bool) -> str:
    if math.isnan(v):
        return "NaN"
    if math.isinf(v):
        return "Infinity" if v > 0 else "-Infinity"
    return str(np.float32(v)) if single else repr(float(v))


def _numeric_text(v: Any) -> str:
    if isinstance(v, decimal.Decimal):
        if v.is_nan():
            return "NaN"
        return format(v, "f")
    return str(v)


def _date_text(v: datetime.date) -> str:
    return f"{v.year:04d}-{v.month:02d}-{v.day:02d}"


def _time_text(v: datetime.time) -> str:
    out = f"{v.hour:02d}:{v.minute:02d}:{v.second:02d}"
    return out + (f".{v.microsecond:06d}" if v.microsecond else "")


def _ts_text(v: datetime.datetime) -> str:
    return f"{_date_text(v)} {_time_text(v.time())}"


def _tstz_text(v: datetime.datetime) -> str:
    if v.tzinfo is not None:
        v = v.astimezone(datetime.timezone.utc)
    return _ts_text(v) + "+00"


def _interval_parts(v: Any) -> Tuple[int, int, int]:
    """(months, days, microseconds)"""
    if isinstance(v, datetime.timedelta):
        return 0, v.days, v.seconds * 1_000_000 + v.microseconds
    months, days, nanos = v                         # pyarrow MonthDayNano
    return int(months), int(days), int(nanos) // 1000


def _interval_text(v: Any) -> str:
    months, days, micros = _interval_parts(v)
    parts = []
    years, mons = int(months / 12), months - int(months / 12) * 12
    if years:
        parts.append(f"{years} year{'s' if abs(years) != 1 else ''}")
    if mons:
        parts.append(f"{mons} mon{'s' if abs(mons) != 1 else ''}")
    if days:
        parts.append(f"{days} day{'s' if abs(days) != 1 else ''}")
    if micros or not parts:
        sign = "-" if micros < 0 else ""
        micros = abs(micros)
        secs, us = divmod(micros, 1_000_000)
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        parts.append(f"{sign}{h:02d}:{m:02d}:{s:02d}" + (f".{us:06d}" if us else ""))
    return " ".join(parts)


def _json_default(v: Any) -> Any:
    if isinstance(v, (datetime.date, datetime.time, datetime.datetime)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, bytes):
        return "\\x" + v.hex()
    if isinstance(v, datetime.timedelta):
        return _interval_text(v)
    return str(v)


def _json_text(v: Any) -> str:
    if isinstance(v, list) and v and all(isinstance(x, tuple) and len(x) == 2 for x in v):
        v = {str(k): val for k, val in v}            # an Arrow map arrives as a list of (key, value) pairs
    return json.dumps(v, default=_json_default, ensure_ascii=False)


def _uuid_text(v: Any) -> str:
    return str(uuid.UUID(bytes=v)) if isinstance(v, (bytes, bytearray)) else str(v)


_TEXT: Dict[str, Callable[[Any], str]] = {
    "bool": lambda v: "t" if v else "f", "int2": str, "int4": str, "int8": str,
    "float4": lambda v: _float_text(v, True), "float8": lambda v: _float_text(v, False), "numeric": _numeric_text,
    "text": lambda v: v if isinstance(v, str) else str(v), "json": _json_text, "bytea": lambda v: "\\x" + bytes(v).hex(),
    "date": _date_text, "time": _time_text, "timestamp": _ts_text, "timestamptz": _tstz_text, "interval": _interval_text,
    "uuid": _uuid_text,
}


def _array_elem(element: str, v: Any) -> str:
    if v is None:
        return "NULL"
    s = _TEXT[element](v)
    if s == "" or s.upper() == "NULL" or any(c in s for c in '{},"\\ \t\n\r'):
        s = '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _array_text(element: str, v: List[Any]) -> str:
    return "{" + ",".join(_array_elem(element, x) for x in v) + "}"


# ------------------------------------------------------------------ binary format

def numeric_binary(v: Any) -> bytes:
    d = v if isinstance(v, decimal.Decimal) else decimal.Decimal(v)
    if d.is_nan():
        return struct.pack(">hhHH", 0, 0, 0xC000, 0)
    sign = 0x4000 if d.is_signed() and d != 0 else 0
    exp = d.as_tuple().exponent
    dscale = max(0, -exp) if isinstance(exp, int) else 0
    text = format(abs(d), "f")
    ip, _, fp = text.partition(".")
    ip = ip.lstrip("0")
    ip = "0" * ((-len(ip)) % 4) + ip
    fp = fp + "0" * ((-len(fp)) % 4)
    groups = [int(ip[i:i + 4]) for i in range(0, len(ip), 4)] + [int(fp[i:i + 4]) for i in range(0, len(fp), 4)]
    weight = len(ip) // 4 - 1
    while groups and groups[0] == 0:
        groups.pop(0)
        weight -= 1
    while groups and groups[-1] == 0:
        groups.pop()
    if not groups:
        weight = 0
    return struct.pack(">hhHH", len(groups), weight, sign, dscale) + b"".join(struct.pack(">H", g) for g in groups)


def numeric_from_binary(b: bytes) -> decimal.Decimal:
    ndigits, weight, sign, dscale = struct.unpack_from(">hhHH", b)
    if sign == 0xC000:
        raise ValueError("NaN")
    if len(b) != 8 + 2 * ndigits:
        raise ValueError("bad numeric")
    value = decimal.Decimal(0)
    for i in range(ndigits):
        digit = struct.unpack_from(">H", b, 8 + 2 * i)[0]
        if digit > 9999:
            raise ValueError("bad numeric")
        value += decimal.Decimal(digit).scaleb(4 * (weight - i))
    if sign == 0x4000:
        value = -value
    return value.quantize(decimal.Decimal(1).scaleb(-dscale)) if dscale <= 1000 else value


def _ts_micros(v: datetime.datetime, tz: bool) -> int:
    if tz:
        if v.tzinfo is None:
            v = v.replace(tzinfo=datetime.timezone.utc)
        delta = v - _EPOCH_TZ
    else:
        delta = v.replace(tzinfo=None) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _interval_binary(v: Any) -> bytes:
    months, days, micros = _interval_parts(v)
    return struct.pack(">qii", micros, days, months)


_BINARY: Dict[str, Callable[[Any], bytes]] = {
    "bool": lambda v: b"\x01" if v else b"\x00", "int2": lambda v: struct.pack(">h", v), "int4": lambda v: struct.pack(">i", v),
    "int8": lambda v: struct.pack(">q", v), "float4": lambda v: struct.pack(">f", v), "float8": lambda v: struct.pack(">d", v),
    "numeric": numeric_binary, "text": lambda v: _TEXT["text"](v).encode("utf-8"), "json": lambda v: _json_text(v).encode("utf-8"),
    "bytea": lambda v: bytes(v), "date": lambda v: struct.pack(">i", (v - _EPOCH_DATE).days),
    "time": lambda v: struct.pack(">q", ((v.hour * 60 + v.minute) * 60 + v.second) * 1_000_000 + v.microsecond),
    "timestamp": lambda v: struct.pack(">q", _ts_micros(v, False)), "timestamptz": lambda v: struct.pack(">q", _ts_micros(v, True)),
    "interval": _interval_binary,
    "uuid": lambda v: bytes(v) if isinstance(v, (bytes, bytearray)) else uuid.UUID(str(v)).bytes,
}


def _array_binary(element: str, v: List[Any]) -> bytes:
    oid = OID[element]
    if not v:
        return struct.pack(">iii", 0, 0, oid)
    has_null = 1 if any(x is None for x in v) else 0
    out = [struct.pack(">iiiii", 1, has_null, oid, len(v), 1)]
    for x in v:
        if x is None:
            out.append(struct.pack(">i", -1))
        else:
            b = _BINARY[element](x)
            out.append(struct.pack(">i", len(b)) + b)
    return b"".join(out)


def row_description(cols: List[Column], formats: List[int]) -> bytes:
    body = [struct.pack(">h", len(cols))]
    for c, f in zip(cols, formats):
        body.append(cstr(c.name) + struct.pack(">ihihih", 0, 0, c.oid, c.typlen, c.typmod, f))
    return msg(b"T", b"".join(body))


def result_formats(codes: List[int], n: int) -> List[int]:
    if not codes:
        return [0] * n
    if len(codes) == 1:
        return [codes[0]] * n
    if len(codes) != n:
        raise ProtocolError("08P01", f"the Bind message names {len(codes)} result formats for {n} columns")
    return list(codes)


def data_rows(cols: List[Column], formats: List[int], batch: pa.RecordBatch, start: int = 0, stop: Optional[int] = None) -> List[bytes]:
    stop = batch.num_rows if stop is None else stop
    columns = [batch.column(i).slice(start, stop - start).to_pylist() for i in range(batch.num_columns)]
    enc = [c.binary if f == 1 else c.text for c, f in zip(cols, formats)]
    head = struct.pack(">h", len(cols))
    out = []
    for values in zip(*columns) if columns else [() for _ in range(stop - start)]:
        parts = [head]
        for e, v in zip(enc, values):
            if v is None:
                parts.append(b"\xff\xff\xff\xff")
            else:
                b = e(v)
                parts.append(struct.pack(">i", len(b)) + b)
        out.append(msg(b"D", b"".join(parts)))
    return out


# ------------------------------------------------------------------ parameters

class ProtocolError(Exception):
    def __init__(self, sqlstate: str, message: str):
        super().__init__(message)
        self.sqlstate = sqlstate


_TEXT_PARAM = {16: "bool", 20: "int", 21: "int", 23: "int", 26: "int", 700: "float", 701: "float", 1700: "numeric", 1082: "date",
               1083: "time", 1114: "timestamp", 1184: "timestamptz", 2950: "uuid", 17: "bytea",
               25: "text", 1043: "text", 19: "text", 18: "text", 1042: "text", 0: "text", 705: "text", 114: "text", 3802: "text"}


def type_name(oid: int) -> str:
    return _NAMES.get(oid, f"oid {oid}")


_JDBC_DATE = re.compile(r"\d{4}-\d{2}-\d{2} [+-]\d{2}(:\d{2}){0,2}")


def param(oid: int, fmt: int, raw: Optional[bytes]) -> Dict[str, Any]:
    """One Bind value -> the studio's {t, v}."""
    if raw is None:
        return {"t": "null", "v": None}
    t = _TEXT_PARAM.get(oid)
    if t is None:
        raise ProtocolError("0A000", f"parameters of type {type_name(oid)} are not supported")
    try:
        if fmt == 0:
            v = raw.decode("utf-8")
            if oid == 0 and _JDBC_DATE.fullmatch(v):
                # pgjdbc's setDate sends an untyped "2024-02-29 +01"; Postgres reads it as a date and ignores the zone, DuckDB
                # cannot cast it. Only this exact form: other untyped text stays text.
                return {"t": "date", "v": v.split(" ", 1)[0]}
            if t == "bytea":
                if not v.startswith("\\x"):
                    raise ValueError
                v = v[2:]
            return {"t": t, "v": v}
        if fmt != 1:
            raise ProtocolError("08P01", "unknown parameter format")
        if oid in (0, 705):
            raise ProtocolError("08P01", "a binary parameter needs its type at Parse")
        if t == "bool":
            return {"t": t, "v": "true" if raw == b"\x01" else "false" if raw == b"\x00" else _bad()}
        if oid == 21:
            return {"t": t, "v": str(struct.unpack(">h", raw)[0])}
        if oid == 23:
            return {"t": t, "v": str(struct.unpack(">i", raw)[0])}
        if oid == 26:
            return {"t": t, "v": str(struct.unpack(">I", raw)[0])}
        if oid == 20:
            return {"t": t, "v": str(struct.unpack(">q", raw)[0])}
        if oid == 700:
            return {"t": t, "v": str(np.float32(struct.unpack(">f", raw)[0]))}
        if oid == 701:
            return {"t": t, "v": repr(struct.unpack(">d", raw)[0])}
        if t == "numeric":
            return {"t": t, "v": format(numeric_from_binary(raw), "f")}
        if t == "text":
            return {"t": t, "v": raw.decode("utf-8")}
        if t == "bytea":
            return {"t": t, "v": raw.hex()}
        if t == "date":
            return {"t": t, "v": (_EPOCH_DATE + datetime.timedelta(days=struct.unpack(">i", raw)[0])).isoformat()}
        if t == "time":
            us = struct.unpack(">q", raw)[0]
            return {"t": t, "v": (datetime.datetime.min + datetime.timedelta(microseconds=us)).time().isoformat()}
        if t in ("timestamp", "timestamptz"):
            d = _EPOCH + datetime.timedelta(microseconds=struct.unpack(">q", raw)[0])
            return {"t": t, "v": d.isoformat(sep=" ") + ("+00:00" if t == "timestamptz" else "")}
        if t == "uuid":
            return {"t": t, "v": str(uuid.UUID(bytes=raw))}
    except ProtocolError:
        raise
    except (ValueError, struct.error, OverflowError, UnicodeDecodeError, decimal.InvalidOperation):
        raise ProtocolError("22P02", f"invalid binary value for a parameter of type {type_name(oid)}")
    raise ProtocolError("0A000", f"parameters of type {type_name(oid)} are not supported")


def _bad():
    raise ValueError
