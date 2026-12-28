# Model functions in notebooks: predict(), predict_score(), ai_predict(), ai_score(), ai_classify(), ai_explain() and ai_query()
# (registered models only) with the SQL editor's names, answers and errors, in `%sql`, `spark.sql(...)` and `conn.sql(...)`.
# ai_explain() answers JSON with each input's SHAP contribution, computed by the studio's model runner like every score.
#
# A kernel cannot score a model itself: the registry, the model files and the model runner are the studio's. Each function here is a
# vectorised (Arrow) DuckDB function; every vector of rows (DuckDB passes up to 2,048 at a time, without the rows whose arguments are
# NULL) becomes ONE call to the studio's POST /api/kernel/model-functions, which runs the SQL editor's own rules (web/ai_sql.apply)
# as the kernel's user, with the token the studio writes to ~/.dkw_api_token before every cell (web/kernel_api_token.py).
#
# Self-contained on purpose: kernels cannot import the studio's code. Local kernels run this file as IPython startup file
# 02_dkw_models.py (web/kernel_launch.py) after the notebook shim, so it finds the shim's `duckrun_conn`; sandboxed kernels load it
# as a module (sandbox/shim.py) and call register() on their own connection.
import datetime as _dkw_mf_datetime
import decimal as _dkw_mf_decimal
import json as _dkw_mf_json
import os as _dkw_mf_os
import urllib.error as _dkw_mf_urlerror
import urllib.request as _dkw_mf_request

MAX_CALLS = 5000                       # the studio's limit per request
_DKW_MF_FUNCTIONS = {"predict": "VARCHAR", "predict_score": "DOUBLE", "ai_predict": "VARCHAR", "ai_score": "DOUBLE",
                     "ai_classify": "VARCHAR", "ai_explain": "VARCHAR", "ai_query": "VARCHAR"}


def _dkw_mf_plain(value):
    """JSON for what DuckDB hands over: DECIMAL as a number, dates and times as ISO text."""
    if isinstance(value, _dkw_mf_decimal.Decimal):
        return float(value)
    if isinstance(value, (_dkw_mf_datetime.date, _dkw_mf_datetime.time)):         # datetime is a date
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _dkw_mf_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_dkw_mf_plain(v) for v in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _dkw_mf_post(function, calls):
    base = (_dkw_mf_os.environ.get("DKW_KERNEL_API_URL") or "").rstrip("/")
    if not base:
        raise RuntimeError("Model functions need the studio (DKW_KERNEL_API_URL is not set in this notebook).")
    try:
        with open(_dkw_mf_os.path.join(_dkw_mf_os.path.expanduser("~"), ".dkw_api_token")) as f:
            token = f.read().strip()
    except OSError:
        raise RuntimeError("Model functions need the notebook's API token (~/.dkw_api_token); run the cell again.") from None
    body = _dkw_mf_json.dumps({"function": function, "calls": calls}).encode()
    req = _dkw_mf_request.Request(f"{base}/api/kernel/model-functions", data=body, method="POST",
                                  headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with _dkw_mf_request.urlopen(req, timeout=600) as r:
            return _dkw_mf_json.loads(r.read())["values"]
    except _dkw_mf_urlerror.HTTPError as e:
        try:
            detail = _dkw_mf_json.loads(e.read()).get("detail")
        except Exception:
            detail = None
        raise RuntimeError(str(detail) if detail else f"the studio answered {e.code}") from None
    except _dkw_mf_urlerror.URLError as e:
        raise RuntimeError(f"the studio is not reachable: {e.reason}") from None


def _dkw_mf_function(name):
    import pyarrow as pa

    def run(models, features):
        calls = [[m, _dkw_mf_plain(f)] for m, f in zip(models.to_pylist(), features.to_pylist())]
        values = []
        for start in range(0, len(calls), MAX_CALLS):
            values.extend(_dkw_mf_post(name, calls[start:start + MAX_CALLS]))
        return pa.array(values, pa.float64() if _DKW_MF_FUNCTIONS[name] == "DOUBLE" else pa.string())
    return run


def register(con):
    """Registers the seven model functions on a DuckDB connection (or a duckrun connection: its `.con`)."""
    target = getattr(con, "con", con)
    for name, return_type in _DKW_MF_FUNCTIONS.items():
        try:
            target.remove_function(name)
        except Exception:
            pass
        # No parameter types: the features may be a STRUCT or text, as in the SQL editor. NULL rows never reach the function.
        target.create_function(name, _dkw_mf_function(name), None, return_type, type="arrow")


def plain_predict_in_sqlglot():
    """sqlglot reads predict(<model>, <features>) as BigQuery's ML.PREDICT and writes it back as PREDICT(MODEL ...): DuckDB rejects that
    ("Type with name MODEL does not exist"), so spark.sql() (SQLFrame rewrites every query with sqlglot) and every query the studio
    rewrites failed. Write it back as the plain call it was, in every dialect but BigQuery's (whose ML.PREDICT really is that).
    sqlglot builds each generator's dispatch table once and caches it, so this changes every generator class loaded so far (the
    dialects that matter are imported first) and clears that cache; changing only TRANSFORMS after a first query has no effect.
    The studio calls this too (web/sqlglot_compat.py)."""
    try:
        import importlib
        from sqlglot import exp, generator
    except ImportError:
        return

    def plain(self, e):
        return self.func("PREDICT", e.this, e.expression, e.args.get("params_struct"))
    for name in ("duckdb", "spark", "spark2", "hive", "databricks", "postgres"):
        try:
            importlib.import_module(f"sqlglot.dialects.{name}")
        except Exception:
            pass
    classes, todo = set(), list(generator.Generator.__subclasses__())
    while todo:
        cls = todo.pop()
        if cls not in classes:
            classes.add(cls)
            todo.extend(cls.__subclasses__())
    for cls in classes:
        if "bigquery" not in cls.__module__.lower() and "bigquery" not in cls.__name__.lower():
            cls.TRANSFORMS = {**cls.TRANSFORMS, exp.Predict: plain}
    cache = getattr(generator, "_DISPATCH_CACHE", None)
    if isinstance(cache, dict):
        cache.clear()


plain_predict_in_sqlglot()

if "duckrun_conn" in globals():            # run as a local kernel's startup file, after the notebook shim
    try:
        register(globals()["duckrun_conn"])
    except Exception as _dkw_mf_exc:
        print(f"⚠️ Model functions (predict() & co.) are not available in this notebook: {_dkw_mf_exc}")
