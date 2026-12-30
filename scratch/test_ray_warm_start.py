#!/usr/bin/env python3
"""The first SQL query after a studio start does not wait for Ray (hand test F7: ~15 s on the VPS while the embedded Ray
cluster and its DuckDB actors started inside that query).
    ci/run_test.sh ray_warm_start
Checks, on a throwaway warehouse with no compute nodes (so `wh_starter`, ray_workers 2, falls through to Ray):
  - a pool that is not ready is never waited for: `ray_manager.use_pool` answers at once and starts the pool in the background,
    the query runs in-process;
  - the pool becomes ready on its own and later queries run on a Ray actor;
  - through the API: the first query answers quickly and correctly, a later one comes from a Ray actor."""
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="raywarm_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"):
    os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9",
                  WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "RAY_ADDRESS"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:400]}" if detail != "" and not cond else ""))
    if not cond:
        FAIL.append(name)


def wait_until(fn, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.5)
    return False


from web import ray_engine  # noqa: E402

if not ray_engine.RAY_INSTALLED:
    print("Ray is not installed: nothing to test")
    sys.exit(1)
M = ray_engine.ray_manager

print("a pool that is not ready is not waited for")
t = time.perf_counter()
first = M.use_pool("wh_unit", 1)
took = time.perf_counter() - t
check("use_pool answers False while Ray is not started", first is False, first)
check(f"...at once ({took:.2f} s)", took < 1.0, took)
check("the pool becomes ready in the background", wait_until(lambda: M.use_pool("wh_unit", 1)))
r = M.execute_query("wh_unit", "SELECT 41 + 1 AS x")
check("a ready pool answers on a Ray actor", r.get("success") and r.get("rows") == [[42]], r)
t = time.perf_counter()
M.use_pool("wh_other", 1)
check("a second warehouse's pool does not block either", time.perf_counter() - t < 1.0)
check("...and becomes ready too", wait_until(lambda: M.use_pool("wh_other", 1)))
M.scale_warehouse("wh_other", 0)
check("a pool scaled to 0 is not ready", M.use_pool("wh_other", 0) is False)

print("through the API")
from fastapi.testclient import TestClient  # noqa: E402
from web import auth  # noqa: E402
import web.app as app_module  # noqa: E402

with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
for wid in list(M.actor_pools):
    M.scale_warehouse(wid, 0)
with TestClient(app_module.app, client=("203.0.113.7", 50000)) as cl:
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
    app_module.get_duckrun_conn()           # the studio's own connection (opened at its first use: not what is measured here)
    t = time.perf_counter()
    r = cl.post("/api/sql/execute", json={"query": "SELECT 6 * 7 AS answer", "warehouse_id": "wh_starter"})
    took = time.perf_counter() - t
    body = r.json() if r.status_code == 200 else {}
    check("the first query answers", r.status_code == 200 and body.get("success") and body.get("rows") == [{"answer": 42}], (r.status_code, r.text[:300]))
    check(f"...without waiting for Ray ({took:.2f} s)", took < 12, took)
    check("...in-process", not str(body.get("executed_by", "")).startswith("ray-worker"), body.get("executed_by"))
    r = cl.post("/api/sql/execute", json={"query": "CREATE TABLE warehouse.dbo.people AS SELECT 1 AS id", "warehouse_id": "wh_starter"})
    check("a table is created", r.status_code == 200 and r.json().get("success"), r.text[:300])
    r = cl.post("/api/sql/execute", json={"query": "SELECT id FROM people", "warehouse_id": "wh_etl_batch"}).json()   # no Ray pool
    check("an unqualified name resolves in-process too (catalog's dbo)", r.get("success") and r.get("rows") == [{"id": 1}]
          and not str(r.get("executed_by", "")).startswith("ray-worker"), (r.get("executed_by"), r.get("error"), r.get("rows")))
    check("the pool comes up on its own", wait_until(lambda: M.use_pool("wh_starter", 1)))
    r = cl.post("/api/sql/execute", json={"query": "SELECT 6 * 7 AS answer", "warehouse_id": "wh_starter"})
    body = r.json() if r.status_code == 200 else {}
    check("a later query runs on a Ray actor", str(body.get("executed_by", "")).startswith("ray-worker") and body.get("rows") == [{"answer": 42}],
          (body.get("executed_by"), body.get("rows")))

    print("a table made outside the editor after the actors started (a pipeline's first load)")
    import pyarrow as pa
    from deltalake import write_deltalake
    from web import table_changes
    write_deltalake(os.path.join(WH, "dbo", "late_table"), pa.table({"id": [7]}))
    table_changes.mark()
    answers = []
    for _ in range(4):                      # round robin: every actor of the pool answers once at least
        r = cl.post("/api/sql/execute", json={"query": "SELECT id FROM warehouse.dbo.late_table", "warehouse_id": "wh_starter",
                                              "use_cache": False})     # the ENGINE must answer, not the SQL editor's result cache
        answers.append(r.json() if r.status_code == 200 else {"status": r.status_code})
    check("every answer finds the new table", all(a.get("success") and a.get("rows") == [{"id": 7}] for a in answers),
          [(a.get("executed_by"), a.get("error")) for a in answers])
    check("...from the Ray actors themselves (they refreshed, no fallback)", all(str(a.get("executed_by", "")).startswith("ray-worker") for a in answers),
          [a.get("executed_by") for a in answers])

print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
os._exit(1 if FAIL else 0)              # Ray's atexit would decide the exit code otherwise
