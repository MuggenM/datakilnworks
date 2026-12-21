"""
IPython startup for sandboxed kernels (the counterpart of config/00_dkw_shim.py).

The kernel has no warehouse. `spark`, `conn` and `%sql` work on a private in-memory DuckDB, and data arrives from the studio's
governed endpoint /api/sandbox/sql, already masked for the user this kernel belongs to:

  * a query that only reads warehouse tables is sent to the studio as one statement (filters, joins and aggregates run there
    and only the result comes back);
  * a query that also touches local objects (DataFrames, temp views) pulls each warehouse table it names into local memory
    (masked, capped at DKW_MAX_ROWS rows) and runs here.

Nothing local can undo a mask, because the values that reach the kernel are already masked.
"""

import itertools
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import duckdb
import pyarrow as pa
import sqlglot
from IPython import get_ipython
from IPython.core.magic import register_line_cell_magic
from IPython.display import display as ipy_display
from sqlglot import exp
from sqlframe.duckdb import DuckDBSession
from sqlframe.duckdb.dataframe import DuckDBDataFrame
from sqlframe.duckdb.readwriter import DuckDBDataFrameReader, DuckDBDataFrameWriter

# SQLFrame's toPandas() hands pandas the DuckDB connection; pandas then warns on every display() that it only supports
# SQLAlchemy / sqlite3 connections. Harmless here, so only that one message is silenced; every other warning still shows.
import warnings as _warnings
_warnings.filterwarnings("ignore", message=r"pandas only supports SQLAlchemy connectable", category=UserWarning)

GATEWAY = os.environ["DKW_GATEWAY_URL"].rstrip("/")
TOKEN_FILE = os.environ["DKW_TOKEN_FILE"]
MAX_ROWS = int(os.environ.get("DKW_MAX_ROWS", "1000000"))
TABLE_TTL = 30.0                       # seconds a pulled table is reused before it is fetched (and re-masked) again

_local = duckdb.connect(":memory:")
_loaded = {}                           # local table key -> time it was pulled
_result_ids = itertools.count(1)
_notified = set()


_SYSTEM_SCHEMAS = {"information_schema", "pg_catalog"}


def _run_local(sql):
    """Runs one of the shim's own statements and reads its whole result: under DuckDB 2.0 an unread execute() result makes
    the next .sql() on the connection fail ("connection has an unfinished result"), e.g. a join after a table pull."""
    return _local.execute(sql).fetchall()


def _quote(part):
    return '"' + part.replace('"', '""') + '"'


def _token():
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        raise RuntimeError("No sandbox token: run the cell again from the Studio.")


def _call(method, path, data=None, content_type="application/json", timeout=600):
    """One request to the studio's sandbox routes as this kernel's user: (body bytes, response headers). A refusal raises
    PermissionError (401/403) or RuntimeError with the studio's own message, never an empty answer."""
    request = urllib.request.Request(GATEWAY + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + _token(), "Content-Type": content_type})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(), response.headers
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read()).get("detail", "")
        except Exception:
            detail = ""
        detail = detail if isinstance(detail, str) and detail else f"HTTP {exc.code}"
        raise (PermissionError if exc.code in (401, 403) else RuntimeError)(f"{detail} (HTTP {exc.code})") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Cannot reach the Studio: {exc.reason}") from None


def _remote(sql):
    """Runs `sql` in the studio as this kernel's user; returns an Arrow table (masked)."""
    body, headers = _call("POST", "/api/sandbox/sql", json.dumps({"sql": sql, "max_rows": MAX_ROWS}).encode())
    masked = headers.get("X-Masked-Columns")
    if masked and masked not in _notified:
        _notified.add(masked)
        try:
            columns = json.loads(masked)
            if columns:
                print("🔒 Masking policies apply to: " + ", ".join(columns))
        except Exception:
            pass
    return pa.ipc.open_stream(body).read_all()


def _refs(sql):
    """(catalog, schema, table) of every base table a statement reads (CTE names and table functions excluded)."""
    found = []
    try:
        trees = sqlglot.parse(sql, dialect="duckdb")
    except Exception:
        return found
    for tree in trees:
        if tree is None:
            continue
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier) or (not table.db and table.name.lower() in ctes):
                continue
            ref = (table.catalog, table.db, table.name)
            if table.db.lower() in _SYSTEM_SCHEMAS or table.catalog.lower() in ("system", "temp") or table.name.lower().startswith("duckdb_"):
                continue                # DuckDB's own catalog views (SQLFrame reads them for column lookups)
            if ref not in found:
                found.append(ref)
    return found


def _key(ref):
    return ".".join(p.lower() for p in ref if p)


def _exists_locally(ref):
    cat, db, name = ref
    row = _local.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = ? AND (? = '' OR lower(table_schema) = ?) "
        "AND (? = '' OR lower(table_catalog) = ?) LIMIT 1", [name.lower(), db.lower(), db.lower(), cat.lower(), cat.lower()]).fetchall()     # fetchall: fetchone would leave the result unfinished
    return bool(row)


def _is_remote(ref):
    return _key(ref) in _loaded or not _exists_locally(ref)


def _pull(ref):
    """Copies one warehouse table (as masked for this user) into local memory under the same qualified name."""
    cat, db, name = ref
    table = _remote("SELECT * FROM " + ".".join(_quote(p) for p in ref if p))
    if cat:
        _run_local(f"ATTACH IF NOT EXISTS ':memory:' AS {_quote(cat)}")
    if db:
        _run_local(f"CREATE SCHEMA IF NOT EXISTS {(_quote(cat) + '.') if cat else ''}{_quote(db)}")
    _local.register("__dkw_pull", table)
    try:
        _run_local("CREATE OR REPLACE TABLE " + ".".join(_quote(p) for p in ref if p) + " AS SELECT * FROM __dkw_pull")
    finally:
        _local.unregister("__dkw_pull")
    _loaded[_key(ref)] = time.time()


def _created(sql):
    """Keys of the objects CREATE statements in `sql` make (a reader's temp view, a local table): never fetched from the studio."""
    out = set()
    try:
        for tree in sqlglot.parse(sql, dialect="duckdb"):
            if isinstance(tree, exp.Create):
                target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
                if isinstance(target, exp.Table):
                    out.add(_key((target.catalog, target.db, target.name)))
    except Exception:
        pass
    return out


def _time_travel(sql):
    """True when `sql` reads an old version (`t VERSION AS OF n`, `t AT (...)`) or the change feed (`table_changes(...)`): only
    the studio can answer that (web/time_travel_sql.py), so such a query goes there whole."""
    try:
        trees = [t for t in sqlglot.parse(sql, dialect="duckdb") if t is not None]
    except Exception:
        return False
    for tree in trees:
        for table in tree.find_all(exp.Table):
            if table.args.get("version") or table.args.get("when"):
                return True
            if isinstance(table.this, exp.Anonymous) and table.this.name.lower() == "table_changes":
                return True
    return False


def _ensure_tables(sql):
    if _time_travel(sql):
        raise RuntimeError("An old version (VERSION AS OF, TIMESTAMP AS OF) or table_changes() cannot be combined with local "
                           "DataFrames in one query: read it first, e.g. df = spark.read.option('versionAsOf', 3).table("
                           "'warehouse.dbo.orders'), or spark.sql(\"SELECT * FROM table_changes('warehouse.dbo.orders', 3)\").")
    created = _created(sql)
    for ref in _refs(sql):
        if _key(ref) in created:
            continue
        stamp = _loaded.get(_key(ref))
        if stamp is not None and time.time() - stamp < TABLE_TTL:
            continue
        if stamp is not None or not _exists_locally(ref):
            _pull(ref)


def _pushable(sql):
    """A plain read whose tables are all warehouse tables: the studio can answer it in one round trip."""
    try:
        trees = [t for t in sqlglot.parse(sql, dialect="duckdb") if t is not None]
    except Exception:
        return False
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        return False
    refs = _refs(sql)
    return (bool(refs) or _time_travel(sql)) and all(_is_remote(r) for r in refs)


_WRITE_KINDS = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Drop, exp.Create, exp.Alter, exp.Copy, exp.TruncateTable)


def _is_local_create(tree):
    """CREATE TEMP ... and CREATE VIEW stay in the kernel (they were never warehouse objects)."""
    if not isinstance(tree, (exp.Create, exp.Drop)):
        return False
    if str(tree.args.get("kind") or "").upper() == "VIEW":
        return True
    props = tree.args.get("properties")
    return bool(tree.args.get("temporary")) or bool(props and any(isinstance(p, exp.TemporaryProperty) for p in props.expressions))


def _warehouse_write(sql):
    """True when `sql` is ONE statement that changes a warehouse table: it is sent to the studio (/api/sandbox/sql), which runs it
    through the SQL editor's checks as this kernel's user. A write that also names a local DataFrame / temp table is refused:
    such data goes with df.write.saveAsTable(...)."""
    try:
        trees = [t for t in sqlglot.parse(sql, dialect="duckdb") if t is not None]
    except Exception:
        return False
    if len(trees) != 1 or not isinstance(trees[0], _WRITE_KINDS) or _is_local_create(trees[0]):
        return False
    local = [".".join(p for p in ref if p) for ref in _refs(sql) if not _is_remote(ref)]
    if local:
        raise RuntimeError("This statement writes a warehouse table from local data (" + ", ".join(local) + "): "
                           "write a DataFrame with df.write.saveAsTable('schema.table') instead.")
    return True


def _remote_write(sql):
    result = _remote(sql)
    for ref in _refs(sql):                   # a pulled copy of a changed table is stale now: pull it again on next use
        if _key(ref) in _loaded:
            _loaded[_key(ref)] = 0.0
    return result


def _to_local(table):
    name = f"__dkw_result_{next(_result_ids)}"
    _local.register("__dkw_res_in", table)
    try:
        _run_local(f'CREATE TABLE "{name}" AS SELECT * FROM __dkw_res_in')
    finally:
        _local.unregister("__dkw_res_in")
    return name


class SandboxConnection:
    """The `conn` / `duckrun_conn` of a sandboxed kernel: DuckDB-style .sql() over governed data."""

    def sql(self, query, *args, **kwargs):
        query = query.strip().rstrip(";")
        if not args and not kwargs and _warehouse_write(query):
            return _local.sql(f'SELECT * FROM "{_to_local(_remote_write(query))}"')
        if _pushable(query):
            return _local.sql(f'SELECT * FROM "{_to_local(_remote(query))}"')
        _ensure_tables(query)
        return _local.sql(query, *args, **kwargs)

    query = sql

    def execute(self, query, *args, **kwargs):
        if not args and not kwargs and _warehouse_write(query.strip().rstrip(";")):
            return _local.execute(f'SELECT * FROM "{_to_local(_remote_write(query.strip().rstrip(";")))}"')
        _ensure_tables(query)
        return _local.execute(query, *args, **kwargs)

    def register(self, name, obj):
        return _local.register(name, obj)

    def __getattr__(self, name):
        return getattr(_local, name)


def _localize(path):
    """A /Volumes (or dbfs:/Volumes) path is downloaded first; other paths are this kernel's own files."""
    if isinstance(path, (list, tuple)):
        return [_localize(p) for p in path]
    p = str(path)
    if p.startswith(_VOLUMES) or p.startswith("dbfs:"):
        return _download(p)
    return _local_path(p) or p


class _GovernedReader(DuckDBDataFrameReader):
    def table(self, tableName):
        options = {str(k).lower(): v for k, v in (self.state_options or {}).items()}
        version, timestamp = options.get("versionasof"), options.get("timestampasof")
        if version is not None or timestamp is not None:
            # an old version: the studio reads it (governed, web/time_travel_sql.py); the masked rows become a local table
            name = exp.to_table(tableName, dialect="duckdb").sql(dialect="duckdb")
            if version is not None and not str(version).strip().isdigit():
                raise ValueError("versionAsOf needs a version number (0, 1, 2, ...).")
            clause = (f"VERSION AS OF {int(version)}" if version is not None
                      else "TIMESTAMP AS OF " + exp.Literal.string(str(timestamp)).sql(dialect="duckdb"))
            return _spark_sql(f'SELECT * FROM "{_to_local(_remote(f"SELECT * FROM {name} {clause}"))}"')
        _ensure_tables(f"SELECT * FROM {tableName}")
        return super().table(tableName)

    def load(self, path=None, format=None, schema=None, **options):
        return super().load(_localize(path) if path is not None else None, format=format, schema=schema, **options)

    def csv(self, path, *args, **kwargs):
        return super().csv(_localize(path), *args, **kwargs)

    def json(self, path, *args, **kwargs):
        return super().json(_localize(path), *args, **kwargs)

    def parquet(self, *paths, **options):
        return super().parquet(*[_localize(p) for p in paths], **options)


class _GovernedSession(DuckDBSession):
    _reader = _GovernedReader

    def _execute(self, sql):
        _ensure_tables(sql)
        super()._execute(sql)

    def table(self, tableName):
        _ensure_tables(f"SELECT * FROM {tableName}")
        return super().table(tableName)


conn = SandboxConnection()
spark = _GovernedSession(conn=_local)
_spark_sql = spark.sql


def _governed_spark_sql(query, *args, **kwargs):
    if not args and not kwargs and _warehouse_write(query.strip().rstrip(";")):
        return _spark_sql(f'SELECT * FROM "{_to_local(_remote_write(query.strip().rstrip(";")))}"')
    if not args and not kwargs and _pushable(query.strip().rstrip(";")):
        return _spark_sql(f'SELECT * FROM "{_to_local(_remote(query.strip().rstrip(";")))}"')
    return _spark_sql(query, *args, **kwargs)


spark.sql = _governed_spark_sql


def _register_dataframes(query):
    ipy = get_ipython()
    import re
    for name, value in (ipy.user_ns.items() if ipy else []):
        if isinstance(value, DuckDBDataFrame) and re.search(r"\b" + re.escape(name) + r"\b", query):
            _local.register(name, value.toArrow())


_WRITE_MODES = {None: "error_if_exists", "error": "error_if_exists", "errorifexists": "error_if_exists",
                "error_if_exists": "error_if_exists", "default": "error_if_exists", "append": "append", "overwrite": "overwrite",
                "ignore": "ignore"}


def _table_parts(name):
    """(catalog, schema, table) as written; the studio validates the names. A table without a schema is refused here."""
    try:
        tbl = sqlglot.parse_one(f"SELECT * FROM {name}", dialect="duckdb").find(exp.Table)
        parts = (tbl.catalog, tbl.db, tbl.name) if tbl is not None else None
    except Exception:
        parts = None
    if parts is None:
        bits = [b.strip('`"') for b in str(name).split(".")]
        parts = tuple([""] * (3 - len(bits)) + bits) if len(bits) <= 3 else ("", "", str(name))
    if not parts[1]:
        raise ValueError(f"Name the schema: saveAsTable('schema.table') or 'catalog.schema.table' (got {name!r}).")
    return parts


def _save_as_table(df, name, mode):
    """Sends the DataFrame's rows to the studio, which writes catalog.schema.table as this kernel's user
    (web/sandbox_writes.py: the SQL editor's permission rule, tags of the tables this user read copied, a history row)."""
    key = str(mode).lower() if mode is not None else None
    if key not in _WRITE_MODES:
        raise ValueError(f"Unknown save mode {mode!r}: use append, overwrite, error / errorifexists or ignore.")
    want = _WRITE_MODES[key]
    cat, db, table = _table_parts(name)
    sink = pa.BufferOutputStream()
    data = df.toArrow()
    with pa.ipc.new_stream(sink, data.schema) as writer:
        writer.write_table(data)
    query = urllib.parse.urlencode({"catalog": cat or "warehouse", "schema": db, "table": table,
                                    "mode": "error_if_exists" if want == "ignore" else want})
    try:
        body, _ = _call("POST", "/api/sandbox/tables/write?" + query, sink.getvalue().to_pybytes(), "application/vnd.apache.arrow.stream")
    except RuntimeError as exc:
        if want == "ignore" and "already exists" in str(exc):
            return None
        raise
    result = json.loads(body)
    ref_key = ".".join(p.lower() for p in (cat, db, table) if p)
    for k in list(_loaded):
        if k == ref_key or k.endswith("." + ref_key) or ref_key.endswith("." + k):
            _loaded[k] = 0.0                    # a pulled copy is stale now
    copied = result.get("tags_copied") or []
    if copied:
        print("🏷️ Tags copied: " + ", ".join(f"{t['tag']}={t['value']}" + (f" on {t['column']}" if t.get("column") else " on the table")
                                             for t in copied))
    print(f"Wrote {result.get('rows', 0)} rows to {result.get('table')}.")
    return None


def _writer_save_as_table(self, name, format=None, mode=None):
    _save_as_table(self._df, name, mode if mode is not None else self._mode)
    return self


def _writer_insert_into(self, tableName, overwrite=None):
    _save_as_table(self._df, tableName, "overwrite" if overwrite else "append")
    return self


DuckDBDataFrameWriter.saveAsTable = _writer_save_as_table
DuckDBDataFrameWriter.insertInto = _writer_insert_into

_orig_create_temp_view = DuckDBDataFrame.createOrReplaceTempView


def _create_temp_view(self, name):
    try:
        _orig_create_temp_view(self, name)
    except Exception:                   # SQLFrame's catalog insists on one table-name depth; the DuckDB registration below is what SQL uses
        pass
    _local.register(name, self.toArrow())


DuckDBDataFrame.createOrReplaceTempView = _create_temp_view

try:
    from itables import show as _itables_show
except Exception:                       # pragma: no cover
    _itables_show = None


def display(obj, limit=50):
    if _itables_show is None:
        return ipy_display(obj)
    if hasattr(obj, "toPandas"):
        _itables_show(obj.limit(limit).toPandas(), paging=True, maxBytes=0)
    elif isinstance(obj, duckdb.DuckDBPyRelation):
        _itables_show(obj.limit(limit).df(), paging=True, maxBytes=0)
    elif hasattr(obj, "head") and hasattr(obj, "columns"):
        _itables_show(obj.head(limit), paging=True, maxBytes=0)
    else:
        ipy_display(obj)


_VOLUMES = "/Volumes/"


def _volume_path(path):
    p = str(path)
    if p.startswith("dbfs:"):
        p = p[len("dbfs:"):]
    if not p.startswith(_VOLUMES):
        raise PermissionError("Only /Volumes/<catalog>/<schema>/<volume>/... paths are available in the notebook sandbox "
                              f"(got {str(path)[:120]!r}); 'file:/...' names this kernel's own files.")
    return p


def _local_path(path):
    """`file:/x` -> /x (this kernel's own files); anything else is not local."""
    p = str(path)
    return p[len("file:"):] if p.startswith("file:") else None


def _files(method, route, path, data=None, **params):
    query = urllib.parse.urlencode({"path": _volume_path(path), **{k: v for k, v in params.items() if v is not None}})
    body, _ = _call(method, f"/api/sandbox/files/{route}?{query}", data, "application/octet-stream")
    return body


def _download(path):
    """A /Volumes file copied into this kernel's temp folder; returns the local path."""
    import tempfile
    data = _files("GET", "read", path)
    folder = tempfile.mkdtemp(prefix="dkw_vol_")
    local = os.path.join(folder, os.path.basename(_volume_path(path).rstrip("/")) or "file")
    with open(local, "wb") as f:
        f.write(data)
    return local


class _FileInfo(tuple):
    __slots__ = ()
    _fields = ("path", "name", "size", "modificationTime")

    def __new__(cls, path, name, size, modificationTime):
        return tuple.__new__(cls, (path, name, size, modificationTime))

    path = property(lambda self: self[0])
    name = property(lambda self: self[1])
    size = property(lambda self: self[2])
    modificationTime = property(lambda self: self[3])

    def isDir(self):
        return self[1].endswith("/")

    def isFile(self):
        return not self.isDir()

    def __repr__(self):
        return f"FileInfo(path={self[0]!r}, name={self[1]!r}, size={self[2]!r}, modificationTime={self[3]!r})"


class _SandboxFs:
    """dbutils.fs for the sandbox: /Volumes/... through the studio's checked file routes (web/sandbox_files.py, your own catalog
    rights), file:/... for this kernel's own files. The warehouse's table files are not reachable."""

    def ls(self, path):
        body = _files("GET", "list", path)
        out = []
        for item in json.loads(body):
            name = item["name"] + ("/" if item["is_dir"] else "")
            mtime = int(time.mktime(time.strptime(item["modified"], "%Y-%m-%d %H:%M:%S")) * 1000) if item.get("modified") else 0
            out.append(_FileInfo(item["path"] + ("/" if item["is_dir"] else ""), name, item["size"], mtime))
        return out

    def head(self, file, maxBytes=65536):
        return _files("GET", "read", file, limit=int(maxBytes)).decode("utf-8", errors="replace")

    def put(self, file, contents, overwrite=False):
        _files("PUT", "write", file, contents.encode("utf-8") if isinstance(contents, str) else bytes(contents),
               overwrite="true" if overwrite else "false")
        return True

    def rm(self, dir, recurse=False):
        """True when deleted, False when nothing was there; a folder needs recurse=True."""
        try:
            _files("DELETE", "delete", dir, recurse="true" if recurse else "false")
        except RuntimeError as exc:
            if "(HTTP 404)" in str(exc):
                return False
            raise
        return True

    def cp(self, from_, to, recurse=False):
        src_local, dst_local = _local_path(from_), _local_path(to)
        data = open(src_local, "rb").read() if src_local is not None else _files("GET", "read", from_)
        if dst_local is not None:
            with open(dst_local, "wb") as f:
                f.write(data)
        else:
            _files("PUT", "write", to, data, overwrite="true")
        return True

    def mv(self, from_, to, recurse=False):
        if _local_path(from_) is None:                # ask first: a refused delete must not leave a copy behind
            _files("DELETE", "delete", from_, recurse="true" if recurse else "false", check_only="true")
        self.cp(from_, to)
        if _local_path(from_) is not None:
            os.remove(_local_path(from_))
        else:
            self.rm(from_, recurse=recurse)
        return True

    def __getattr__(self, name):
        raise PermissionError(f"kiln.fs.{name} is not available in the notebook sandbox; use ls, head, put, cp, mv or rm on /Volumes/... paths.")


class _SandboxDbutils:
    fs = _SandboxFs()

    def __getattr__(self, name):
        raise PermissionError(f"kiln.{name} is not available in the notebook sandbox (kiln.fs works on /Volumes/... paths).")


@register_line_cell_magic
def sql(line, cell=None):
    query = (cell if cell else line).strip()
    if not query:
        return
    _register_dataframes(query)
    result = conn.sql(query)
    if result is not None and _itables_show is not None:
        _itables_show(result.df(), paging=True, maxBytes=0)


ipy = get_ipython()
if ipy is not None:
    _kiln = _SandboxDbutils()
    ipy.user_ns.update({"spark": spark, "conn": conn, "duckrun_conn": conn, "display": display,
                        "kiln": _kiln, "dbutils": _kiln})  # dbutils: older name, kept so existing notebooks run


def _load_mlflow():
    """web/mlflow_shim.py (mounted read-only, DKW_MLFLOW_SHIM) as module `mlflow`: in API mode (DKW_KERNEL_API_URL) it logs runs,
    models and artifacts through the studio's MLflow API as this kernel's user, with the token in ~/.dkw_api_token."""
    path = os.environ.get("DKW_MLFLOW_SHIM", "")
    if not path or not os.path.isfile(path) or not os.environ.get("DKW_KERNEL_API_URL"):
        return None
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location("mlflow", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mlflow"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop("mlflow", None)
        print(f"⚠️ mlflow is not available in this notebook: {exc}")
        return None
    return module


def _load_model_functions():
    """web/kernel_model_functions.py (mounted read-only, DKW_MODEL_FUNCTIONS): predict() and the other model functions on this
    kernel's connection, scored by the studio (POST /api/kernel/model-functions) as this kernel's user, a vector of rows per call.
    A query sent whole to the studio uses the studio's own functions."""
    path = os.environ.get("DKW_MODEL_FUNCTIONS", "")
    if not path or not os.path.isfile(path) or not os.environ.get("DKW_KERNEL_API_URL"):
        return
    import importlib.util
    spec = importlib.util.spec_from_file_location("dkw_model_functions", path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        module.register(_local)
    except Exception as exc:
        print(f"⚠️ Model functions (predict() & co.) are not available in this notebook: {exc}")


_load_model_functions()
_mlflow = _load_mlflow()
if _mlflow is not None and ipy is not None:
    ipy.user_ns.update({"mlflow": _mlflow, "MlflowClient": _mlflow.MlflowClient})

print("🔒 Sandboxed environment: data is read through the governance gateway (masking policies apply).")
print("🔧 Preloaded globals: 'spark', 'conn', 'display()', 'mlflow', '%sql' / '%%sql'. Table files are not accessible: use "
      "spark.table / spark.sql / df.write.saveAsTable.")
