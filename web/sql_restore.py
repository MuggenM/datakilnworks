"""
`RESTORE [TABLE] name [TO] VERSION AS OF n | TIMESTAMP AS OF <time>` in SQL: the same rollback as the Restore button in a
table's history (web/time_travel.py `restore_table_to_version`, a new `RESTORE` commit; nothing is deleted), with the same rule
(WRITE on the catalog or MODIFY on the table, not on a read-only catalog: `app._versioned_table`).

No engine parses this statement, so `execute_sql` handles it before governance and dispatch, like SHALLOW CLONE and GRANT.
A time is resolved like in a query (web/time_travel_sql.py): the last version committed at or before it.
"""
import re
from typing import Any, Dict, List, Optional

import sqlglot

_IDENT = r'(?:"(?:[^"]|"")+"|`[^`]+`|[A-Za-z_][A-Za-z0-9_$]*)'
_NAME = rf"{_IDENT}(?:\s*\.\s*{_IDENT}){{0,2}}"
_RESTORE = re.compile(
    rf"^\s*RESTORE\s+(?:TABLE\s+)?(?P<name>{_NAME})\s+(?:TO\s+)?"
    rf"(?:VERSION\s+AS\s+OF\s+(?P<version>\S+)|TIMESTAMP\s+AS\s+OF\s+(?P<ts>.+?))\s*;?\s*$",
    re.IGNORECASE | re.DOTALL)
_STARTS = re.compile(r"^\s*RESTORE\b", re.IGNORECASE)


class RestoreSqlError(ValueError):
    """A RESTORE statement that cannot be carried out; the text is meant for the user."""


def _parts(name: str) -> List[str]:
    out = []
    for part in re.findall(_IDENT, name):
        if part.startswith('"'):
            part = part[1:-1].replace('""', '"')
        elif part.startswith("`"):
            part = part[1:-1]
        out.append(part.lower())
    return out


def parse(sql: str) -> Optional[Dict[str, Any]]:
    """{name: [parts], version: int | None, timestamp_sql: str | None} for a RESTORE statement, None for any other statement.
    Raises RestoreSqlError for a RESTORE that is malformed."""
    if not sql or not _STARTS.match(sql):
        return None
    m = _RESTORE.match(sql)
    if not m:
        raise RestoreSqlError("Write it as RESTORE TABLE catalog.schema.table TO VERSION AS OF n "
                              "(or TO TIMESTAMP AS OF '2026-12-01 10:00:00').")
    version = None
    if m.group("version") is not None:
        text = m.group("version").rstrip(";")
        if not re.fullmatch(r"\d{1,12}", text):
            raise RestoreSqlError("VERSION AS OF needs a version number (0, 1, 2, ...).")
        version = int(text)
    return {"name": _parts(m.group("name")), "version": version,
            "timestamp_sql": m.group("ts").strip().rstrip(";").strip() if m.group("ts") is not None else None}


def version_for_time(path: str, timestamp_sql: str, label: str, catalog: str = "warehouse") -> int:
    """The last version of the table at `path` committed at or before the time `timestamp_sql`. Raises RestoreSqlError. A table in
    an S3 mount (`s3://...`, `catalog` = its mount's catalog): its commit times come from delta-rs with that mount's credentials, which
    reads only the log's own commits (nothing the log names is opened)."""
    from web import time_travel_sql
    try:
        expression = sqlglot.parse_one(timestamp_sql, read="duckdb")
    except Exception:
        raise RestoreSqlError(f"{timestamp_sql} is not a time (use e.g. '2026-12-01 10:30:00').") from None
    try:
        ident = tuple(label.split(".", 2)) if label.count(".") == 2 else ("", "", label)
        history = _bucket_history(path, catalog, label) if path.startswith("s3://") else time_travel_sql._history(path, ident)
        return time_travel_sql._version_at(time_travel_sql._time_ms(expression), history, ident)
    except time_travel_sql.TimeTravelError as exc:
        raise RestoreSqlError(str(exc)) from None


def _bucket_history(path: str, catalog: str, label: str):
    """[{latest}] + [{version, timestamp ms}] of a table in an S3 mount, in the form time_travel_sql._version_at takes."""
    from web.time_travel import get_delta_table
    try:
        dt = get_delta_table(path, catalog=catalog)
        commits = sorted(({"version": int(h["version"]), "timestamp": int(h.get("timestamp") or 0)}
                          for h in dt.history() if h.get("version") is not None), key=lambda h: h["version"])
        return [{"latest": dt.version()}] + commits
    except Exception:
        raise RestoreSqlError(f"The history of '{label}' cannot be read.") from None
