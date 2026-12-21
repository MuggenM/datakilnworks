#!/usr/bin/env python3
"""Time travel in local notebook kernels (web/kernel_time_travel.py on top of the installed shim): `conn.sql`, `%sql` and
`spark.sql` with VERSION AS OF / TIMESTAMP AS OF / table_changes, and `spark.read.option("versionAsOf" | "timestampAsOf")` with
`.table(...)` and `.format("delta").load(<folder>)`; plus that kernel_launch installs both files. Sandboxed kernels send such
queries to the studio: section 2c of scratch/test_notebook_sandbox.py.
    ci/run_test.sh time_travel_notebooks
A REAL IPython kernel with the image's installed shim (skipped where there is none) on a throwaway warehouse."""
import datetime, os, shutil, sys, tempfile, time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INSTALLED_SHIM = "/root/.ipython/profile_default/startup/00_dkw_shim.py"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


print("1. kernel_launch installs the startup file and the module")
src = open(os.path.join(ROOT, "web", "kernel_launch.py")).read()
check("03_dkw_time_travel.py and dkw_time_travel_sql.py.lib are written",
      '"03_dkw_time_travel.py"' in src and '"dkw_time_travel_sql.py.lib"' in src)
iso = open(os.path.join(ROOT, "web", "kernel_isolation.py")).read()
check("the kernelspec names both", '"DKW_KERNEL_TIME_TRAVEL": TIME_TRAVEL' in iso and '"DKW_KERNEL_TIME_TRAVEL_SQL": TIME_TRAVEL_SQL' in iso)
mod = open(os.path.join(ROOT, "web", "time_travel_sql.py")).read()
check("the module imports nothing of web at module level",
      not any(line.startswith(("from web", "import web")) for line in mod.splitlines()))

print("2. a real kernel")
try:
    import jupyter_client
except ImportError:
    jupyter_client = None
if jupyter_client is None or not os.path.exists(INSTALLED_SHIM):
    print("  [SKIP] no jupyter_client or no installed shim (run inside the studio image)")
else:
    import pyarrow as pa
    from deltalake import DeltaTable, write_deltalake
    top = tempfile.mkdtemp(prefix="ttkernel_")
    wh = os.path.join(top, "warehouse")                     # duckrun names the catalog after the folder
    table = os.path.join(wh, "dbo", "orders")
    write_deltalake(table, pa.table({"id": [1, 2]}))                             # v0: 2 rows
    time.sleep(1.2)
    between = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    time.sleep(1.2)
    write_deltalake(table, pa.table({"id": [3]}), mode="append")                  # v1: 3 rows
    DeltaTable(table).delete("id = 1")                                            # v2: 2 rows
    env = {**os.environ, "WAREHOUSE_DIR": wh, "DKW_TIME_TRAVEL_SQL": os.path.join(ROOT, "web", "time_travel_sql.py")}
    km, kc = jupyter_client.manager.start_new_kernel(kernel_name="python3", env=env)

    def run(code):
        out, mid = [], kc.execute(code)
        while True:
            m = kc.get_iopub_msg(timeout=300)
            if m["parent_header"].get("msg_id") != mid:
                continue
            t = m["msg_type"]
            if t == "stream":
                out.append(m["content"]["text"])
            elif t == "error":
                out.append("ERROR " + m["content"]["ename"] + ": " + m["content"]["evalue"][:300])
            elif t == "status" and m["content"]["execution_state"] == "idle":
                return "".join(out).strip()

    try:
        before = run("print(spark.read.table('warehouse.dbo.orders').count())")
        print(f"  (before the startup file: spark.read.table('warehouse.dbo.orders') -> {before[:120]})")
        r = run(f"exec(open({os.path.join(ROOT, 'web', 'kernel_time_travel.py')!r}).read()); print('loaded')")
        check("the startup file loads", r == "loaded", r)
        r = run("print(conn.sql('SELECT count(*) FROM warehouse.dbo.orders').fetchall()[0][0])")
        check("the latest version (sanity)", r == "2", r)
        r = run("print(conn.sql('SELECT count(*) FROM warehouse.dbo.orders VERSION AS OF 1').fetchall()[0][0])")
        check("conn.sql with VERSION AS OF", r == "3", r)
        r = run(f"print(conn.sql(\"SELECT count(*) FROM dbo.orders TIMESTAMP AS OF '{between}'\").fetchall()[0][0])")
        check("conn.sql with TIMESTAMP AS OF and a two-part name", r == "2", r)
        r = run("print(spark.sql('SELECT * FROM warehouse.dbo.orders VERSION AS OF 1').count())")
        check("spark.sql with VERSION AS OF", r == "3", r)
        r = run("print(sorted(r['id'] for r in spark.sql(\"SELECT id FROM table_changes('warehouse.dbo.orders', 2) WHERE _change_type = 'delete'\").collect()))")
        check("spark.sql with table_changes", r == "[1]", r)
        r = run("get_ipython().run_line_magic('sql', 'SELECT * FROM warehouse.dbo.orders AT (VERSION => 0)'); print('ok')")
        check("%sql with AT (VERSION => 0)", r.endswith("ok") and "ERROR" not in r, r)
        r = run("print(spark.read.option('versionAsOf', 1).table('warehouse.dbo.orders').count())")
        check("spark.read.option('versionAsOf').table(...)", r == "3", r)
        r = run(f"print(spark.read.option('timestampAsOf', '{between}').table('warehouse.dbo.orders').count())")
        check("spark.read.option('timestampAsOf').table(...)", r == "2", r)
        r = run(f"print(spark.read.format('delta').option('versionAsOf', 0).load({table!r}).count())")
        check("spark.read.format('delta').option('versionAsOf').load(folder)", r == "2", r)
        r = run("print(spark.read.table('warehouse.dbo.orders').count())")
        check("a read without options behaves as before the startup file", r == before, (r, before))
        r = run("conn.sql('SELECT * FROM warehouse.dbo.orders VERSION AS OF 9')")
        check("a missing version says which exist", "ERROR" in r and "0 to 2" in r, r)
        r = run("print(list(k for k in globals() if 'time_travel' in k or k == 'tt'))")
        check("nothing new in the notebook's namespace", r == "[]", r)
    finally:
        km.shutdown_kernel(now=True)
        shutil.rmtree(top, ignore_errors=True)

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
