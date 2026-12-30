"""Result cache of the SQL editor (design: docs/superpowers/specs/2026-12-30-sql-result-cache-design.md).

A repeated read-only query is answered from a stored result only while that result is still exactly right. The key is the GOVERNED SQL,
`gateway.fingerprint` (masks and row filters), the editor's catalog and the state of every table the query reads (its Delta log), so two
people share an entry only when governance gave them the same SQL under the same masks and filters, and any write to a table read gives
a new key. Called by `app.run_sql_as` for the SQL editor only, after the permission check and governance. Anything this module cannot
prove is safe to repeat (`key_for` answers None) is never cached. No DuckDB here: sqlglot only, plus a stat of each table's log folder.

Entries: `<WAREHOUSE_DIR>/.metadata/result_cache/<key>.json.gz` (columns, rows, row count, time stored). Limits, read on each call:
RESULT_CACHE (off = never), RESULT_CACHE_HOURS (24), RESULT_CACHE_ENTRY_MAX_MB (50, the result as JSON), RESULT_CACHE_MAX_MB (1024 on disk,
least recently used goes first). A warehouse turns it off with `result_cache: false`."""
import gzip
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.result_cache")

KEY_VERSION = 1
EXECUTED_BY = "Result cache"          # history and the answer: who answered
_LOCK = threading.Lock()
_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_\-]*$")
_COMMIT = re.compile(r"^\d{20}\.json$")
_KEY = re.compile(r"^[0-9a-f]{64}$")
_TABLE_ARGS = {"this", "db", "catalog", "alias"}

# Functions whose answer can change without any table changing, that read outside the tables, or that call a model.
_VOLATILE = {"now", "today", "rand", "random", "uuid", "gen_random_uuid", "uuidv4", "uuidv7", "getenv", "nextval", "currval", "setseed",
             "localtimestamp", "localtime", "transaction_timestamp", "get_current_timestamp", "get_current_time", "glob", "query",
             "query_table", "table_changes", "getvariable", "which_secret", "version", "sql_auto_complete", "predict", "vector_search"}
_VOLATILE_PREFIX = ("current_", "read_", "delta_", "iceberg_", "parquet_", "duckdb_", "pragma_", "sniff_", "ai_", "predict_",
                    "json_execute", "pg_")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def limits() -> Dict[str, float]:
    return {"hours": _env_float("RESULT_CACHE_HOURS", 24), "entry_max_mb": _env_float("RESULT_CACHE_ENTRY_MAX_MB", 50),
            "max_mb": _env_float("RESULT_CACHE_MAX_MB", 1024)}


def globally_on() -> bool:
    return os.getenv("RESULT_CACHE", "on").strip().lower() not in ("off", "false", "0", "no")


def enabled(warehouse: Optional[Dict[str, Any]]) -> bool:
    """On unless RESULT_CACHE=off or the warehouse says `result_cache: false` (absent = on)."""
    return globally_on() and (warehouse or {}).get("result_cache", True) is not False


def _dir() -> str:
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "result_cache")


# ---- which queries may be cached ----------------------------------------------------------------------------------------------------

def _fn_name(node) -> str:
    from sqlglot import exp
    return (node.name if isinstance(node, exp.Anonymous) else node.sql_name() or "").lower()


def _volatile(name: str) -> bool:
    return name in _VOLATILE or name.startswith(_VOLATILE_PREFIX)


def _pin_scan(node) -> bool:
    """Governance's own read of a table it pinned: `delta_scan('<warehouse>/.metadata/scan_pins/...')` with that one argument (masked
    and filtered reads by name become this; web/scan_pins.py). Its folder name changes with the table's files."""
    from sqlglot import exp
    if not (isinstance(node, exp.Anonymous) and node.name.lower() == "delta_scan" and len(node.expressions) == 1):
        return False
    arg = node.expressions[0]
    pins = os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "scan_pins") + os.sep
    return isinstance(arg, exp.Literal) and arg.is_string and arg.this.startswith(pins) and ".." not in arg.this


def _plain_query(sql: str, pins_ok: bool = False):
    """The one parsed plain query of `sql`, or None (several statements, not a query, a volatile or outside function, a sample, a
    table function or a time-travel table, anything sqlglot cannot read). `pins_ok`: the governed SQL may read governance's pins."""
    import sqlglot
    from sqlglot import exp
    try:
        trees = [t for t in sqlglot.parse(sql, read="duckdb") if t is not None]
    except Exception:
        return None
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        return None
    tree = trees[0]
    if any(True for _ in tree.find_all(exp.Into, exp.TableSample, exp.Command, exp.Placeholder, exp.Parameter)):
        return None
    if any(_volatile(_fn_name(f)) and not (pins_ok and _pin_scan(f)) for f in tree.find_all(exp.Func)):
        return None
    for t in tree.find_all(exp.Table):
        plain = isinstance(t.this, exp.Identifier) or (pins_ok and _pin_scan(t.this))
        if not plain or set(k for k, v in t.args.items() if v) - _TABLE_ARGS:
            return None
    return tree


def _table_names(tree) -> Optional[List[Tuple[str, ...]]]:
    """The tables a query reads by name (CTEs left out), each as its written parts; None when one cannot be a plain name."""
    from sqlglot import exp
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out = []
    for t in tree.find_all(exp.Table):
        parts = tuple(p for p in (t.catalog, t.db, t.name) if p)
        if len(parts) == 1 and parts[0].lower() in ctes:
            continue
        if not parts or not all(_NAME.match(p) for p in parts):
            return None
        out.append(parts)
    return out


def _catalog_root(catalog: str) -> Optional[str]:
    """The folder of a LOCAL catalog (the default one, or one in catalogs.json with a local path); None for anything else."""
    wh = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
    if not _NAME.match(catalog or ""):
        return None
    if catalog.lower() == "warehouse":
        return wh
    try:
        from web.warehouses import load_catalogs
        cat = next((c for c in load_catalogs() if str(c.get("id", "")).lower() == catalog.lower()), None)
    except Exception:
        return None
    if not cat or cat.get("is_mounted"):
        return None
    root = cat.get("path") or os.path.join(wh, "catalogs", cat["id"])
    return root if os.path.isabs(root) and "://" not in root else None


def _plain_dir(path: str) -> Optional[os.stat_result]:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISDIR(st.st_mode) else None


def _state(root: str, schema: str, table: str) -> Optional[List[Any]]:
    """A Delta table's state: its log folder (inode, change time) and newest commit (name, size, time); None when the folder is not a
    plain Delta table (missing, a link anywhere on the way, no commits)."""
    if schema.startswith(".") or table.startswith("."):
        return None
    if not _plain_dir(root) or not _plain_dir(os.path.join(root, schema)) or not _plain_dir(os.path.join(root, schema, table)):
        return None
    log = os.path.join(root, schema, table, "_delta_log")
    st = _plain_dir(log)
    if not st:
        return None
    try:
        commits = [n for n in os.listdir(log) if _COMMIT.match(n)]
        if not commits:
            return None
        newest = max(commits)
        cst = os.lstat(os.path.join(log, newest))
    except OSError:
        return None
    if not stat.S_ISREG(cst.st_mode):
        return None
    return [st.st_ino, st.st_ctime_ns, newest, cst.st_size, cst.st_mtime_ns]


def _resolve(parts: Tuple[str, ...], catalog: str) -> Optional[List[Any]]:
    """[catalog, schema, table, state] of a name as the editor reads it: one part = <catalog>.dbo.<t>; two parts = <catalog>.<s>.<t> or
    <s as catalog>.dbo.<t>, only when exactly one of them is a Delta table; three parts as written."""
    if len(parts) == 3:
        cands = [parts]
    elif len(parts) == 2:
        cands = [(catalog, parts[0], parts[1]), (parts[0], "dbo", parts[1])]
    else:
        cands = [(catalog, "dbo", parts[0])]
    found = []
    for c, s, t in cands:
        root = _catalog_root(c)
        st = _state(root, s, t) if root else None
        if st:
            found.append([c.lower(), s, t, st])
    return found[0] if len(found) == 1 else None


def key_for(user_sql: str, governed_sql: str, fingerprint: str, catalog: str) -> Optional[str]:
    """The cache key of a query, or None when it must not be cached. Both the user's text and the governed SQL must be one plain query
    without volatile functions; the tables come from the user's text (the editor's names), and each must be a Delta table in a local
    catalog."""
    try:
        tree = _plain_query(user_sql)
        if tree is None or (governed_sql != user_sql and _plain_query(governed_sql, pins_ok=True) is None):
            return None
        names = _table_names(tree)
        if not names:
            return None
        states = []
        for parts in names:
            r = _resolve(parts, catalog or "warehouse")
            if r is None:
                return None
            states.append(r)
        states.sort(key=lambda x: json.dumps(x[:3]))
        raw = json.dumps([KEY_VERSION, governed_sql, fingerprint or "", (catalog or "warehouse").lower(), states])
        return hashlib.sha256(raw.encode()).hexdigest()
    except Exception as exc:
        logger.warning(f"Result cache: key not computed ({type(exc).__name__})")
        return None


# ---- the store ------------------------------------------------------------------------------------------------------------------------

def _file(key: str) -> str:
    if not _KEY.match(key or ""):
        raise ValueError("bad cache key")
    return os.path.join(_dir(), key + ".json.gz")


def get(key: str) -> Optional[Dict[str, Any]]:
    """The stored answer {columns, rows, row_count, age_s}, or None (missing, too old, unreadable). A hit counts as a use (LRU)."""
    try:
        path = _file(key)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except (OSError, ValueError):
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            entry = json.loads(gzip.decompress(f.read()))
        age = time.time() - float(entry["stored_at"])
        if age < 0 or age > limits()["hours"] * 3600:
            _remove(path)
            return None
        try:
            os.utime(path, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass
        return {"columns": entry["columns"], "rows": entry["rows"], "row_count": entry["row_count"], "age_s": round(age, 1)}
    except Exception as exc:
        logger.warning(f"Result cache: unreadable entry removed ({type(exc).__name__})")
        _remove(path)
        return None


def put(key: str, columns: List[Dict[str, Any]], rows: List[Any]) -> bool:
    """Stores an answer unless it is above RESULT_CACHE_ENTRY_MAX_MB; then trims the cache to RESULT_CACHE_MAX_MB. Never raises."""
    try:
        lim = limits()
        raw = json.dumps({"stored_at": time.time(), "columns": columns, "rows": rows, "row_count": len(rows)}, default=str).encode()
        if len(raw) > lim["entry_max_mb"] * 1024 * 1024:
            return False
        path = _file(key)
        os.makedirs(_dir(), mode=0o700, exist_ok=True)
        tmp = os.path.join(_dir(), f".tmp-{uuid.uuid4().hex}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(gzip.compress(raw, compresslevel=5))
        os.replace(tmp, path)
        _trim(lim["max_mb"] * 1024 * 1024)
        return True
    except Exception as exc:
        logger.warning(f"Result cache: answer not stored ({type(exc).__name__})")
        return False


def _entries() -> List[Tuple[str, int, float]]:
    out = []
    try:
        names = os.listdir(_dir())
    except OSError:
        return out
    for n in names:
        if n.endswith(".json.gz") or n.startswith(".tmp-"):
            try:
                st = os.lstat(os.path.join(_dir(), n))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                out.append((n, st.st_size, st.st_mtime))
    return out


def _remove(path: str):
    try:
        os.unlink(path)
    except OSError:
        pass


def _trim(max_bytes: float):
    """Least recently used first, until the files fit; a temporary file older than an hour is a left-over and goes too."""
    with _LOCK:
        now = time.time()
        entries = []
        for n, size, mtime in _entries():
            if n.startswith(".tmp-"):
                if now - mtime > 3600:
                    _remove(os.path.join(_dir(), n))
                continue
            entries.append((mtime, n, size))
        total = sum(e[2] for e in entries)
        for _, n, size in sorted(entries):
            if total <= max_bytes:
                break
            _remove(os.path.join(_dir(), n))
            total -= size


def status() -> Dict[str, Any]:
    files = [e for e in _entries() if e[0].endswith(".json.gz")]
    lim = limits()
    return {"enabled": globally_on(), "entries": len(files), "size_mb": round(sum(e[1] for e in files) / 1024 / 1024, 3),
            "max_mb": lim["max_mb"], "entry_max_mb": lim["entry_max_mb"], "hours": lim["hours"]}


def clear() -> int:
    n = 0
    with _LOCK:
        for name, _, _ in _entries():
            _remove(os.path.join(_dir(), name))
            n += 1
    return n
