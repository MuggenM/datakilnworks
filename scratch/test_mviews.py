#!/usr/bin/env python3
"""Self-refreshing views (design docs/superpowers/specs/2026-12-28-materialized-views-design.md): the parser and the store, the refresh
as the owner (the sources' rules follow the result), the SQL statements and the managed job, the routes. Throwaway WAREHOUSE_DIR, real
Delta tables, TestClient.
    CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh mviews"""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="mviews_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata", "sales"):
    os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake, DeltaTable

ORDERS = f"{WH}/sales/orders"
write_deltalake(ORDERS, pa.table({
    "id": pa.array([1, 2, 3, 4], pa.int64()),
    "region": pa.array(["EU", "EU", "US", "US"]),
    "amount": pa.array([10, 20, 30, 40], pa.int64()),
    "email": pa.array(["a@x", "b@x", "c@x", "d@x"]),
}))

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def raises(cls, fn, *a, **k):
    try:
        fn(*a, **k)
        return False, None
    except cls as e:
        return True, str(e)
    except Exception as e:
        return False, repr(e)


def section1():
    from web import mviews as mv
    print("1. parser, store, schedules")
    p = mv.parse("CREATE MATERIALIZED VIEW warehouse.sales.by_region AS SELECT region, sum(amount) AS total FROM warehouse.sales.orders GROUP BY region")
    check("a plain CREATE is parsed", p and p["action"] == "create" and p["name"] == ["warehouse", "sales", "by_region"]
          and p["refresh"] == {"mode": "on_change", "value": ""} and not p["replace"] and p["query"].startswith("SELECT region"), p)
    p = mv.parse("create or replace materialized view sales.v refresh every '15 minutes' as select 1 as x")
    check("OR REPLACE, lower case, two-part name and EVERY", p and p["replace"] and p["name"] == ["sales", "v"]
          and p["refresh"] == {"mode": "every", "value": "15 minutes"}, p)
    p = mv.parse("CREATE MATERIALIZED VIEW IF NOT EXISTS warehouse.sales.v REFRESH CRON '0 * * * *' AS SELECT 1 AS x")
    check("IF NOT EXISTS and CRON", p and p["if_not_exists"] and p["refresh"] == {"mode": "cron", "value": "0 * * * *"}, p)
    p = mv.parse("-- a comment\nCREATE MATERIALIZED VIEW warehouse.sales.v REFRESH ON CHANGE AS\n  SELECT id FROM warehouse.sales.orders")
    check("a comment before and ON CHANGE", p and p["refresh"]["mode"] == "on_change" and p["query"].strip().startswith("SELECT id"), p)
    check("REFRESH MATERIALIZED VIEW", (mv.parse("REFRESH MATERIALIZED VIEW warehouse.sales.v") or {}).get("action") == "refresh")
    d = mv.parse("DROP MATERIALIZED VIEW IF EXISTS warehouse.sales.v")
    check("DROP MATERIALIZED VIEW IF EXISTS", d and d["action"] == "drop" and d["if_exists"], d)
    check("ALTER ... PAUSE / RESUME", (mv.parse("ALTER MATERIALIZED VIEW warehouse.sales.v PAUSE") or {}).get("action") == "pause"
          and (mv.parse("alter materialized view warehouse.sales.v resume") or {}).get("action") == "resume")
    check("other statements are not ours", mv.parse("SELECT 1") is None and mv.parse("CREATE VIEW v AS SELECT 1") is None
          and mv.parse("CREATE TABLE warehouse.sales.t AS SELECT 1") is None)
    ok, msg = raises(mv.MviewError, mv.parse, "CREATE MATERIALIZED VIEW warehouse.sales.v REFRESH EVERY '7 minutes' AS SELECT 1 AS x")
    check("an interval that is no exact cron is refused, naming the allowed ones", ok and "15 minutes" in (msg or "") and "REFRESH CRON" in (msg or ""), msg)
    ok, msg = raises(mv.MviewError, mv.parse, "CREATE MATERIALIZED VIEW warehouse.sales.v REFRESH CRON '* * * * *' AS SELECT 1 AS x")
    check("a cron more often than every 5 minutes is refused", ok, msg)
    ok, msg = raises(mv.MviewError, mv.parse, "CREATE MATERIALIZED VIEW warehouse.sales.v AS INSERT INTO warehouse.sales.orders VALUES (9, 'EU', 1, 'x')")
    check("a query that writes is refused", ok, msg)
    ok, msg = raises(mv.MviewError, mv.parse, "CREATE MATERIALIZED VIEW warehouse.sales.v AS SELECT 1; SELECT 2")
    check("two statements are refused", ok, msg)
    ok, msg = raises(mv.MviewError, mv.parse, "CREATE MATERIALIZED VIEW v AS SELECT 1 AS x")
    check("a one-part name is refused", ok, msg)
    check("schedule_cron", mv.schedule_cron({"mode": "every", "value": "15 minutes"}) == "*/15 * * * *"
          and mv.schedule_cron({"mode": "every", "value": "2 hours"}) == "0 */2 * * *"
          and mv.schedule_cron({"mode": "every", "value": "1 day"}) == "0 0 * * *"
          and mv.schedule_cron({"mode": "cron", "value": "0 6 * * *"}) == "0 6 * * *"
          and mv.schedule_cron({"mode": "on_change", "value": ""}) is None)
    mv.init_db()
    v = {"id": "mv_000000000001", "catalog": "warehouse", "schema": "sales", "name": "by_region", "query": "SELECT 1 AS x",
         "owner": "admin", "refresh": {"mode": "on_change", "value": ""}, "paused": False, "state": "new", "last_refresh_at": None,
         "rows": None, "sources": ["warehouse.sales.orders"]}
    mv.save(v)
    got = mv.get("warehouse", "sales", "by_region")
    check("the store keeps a view", got and got["id"] == v["id"] and got["refresh"] == v["refresh"] and got["sources"] == v["sources"], got)
    check("is_view ignores case", mv.is_view("Warehouse", "SALES", "By_Region") and not mv.is_view("warehouse", "sales", "orders"))
    mv.record_refresh(v["id"], "ok", 2, "", "")
    check("refreshes are kept", [r["status"] for r in mv.refreshes(v["id"])] == ["ok"], mv.refreshes(v["id"]))
    mv.delete(v["id"])
    check("delete removes it and its refreshes", mv.get("warehouse", "sales", "by_region") is None and mv.refreshes(v["id"]) == [])


def main():
    section1()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("the test ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
