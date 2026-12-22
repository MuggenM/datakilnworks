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

Tables of a catalog this kernel does not have (a bucket mounted as a catalog: the kernel never gets the bucket's credentials) are
read through the studio: a query that names only such tables goes whole to POST /api/kernel/sql with the kernel's API token
(~/.dkw_api_token), which runs it read-only as the kernel's owner, governed like the SQL editor; the rows come back as a local
table. A query that mixes them with this kernel's own tables or DataFrames is refused with a hint.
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

    def local_catalogs():
        return {str(r[0]).lower() for r in raw.execute("SELECT database_name FROM duckdb_databases()").fetchall()}

    def catalogs_named(query):
        """(catalogs of the tables `query` names with a catalog, count of tables named without one) or None (not parsable)."""
        try:
            trees = [t for t in sqlglot.parse(query, read="duckdb") if t is not None]
        except Exception:
            return None
        named, bare = set(), 0
        for tree in trees:
            ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
            for t in tree.find_all(exp.Table):
                fn = t.this
                if isinstance(fn, exp.Anonymous) and fn.name.lower() == "table_changes":
                    arg = fn.expressions[0] if fn.expressions else None
                    if isinstance(arg, exp.Literal) and arg.is_string:
                        try:
                            ref = exp.to_table(arg.this, dialect="duckdb")
                        except Exception:
                            continue
                        if ref.catalog:
                            named.add(ref.catalog.lower())
                        else:
                            bare += 1
                    continue
                if not isinstance(fn, exp.Identifier):
                    continue
                if t.catalog:
                    named.add(t.catalog.lower())
                elif not (not t.db and t.name.lower() in ctes):
                    bare += 1
        return named, bare

    def needs_studio(query):
        """True when `query` names tables of a catalog this kernel does not have, and only those."""
        if not isinstance(query, str):
            return False
        found = catalogs_named(query)
        if not found:
            return False
        named, bare = found
        missing = named - local_catalogs() - {"temp", "system", "memory"}
        if not missing:
            return False
        if bare or named - missing:
            raise RuntimeError("Tables of " + ", ".join(sorted(missing)) + " are read through the studio and cannot be combined with "
                               "this notebook's own tables or DataFrames in one query: read them into a DataFrame first, e.g. "
                               "df = spark.sql(\"SELECT ... FROM " + sorted(missing)[0] + ".dbo.<table>\"), then join the DataFrames.")
        return True

    def from_studio(query):
        """Runs `query` in the studio (POST /api/kernel/sql) as this kernel's owner; returns the name of a local table with the rows."""
        import json
        import urllib.error
        import urllib.request
        import pyarrow as pa
        base = (os.environ.get("DKW_KERNEL_API_URL") or "").rstrip("/")
        if not base:
            raise RuntimeError("Tables in a bucket are read through the studio, and this notebook has no studio address.")
        try:
            with open(os.path.join(os.path.expanduser("~"), ".dkw_api_token")) as f:
                token = f.read().strip()
        except OSError:
            raise RuntimeError("This notebook's API token (~/.dkw_api_token) is missing: run the cell again.") from None
        req = urllib.request.Request(f"{base}/api/kernel/sql", data=json.dumps({"sql": query}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                table = pa.ipc.open_stream(r.read()).read_all()
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read()).get("detail")
            except Exception:
                detail = None
            raise RuntimeError(str(detail) if detail else f"the studio answered {e.code}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"Cannot reach the studio: {e.reason}") from None
        name = f"__dkw_studio_{next(names)}"
        raw.register("__dkw_studio_in", table)
        try:
            raw.execute(f'CREATE OR REPLACE TEMP TABLE "{name}" AS SELECT * FROM __dkw_studio_in').fetchall()
        finally:
            raw.unregister("__dkw_studio_in")
        return name

    def view_of(sql):
        name = f"__dkw_time_travel_{next(names)}"
        raw.execute(f'CREATE OR REPLACE TEMP VIEW "{name}" AS {sql}').fetchall()
        return name

    conn_sql = conn.sql

    def studio_or_local_sql(query, *a, **k):
        if not a and not k and needs_studio(query):
            # the raw connection, past the shim's history wrapper: the studio already recorded this read as the owner's
            return raw.sql(f'SELECT * FROM "{from_studio(query)}"')
        return conn_sql(expand(query), *a, **k)

    conn.sql = studio_or_local_sql
    if hasattr(conn, "execute"):
        conn_execute = conn.execute

        def studio_or_local_execute(query, *a, **k):
            if not a and not k and needs_studio(query):
                return raw.execute(f'SELECT * FROM "{from_studio(query)}"')
            return conn_execute(expand(query), *a, **k)

        conn.execute = studio_or_local_execute

    spark_sql = spark.sql

    def time_travel_spark_sql(query, *a, **k):
        if not a and not k and needs_studio(query):
            return spark_sql(f'SELECT * FROM "{from_studio(query)}"')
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
            name = exp.to_table(tableName, dialect="duckdb").sql(dialect="duckdb")
            as_of = f" {clause(version, timestamp)}" if version is not None or timestamp is not None else ""
            if needs_studio(f"SELECT * FROM {name}"):
                return spark_sql(f'SELECT * FROM "{from_studio(f"SELECT * FROM {name}{as_of}")}"')
            if not as_of:
                return super().table(tableName)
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
