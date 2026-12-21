"""
IPython startup file of local notebook kernels (installed as `03_dkw_time_travel.py` by web/kernel_launch.py, next to
`dkw_time_travel_sql.py.lib`, a copy of web/time_travel_sql.py): time travel in notebooks.

  * `conn.sql(...)` / `%sql` / `spark.sql(...)`: `t VERSION AS OF n`, `t TIMESTAMP AS OF <time>`, `t AT (...)` and
    `table_changes('c.s.t', start [, end])`, rewritten as in the SQL editor (time_travel_sql.expand);
  * `spark.read.option("versionAsOf", n)` or `.option("timestampAsOf", "<time>")` with `.table("c.s.t")`, or with
    `.format("delta").load("<table folder>")`.

A local kernel runs as its own user (admins only; everyone else is sandboxed, sandbox/shim.py sends such queries to the studio),
so the log is read in place, with that user's file rights. Everything lives inside one function: nothing but the patched objects
reaches the notebook's namespace.
"""


def _dkw_time_travel():
    import importlib.machinery
    import importlib.util
    import itertools
    import os

    from IPython import get_ipython

    ipy = get_ipython()
    if ipy is None:
        return
    path = os.environ.get("DKW_TIME_TRAVEL_SQL") or os.path.join(ipy.profile_dir.startup_dir, "dkw_time_travel_sql.py.lib")
    if not os.path.isfile(path):
        return
    loader = importlib.machinery.SourceFileLoader("dkw_time_travel_sql", path)
    tt = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(tt)
    tt.PIN_HISTORY = False
    import sqlglot
    from sqlglot import exp

    ns = ipy.user_ns
    conn, spark = ns.get("duckrun_conn") or ns.get("conn"), ns.get("spark")
    raw = getattr(conn, "con", None)
    if conn is None or spark is None or raw is None:
        return

    def expand(query):
        if not isinstance(query, str) or not tt._HINT.search(query):
            return query
        cur = raw.cursor()
        try:
            # duckrun names the warehouse's catalog after its folder (the shim's WAREHOUSE_DIR): the default of two-part names
            catalog = os.path.basename(os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse").rstrip("/")) or "warehouse"
            return tt.expand(query, cur, catalog)
        finally:
            cur.close()

    names = itertools.count(1)

    def view_of(sql):
        name = f"__dkw_time_travel_{next(names)}"
        raw.execute(f'CREATE OR REPLACE TEMP VIEW "{name}" AS {sql}').fetchall()
        return name

    conn_sql = conn.sql
    conn.sql = lambda query, *a, **k: conn_sql(expand(query), *a, **k)
    if hasattr(conn, "execute"):
        conn_execute = conn.execute
        conn.execute = lambda query, *a, **k: conn_execute(expand(query), *a, **k)

    spark_sql = spark.sql

    def time_travel_spark_sql(query, *a, **k):
        expanded = expand(query)
        if expanded == query:
            return spark_sql(query, *a, **k)
        return spark_sql(f'SELECT * FROM "{view_of(expanded)}"')   # SQLFrame parses Spark SQL: give it a plain view

    spark.sql = time_travel_spark_sql

    def clause(version, timestamp):
        if version is not None:
            if not str(version).strip().isdigit():
                raise tt.TimeTravelError("versionAsOf needs a version number (0, 1, 2, ...).")
            return f"VERSION AS OF {int(version)}"
        return "TIMESTAMP AS OF " + exp.Literal.string(str(timestamp)).sql(dialect="duckdb")

    base = type(spark)._reader

    class TimeTravelReader(base):
        def _as_of(self, options=None):
            o = {str(key).lower(): value for key, value in {**(self.state_options or {}), **(options or {})}.items()}
            return o.get("versionasof"), o.get("timestampasof")

        def table(self, tableName):
            version, timestamp = self._as_of()
            if version is None and timestamp is None:
                return super().table(tableName)
            name = exp.to_table(tableName, dialect="duckdb").sql(dialect="duckdb")
            return spark_sql(f'SELECT * FROM "{view_of(expand(f"SELECT * FROM {name} {clause(version, timestamp)}"))}"')

        def load(self, path=None, format=None, schema=None, **options):
            version, timestamp = self._as_of(options)
            if (version is None and timestamp is None) or path is None or isinstance(path, (list, tuple)):
                return super().load(path, format=format, schema=schema, **options)
            folder = os.path.abspath(str(path))
            ident = ("", "", folder)
            history = tt._history(folder, ident)
            if version is None:
                version = tt._version_at(tt._time_ms(sqlglot.parse_one(exp.Literal.string(str(timestamp)).sql("duckdb"), read="duckdb")),
                                         history, ident)
            elif not str(version).strip().isdigit():
                raise tt.TimeTravelError("versionAsOf needs a version number (0, 1, 2, ...).")
            tt._check_version(int(version), history, folder, ident)
            literal = exp.Literal.string(folder).sql(dialect="duckdb")
            return spark_sql(f'SELECT * FROM "{view_of(f"SELECT * FROM delta_scan({literal}, version => {int(version)})")}"')

    type(spark)._reader = TimeTravelReader


try:
    _dkw_time_travel()
except Exception as _exc:                       # never break the kernel's start
    print(f"⚠️ time travel is not available in this notebook: {_exc}")
del _dkw_time_travel
