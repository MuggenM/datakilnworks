#!/usr/bin/env python3
"""Time travel in local notebook kernels (web/kernel_time_travel.py on top of the installed shim): `conn.sql`, `%sql` and
`spark.sql` with VERSION AS OF / TIMESTAMP AS OF / table_changes, and `spark.read.option("versionAsOf" | "timestampAsOf")` with
`.table(...)` and `.format("delta").load(<folder>)`; plus that kernel_launch installs both files. Sandboxed kernels send such
queries to the studio: section 2c of scratch/test_notebook_sandbox.py.
    ci/run_test.sh time_travel_notebooks
A REAL IPython kernel with the image's installed shim (skipped where there is none) on a throwaway warehouse."""
import datetime, os, shutil, sys, tempfile, time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STARTUP = os.environ.get("TT_STARTUP") or os.path.join(ROOT, "web", "kernel_time_travel.py")   # (another copy: to see a check fail)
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
    # a fake studio for the tables this kernel cannot reach (a bucket catalog): records each query, answers Arrow
    import http.server, json as _json, threading
    seen = []
    class Studio(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            body = _json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers.get("Authorization"), body.get("sql")))
            if "refuse_me" in body.get("sql", ""):
                out = _json.dumps({"detail": "Access denied: the studio says no"}).encode()
                self.send_response(403); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out); return
            import io
            sink = io.BytesIO()
            t = pa.table({"v": [10, 20]})
            with pa.ipc.new_stream(sink, t.schema) as w: w.write_table(t)
            self.send_response(200); self.send_header("Content-Type", "application/vnd.apache.arrow.stream"); self.end_headers()
            self.wfile.write(sink.getvalue())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Studio)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    token_file = os.path.join(os.path.expanduser("~"), ".dkw_api_token")
    had_token = os.path.exists(token_file)
    if not had_token:
        open(token_file, "w").write("tok-123")
    env = {**os.environ, "WAREHOUSE_DIR": wh, "DKW_TIME_TRAVEL_SQL": os.path.join(ROOT, "web", "time_travel_sql.py"),
           "DKW_KERNEL_API_URL": f"http://127.0.0.1:{srv.server_address[1]}"}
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
        r = run(f"exec(open({STARTUP!r}).read()); print('loaded')")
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
        print("   tables of a catalog the kernel does not have (a bucket) are read through the studio")
        seen.clear()
        r = run("print(conn.sql('SELECT v FROM lake.dbo.t VERSION AS OF 0').fetchall())")
        check("conn.sql on a bucket table goes to the studio", r == "[(10,), (20,)]", r)
        check("...as one request with the kernel's token and the query as written",
              seen[-1:] == [("/api/kernel/sql", "Bearer " + open(token_file).read().strip(), "SELECT v FROM lake.dbo.t VERSION AS OF 0")], seen)
        r = run("print(spark.read.option('versionAsOf', 3).table('lake.dbo.t').count())")
        check("spark.read.option('versionAsOf').table on a bucket table", r == "2" and "VERSION AS OF 3" in (seen[-1][2] or ""), (r, seen[-1:]))
        r = run("print(spark.read.table('lake.dbo.t').count())")
        check("...and without options (the latest)", r == "2" and seen[-1][2] == "SELECT * FROM lake.dbo.t", (r, seen[-1:]))
        r = run("print(spark.sql(\"SELECT * FROM table_changes('lake.dbo.t', 1)\").count())")
        check("table_changes of a bucket table in spark.sql", r == "2" and "table_changes" in seen[-1][2], (r, seen[-1:]))
        r = run("get_ipython().run_line_magic('sql', 'SELECT * FROM lake.dbo.t'); print('ok')")
        check("%sql on a bucket table", r.endswith("ok") and "ERROR" not in r, r)
        r = run("_dkw_logged = []; _log_notebook_query = lambda q, *a, **k: _dkw_logged.append(q); "
                "conn.sql('SELECT v FROM lake.dbo.t'); get_ipython().run_line_magic('sql', 'SELECT * FROM lake.dbo.t'); "
                "conn.sql('SELECT count(*) FROM warehouse.dbo.orders'); print(_dkw_logged)")
        check("a read through the studio leaves no second history row (the studio records it)",
              "__dkw_studio" not in r and "lake.dbo.t" not in r and "warehouse.dbo.orders" in r, r)
        n = len(seen)
        r = run("conn.sql('SELECT * FROM lake.dbo.t JOIN warehouse.dbo.orders USING (id)')")
        check("a bucket table next to a local one says how to do it", "cannot be combined" in r and len(seen) == n, (r, seen[n:]))
        r = run("print(conn.sql('SELECT count(*) FROM warehouse.dbo.orders').fetchall()[0][0])")
        check("a local table never goes to the studio", r == "2" and len(seen) == n, (r, seen[n:]))
        r = run("conn.sql('SELECT refuse_me FROM lake.dbo.t')")
        check("the studio's refusal is shown", "Access denied: the studio says no" in r, r)
        r = run("print(list(k for k in globals() if 'time_travel' in k or k == 'tt'))")
        check("nothing new in the notebook's namespace", r == "[]", r)
    finally:
        km.shutdown_kernel(now=True)
        shutil.rmtree(top, ignore_errors=True)
        srv.shutdown()
        if not had_token:
            os.unlink(token_file)

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
