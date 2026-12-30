"""A dropped table, a deleted self-refreshing view and a dropped schema are no longer listed in information_schema.

Regression run on the VPS (2026-12-30): after DROP TABLE, after deleting a self-refreshing view and after DROP SCHEMA, the shared
connection kept their views, so information_schema.tables (which the SQL copilot and Ask Data read for catalogue questions) still
listed them until the next studio restart, and a query on the deleted view failed with a Delta 'path does not exist' error."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="droppedunlisted_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"):
    os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from fastapi.testclient import TestClient  # noqa: E402
from web import auth  # noqa: E402
import web.app as app_module  # noqa: E402

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
C = TestClient(app_module.app, client=("203.0.113.7", 50000))
C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))


def sql(q):
    r = C.post("/api/sql/execute", json={"query": q})
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    ok = r.status_code == 200 and d.get("success") is not False and not d.get("error")
    return ok, d


def listed(schema="tmp"):
    ok, d = sql(f"SELECT table_name FROM information_schema.tables WHERE table_catalog = 'warehouse' AND table_schema = '{schema}' ORDER BY 1")
    return [r["table_name"] for r in (d.get("rows") or [])]


def schemas():
    ok, d = sql("SELECT schema_name FROM information_schema.schemata WHERE catalog_name = 'warehouse'")
    return [r["schema_name"] for r in (d.get("rows") or [])]


try:
    for q in ("CREATE SCHEMA warehouse.tmp",
              "CREATE TABLE warehouse.tmp.people AS SELECT * FROM (VALUES (1, 'Ann', 'EU'), (2, 'Bo', 'US')) AS v(id, name, region)",
              "CREATE TABLE warehouse.tmp.gone AS SELECT 1 AS x",
              "CREATE MATERIALIZED VIEW warehouse.tmp.people_eu AS SELECT id, name FROM warehouse.tmp.people WHERE region = 'EU'"):
        ok, d = sql(q)
        check(f"runs: {q[:70]}", ok, d)
    check("all three are listed", listed() == ["gone", "people", "people_eu"], listed())

    ok, d = sql("DROP TABLE warehouse.tmp.gone")
    check("DROP TABLE runs", ok, d)
    check("...and the dropped table is no longer listed", "gone" not in listed(), listed())

    r = C.post("/api/mviews/warehouse/tmp/people_eu/drop")
    check("deleting the self-refreshing view (its Delete view button) works", r.status_code == 200, (r.status_code, r.text[:200]))
    check("...and the view is no longer listed", "people_eu" not in listed(), listed())
    ok, d = sql("SELECT * FROM warehouse.tmp.people_eu")
    check("...a query on it says it does not exist (not a Delta path error)", not ok and "does not exist" in str(d.get("error")).lower()
          and "path does not exist" not in str(d.get("error")).lower(), d.get("error"))

    ok, d = sql("DROP MATERIALIZED VIEW IF EXISTS warehouse.tmp.people_eu")
    ok, d = sql("CREATE MATERIALIZED VIEW warehouse.tmp.people_eu2 AS SELECT id FROM warehouse.tmp.people")
    ok2, d2 = sql("DROP MATERIALIZED VIEW warehouse.tmp.people_eu2")
    check("DROP MATERIALIZED VIEW in SQL: the view is no longer listed", ok and ok2 and "people_eu2" not in listed(), (d2, listed()))

    ok, d = sql("DROP TABLE warehouse.tmp.people")
    check("the last table is dropped", ok and listed() == [], (d, listed()))
    ok, d = sql("DROP SCHEMA warehouse.tmp")
    check("DROP SCHEMA runs", ok, d)
    check("...and the schema is no longer listed", "tmp" not in schemas(), schemas())
    ok, d = sql("CREATE SCHEMA warehouse.tmp")
    ok2, d2 = sql("CREATE TABLE warehouse.tmp.people AS SELECT 7 AS id")
    ok3, d3 = sql("SELECT id FROM warehouse.tmp.people")
    check("the same names can be made again and read", ok and ok2 and ok3 and (d3.get("rows") or [{}])[0].get("id") == 7, (d, d2, d3))
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
