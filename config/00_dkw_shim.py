import os
import re
import time
import uuid
import sqlite3
import datetime
import shutil
import inspect
import duckdb
import duckrun
from sqlframe.duckdb import DuckDBSession
from sqlframe.duckdb.readwriter import DuckDBDataFrameReader, DuckDBDataFrameWriter
from sqlframe.duckdb.catalog import DuckDBCatalog
from sqlglot import exp
from sqlframe.duckdb.dataframe import DuckDBDataFrame
from IPython import get_ipython
from IPython.core.magic import register_line_cell_magic
from itables import show as itables_show
from IPython.display import display as ipy_display

# SQLFrame's toPandas() hands pandas the DuckDB connection; pandas then warns on every display() that it only supports
# SQLAlchemy / sqlite3 connections. Harmless here, so only that one message is silenced; every other warning still shows.
import warnings as _warnings
_warnings.filterwarnings("ignore", message=r"pandas only supports SQLAlchemy connectable", category=UserWarning)

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
os.makedirs(WAREHOUSE_DIR, exist_ok=True)

# 1. Initialize duckrun connection mapped to the local Delta Lake warehouse
duckrun_conn = duckrun.connect(WAREHOUSE_DIR, read_only=False)

# 2. The SQLFrame session `spark` shares the underlying DuckDB instance (duckrun_conn.con); it is created in section 5
#    (_LocalSession), whose reader maps /Volumes paths.

# 3. Helper to auto-register SQLFrame DataFrames referenced in SQL queries
def _auto_register_df_from_query(query: str):
    """Inspects the query and notebook namespace to automatically register any referenced SQLFrame DataFrames."""
    ipy = get_ipython()
    ns = ipy.user_ns if ipy else {}
    # Also check caller frames if ipython namespace is empty
    if not ns:
        frame = inspect.currentframe()
        while frame:
            if frame.f_locals:
                ns.update(frame.f_locals)
            frame = frame.f_back

    for name, val in ns.items():
        if isinstance(val, DuckDBDataFrame):
            if re.search(r'\b' + re.escape(name) + r'\b', query):
                try:
                    duckrun_conn.register(name, val.toArrow())
                except Exception:
                    duckrun_conn.register(name, val.toPandas())

# Patch DuckDBDataFrame.createOrReplaceTempView to automatically register in duckrun
_orig_create_temp_view = DuckDBDataFrame.createOrReplaceTempView
def _patched_create_temp_view(self, name: str) -> None:
    _orig_create_temp_view(self, name)
    try:
        duckrun_conn.register(name, self.toArrow())
    except Exception:
        duckrun_conn.register(name, self.toPandas())
DuckDBDataFrame.createOrReplaceTempView = _patched_create_temp_view

# Audit Logging Helper for Notebook Queries
HISTORY_DB = os.path.join(WAREHOUSE_DIR, ".metadata", "history.db")

def _log_notebook_query(query_text: str, duration_ms: float, rows: int = 0, status: str = "SUCCESS", err: str = None):
    try:
        os.makedirs(os.path.dirname(HISTORY_DB), exist_ok=True)
        with sqlite3.connect(HISTORY_DB, timeout=5.0) as sconn:
            sconn.execute("PRAGMA journal_mode=WAL;")
            sconn.execute("PRAGMA synchronous=NORMAL;")
            qid = f"q_{uuid.uuid4().hex[:8]}"
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sconn.execute("""
                INSERT INTO query_history (
                    query_id, query_text, executed_at, duration_ms,
                    rows_produced, status, error_message, client,
                    is_mutation, user
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (qid, query_text.strip(), now_str, round(duration_ms, 2), rows, status, err, "NOTEBOOK", 0, "admin"))
    except Exception:
        pass

# Wrap duckrun_conn.sql to auto-register any SQLFrame DataFrames referenced in queries
_orig_duckrun_sql = duckrun_conn.sql
def _smart_duckrun_sql(query: str, *args, **kwargs):
    _auto_register_df_from_query(query)
    start_t = time.perf_counter()
    try:
        res = _orig_duckrun_sql(query, *args, **kwargs)
        elapsed_ms = (time.perf_counter() - start_t) * 1000
        rows = 0
        if res is not None and hasattr(res, "__len__"):
            try:
                rows = len(res)
            except Exception:
                rows = 0
        _log_notebook_query(query, elapsed_ms, rows=rows, status="SUCCESS")
        return res
    except Exception as e:
        elapsed_ms = (time.perf_counter() - start_t) * 1000
        _log_notebook_query(query, elapsed_ms, rows=0, status="FAILED", err=str(e))
        raise e
duckrun_conn.sql = _smart_duckrun_sql

# 4. display() implementation
def display(obj, limit=50):
    """display(): shows a DataFrame as an interactive table."""
    if hasattr(obj, "toPandas"):
        pdf = obj.limit(limit).toPandas()
        itables_show(pdf, paging=True, maxBytes=0)
    elif isinstance(obj, (duckdb.DuckDBPyRelation, duckdb.DuckDBPyConnection)):
        itables_show(obj.limit(limit).df(), paging=True, maxBytes=0)
    elif hasattr(obj, "head") and hasattr(obj, "columns"):  # pandas / polars
        itables_show(obj.head(limit), paging=True, maxBytes=0)
    else:
        ipy_display(obj)

# 5. dbutils (file system and notebook context)
class DBUtilsFS:
    """dbutils.fs for local kernels. `/Volumes/<catalog>/<schema>/<volume>/<path>` (or `dbfs:/Volumes/...`) is the volume's
    managed folder `WAREHOUSE_DIR/volumes/<catalog>/<schema>/<volume>/<path>`, as in the studio and the notebook sandbox;
    any other path is relative to WAREHOUSE_DIR (with the old `dbo/` fallback)."""

    @staticmethod
    def _volume_path(path: str):
        p = path.strip()
        if p.startswith("dbfs:"):
            p = p[len("dbfs:"):]
        if p.rstrip("/") == "/Volumes":
            raise ValueError("Name the volume: /Volumes/<catalog>/<schema>/<volume>/...")
        if not p.startswith("/Volumes/"):
            return None
        bits = [b for b in p[len("/Volumes/"):].split("/") if b not in ("", ".")]
        if len(bits) < 3:
            raise ValueError("Name the volume: /Volumes/<catalog>/<schema>/<volume>/...")
        if ".." in bits:
            raise ValueError(f"'..' is not allowed in a volume path: {path}")
        return os.path.join(WAREHOUSE_DIR, "volumes", *bits)

    @staticmethod
    def _file_path(path: str):
        """`file:/x`, `file:///x` = this kernel's own file /x."""
        p = path.strip()
        if not p.startswith("file:"):
            return None
        return "/" + p[len("file:"):].lstrip("/")

    @classmethod
    def _resolve_path(cls, path: str) -> str:
        vol = cls._volume_path(path)
        if vol is not None:
            return vol
        own = cls._file_path(path)
        if own is not None:
            return own
        clean = path.replace("dbfs:/", "").lstrip("/")
        direct = os.path.join(WAREHOUSE_DIR, clean)
        # Check direct path first
        if os.path.exists(direct):
            return direct
        # Duckrun often nests tables under the default schema (e.g. dbo/)
        dbo_path = os.path.join(WAREHOUSE_DIR, "dbo", clean)
        if os.path.exists(dbo_path):
            return dbo_path
        return direct

    @staticmethod
    def _shown_path(full_path: str) -> str:
        rel = os.path.relpath(full_path, WAREHOUSE_DIR)
        if rel == ".." or rel.startswith(".." + os.sep):
            return "file:" + full_path
        if rel.startswith("volumes" + os.sep):
            return "/Volumes/" + rel[len("volumes") + 1:].replace(os.sep, "/")
        return f"dbfs:/{rel}"

    @classmethod
    def ls(cls, path: str):
        resolved = cls._resolve_path(path)
        if not os.path.exists(resolved):
            return []
        items = []
        for name in os.listdir(resolved):
            full_path = os.path.join(resolved, name)
            items.append({
                "path": cls._shown_path(full_path),
                "name": name,
                "size": os.path.getsize(full_path),
                "isDir": os.path.isdir(full_path)
            })
        return items

    @classmethod
    def rm(cls, path: str, recurse: bool = False) -> bool:
        """True when something was removed, False when nothing was there; a folder needs recurse=True."""
        resolved = cls._resolve_path(path)
        if os.path.isdir(resolved) and not os.path.islink(resolved):
            if not recurse:
                raise IsADirectoryError(f"{path} is a folder: use kiln.fs.rm(path, recurse=True)")
            shutil.rmtree(resolved)
            return True
        if os.path.lexists(resolved):
            os.remove(resolved)
            return True
        return False

    @classmethod
    def _target_path(cls, path: str) -> str:
        """Where a NEW file or folder goes (no dbo/ fallback: that is for finding existing tables)."""
        vol = cls._volume_path(path)
        if vol is not None:
            return vol
        own = cls._file_path(path)
        if own is not None:
            return own
        return os.path.join(WAREHOUSE_DIR, path.replace("dbfs:/", "").lstrip("/"))

    @classmethod
    def mkdirs(cls, path: str):
        os.makedirs(cls._target_path(path), exist_ok=True)
        return True

    @classmethod
    def put(cls, file: str, contents, overwrite: bool = False) -> bool:
        """Writes text (UTF-8) or bytes; an existing file is replaced only with overwrite=True."""
        target = cls._target_path(file)
        if os.path.lexists(target) and not overwrite:
            raise FileExistsError(f"{file} already exists: use kiln.fs.put(path, contents, overwrite=True)")
        if os.path.isdir(target):
            raise IsADirectoryError(f"{file} is a folder")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(contents.encode("utf-8") if isinstance(contents, str) else bytes(contents))
        return True

    @classmethod
    def cp(cls, from_: str, to: str, recurse: bool = False) -> bool:
        """Copies a file to the path `to`; a folder needs recurse=True."""
        src, dst = cls._resolve_path(from_), cls._target_path(to)
        if os.path.isdir(src):
            if not recurse:
                raise IsADirectoryError(f"{from_} is a folder: use kiln.fs.cp(from_, to, recurse=True)")
            shutil.copytree(src, dst, dirs_exist_ok=True)
            return True
        if not os.path.exists(src):
            raise FileNotFoundError(f"No such file: {from_}")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        return True

    @classmethod
    def mv(cls, from_: str, to: str, recurse: bool = False) -> bool:
        """Moves a file to the path `to`; a folder needs recurse=True."""
        src, dst = cls._resolve_path(from_), cls._target_path(to)
        if os.path.isdir(src) and not recurse:
            raise IsADirectoryError(f"{from_} is a folder: use kiln.fs.mv(from_, to, recurse=True)")
        if not os.path.lexists(src):
            raise FileNotFoundError(f"No such file: {from_}")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        return True

    @classmethod
    def head(cls, path: str, max_bytes: int = 65536):
        resolved = cls._resolve_path(path)
        with open(resolved, "rb") as f:
            return f.read(max_bytes).decode("utf-8", errors="replace")

def _spark_path(path):
    """spark.read path: `/Volumes/...` (and `dbfs:/Volumes/...`) = the volume's folder; anything else unchanged."""
    if path is None:
        return None
    if isinstance(path, (list, tuple)):
        return [_spark_path(p) for p in path]
    vol = DBUtilsFS._volume_path(str(path))
    return vol if vol is not None else path


class _VolumesReader(DuckDBDataFrameReader):
    def load(self, path=None, format=None, schema=None, **options):
        return super().load(_spark_path(path), format=format, schema=schema, **options)

    def csv(self, path, *args, **kwargs):
        return super().csv(_spark_path(path), *args, **kwargs)

    def json(self, path, *args, **kwargs):
        return super().json(_spark_path(path), *args, **kwargs)

    def parquet(self, *paths, **options):
        return super().parquet(*[_spark_path(p) for p in paths], **options)


class _VolumesWriter(DuckDBDataFrameWriter):
    # df.write.csv / parquet / json / save all end in _write(path, ...): map /Volumes paths there and make missing parent
    # folders (as dbutils.fs.put does). DuckDB's COPY writes one file at the path.
    def _write(self, path, mode, **options):
        vol = DBUtilsFS._volume_path(str(path)) if path is not None else None
        if vol is not None:
            os.makedirs(os.path.dirname(vol), exist_ok=True)
            path = vol
        return super()._write(path, mode, **options)


class _LocalCatalog(DuckDBCatalog):
    # SQLFrame finds a DataFrame's columns through a temporary view, filtered by the CURRENT schema. duckrun's connection sits
    # in `dbo`, DuckDB keeps temporary views in `temp.main`: without this every schema was empty and spark.read looped
    # (it re-reads until it knows the columns) until RecursionError.
    TEMP_SCHEMA_FILTER = exp.column("table_schema").eq("main")


class _LocalSession(DuckDBSession):
    _reader = _VolumesReader
    _writer = _VolumesWriter
    _catalog = _LocalCatalog


spark = _LocalSession(conn=duckrun_conn.con)   # the notebook's Spark session (see section 2)


class DBUtilsNotebook:
    @staticmethod
    def exit(value: str = ""):
        print(f"Notebook exited with: {value}")

class DBUtils:
    fs = DBUtilsFS()
    notebook = DBUtilsNotebook()

dbutils = DBUtils()

# 6. Cell magic %sql and %%sql for interactive SQL execution
@register_line_cell_magic
def sql(line, cell=None):
    query = (cell if cell else line).strip()
    if not query:
        return
    _auto_register_df_from_query(query)
    res = duckrun_conn.sql(query)
    if res is not None and hasattr(res, "df"):
        try:
            df = res.df()
            itables_show(df, paging=True, maxBytes=0)
        except Exception:
            pass
    elif res is not None and hasattr(res, "show"):
        res.show()

# 7. Preload MLflow tracking shim
try:
    import sys
    sys.path.insert(0, "/workspace")
    from web import mlflow_shim as mlflow
    sys.modules["mlflow"] = mlflow
    _has_mlflow = True
except Exception:
    _has_mlflow = False

# Export objects to the notebook's global namespace if running inside IPython
ipy = get_ipython()
if ipy is not None:
    globals_dict = {
        "spark": spark,
        "kiln": dbutils,
        "dbutils": dbutils,  # older name, kept so existing notebooks run
        "display": display,
        "conn": duckrun_conn,
        "duckrun_conn": duckrun_conn,
    }
    if _has_mlflow:
        globals_dict["mlflow"] = mlflow
        globals_dict["MlflowClient"] = mlflow.MlflowClient
        try:
            mlflow.autolog(silent=True)
        except Exception:
            pass
    ipy.user_ns.update(globals_dict)

print("⚡ Data Kiln Works notebook ready (SQLFrame + duckrun + DuckDB).")
print(f"📦 SparkSession initialized. Warehouse path: {WAREHOUSE_DIR}")
print("🔧 Preloaded globals: 'spark', 'kiln' (file utilities), 'display()', 'conn', 'mlflow', '%sql' / '%%sql'")
print("🤖 MLflow Autologging enabled for Scikit-Learn & ML frameworks.")
