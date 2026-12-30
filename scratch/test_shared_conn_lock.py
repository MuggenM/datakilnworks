"""The studio's shared duckrun connection is never used from two threads at once.

Regression run on the VPS (2026-12-30): about 1 in 48 SQL editor writes answered "Resource In Use Error: connection is busy with
another call" although the write had committed. Writes run on the SHARED connection in a worker thread (execute_sql's duckrun
branch), while every other request's get_duckrun_conn() syncs catalogs / mounts and refreshes on that same connection from the event
loop; DuckDB refuses the second call instead of waiting.

Runs a real uvicorn server (a real event loop) on a throwaway WAREHOUSE_DIR: one client sends big INSERTs through /api/sql/execute,
others send SELECT 1 after marking a table change (which makes get_duckrun_conn() refresh the shared connection) and export a query
as Parquet (the export used the shared connection from a worker thread too). No answer may carry the busy error."""
import os
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix="sharedconn_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
for wh in ("WH_STARTER_ENDPOINT", "WH_ANALYTICS_PRO_ENDPOINT", "WH_ETL_BATCH_ENDPOINT"):
    os.environ[wh] = "http://127.0.0.1:9"          # no compute node: every statement runs in the studio

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import requests  # noqa: E402
import uvicorn  # noqa: E402
from web import app as app_module, auth, table_changes  # noqa: E402

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
PORT = 18766
BASE = f"http://127.0.0.1:{PORT}"
server = uvicorn.Server(uvicorn.Config(app_module.app, host="127.0.0.1", port=PORT, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
for _ in range(240):
    try:
        if requests.get(f"{BASE}/healthz", timeout=2).ok:
            break
    except Exception:
        pass
    time.sleep(0.5)
TOKEN = auth.create_access_token(auth.get_user_by_username("admin"))
H = {"Authorization": f"Bearer {TOKEN}"}


def sql(q, timeout=300):
    r = requests.post(f"{BASE}/api/sql/execute", json={"query": q}, headers=H, timeout=timeout)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"_text": r.text[:300]}


BUSY = "busy with another call"
try:
    st, r = sql("CREATE TABLE warehouse.dbo.big AS SELECT range AS id FROM range(10)")
    check("a table is made", st == 200 and r.get("success") is not False and not r.get("error"), (st, r))
    answers = {"write": [], "read": [], "export": []}
    stop = threading.Event()

    def writer():
        for i in range(8):
            answers["write"].append(sql(f"INSERT INTO warehouse.dbo.big SELECT range + {1000000 * (i + 1)} FROM range(1500000)"))
        stop.set()

    def reader():
        while not stop.is_set():
            table_changes.mark()                     # as a pipeline creating a table would: the next hand-out refreshes
            answers["read"].append(sql("SELECT 1 AS one"))

    def exporter():
        while not stop.is_set():
            r = requests.post(f"{BASE}/api/sql/export/parquet", json={"query": "SELECT count(*) AS n FROM warehouse.dbo.big"},
                              headers=H, timeout=300)
            answers["export"].append((r.status_code, r.text[:300] if r.status_code != 200 else ""))

    threads = [threading.Thread(target=f) for f in (writer, reader, reader, exporter)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join(600)
    print(f"  ({time.time() - t0:.0f} s: {len(answers['write'])} writes, {len(answers['read'])} reads, {len(answers['export'])} exports)")

    def busy(items):
        return [x for x in items if BUSY in str(x)]
    check("no write answers 'connection is busy'", not busy(answers["write"]), busy(answers["write"])[:2])
    check("no read answers 'connection is busy'", not busy(answers["read"]), busy(answers["read"])[:2])
    check("no export answers 'connection is busy'", not busy(answers["export"]), busy(answers["export"])[:2])
    ok_writes = [a for a in answers["write"] if a[0] == 200 and a[1].get("success") is not False and not a[1].get("error")]
    check("every write succeeded", len(ok_writes) == 8, [a for a in answers["write"] if a not in ok_writes][:2])
    st, r = sql("SELECT count(*) AS n FROM warehouse.dbo.big")
    n = (r.get("rows") or [{}])[0].get("n")
    check("...and the table holds every row", n == 10 + 8 * 1500000, (st, n))
    check("reads were made while the writes ran", len(answers["read"]) >= 4, len(answers["read"]))
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

server.should_exit = True
print("\nALL PASS" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")
os._exit(1 if FAIL else 0)                          # Ray (if it started) would decide the exit code otherwise
