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


def read_as(user, sql):
    """Rows of `sql` as `user` reads it (governed, a fresh connection)."""
    import duckrun
    from web.governance import gateway
    from web.warehouses import sync_catalogs_with_duckrun
    con = duckrun.connect(WH, read_only=True)
    try:
        sync_catalogs_with_duckrun(con)
        gateway.ensure_masks(con)
        g = gateway.govern_sql(sql, user, client="sql_editor", con=con.con.cursor() if hasattr(con, "con") else con.cursor())
        if g.blocked:
            return ("blocked", g.blocked)
        return con.sql(g.sql).fetchall()
    finally:
        try:
            con.close()
        except Exception:
            pass


def make_view(name, query, owner, refresh=None):
    from web import mviews as mv
    v = {"id": mv.new_id(), "catalog": "warehouse", "schema": "sales", "name": name, "query": query, "owner": owner,
         "refresh": refresh or {"mode": "on_change", "value": ""}, "paused": False, "state": "new",
         "sources": mv.sources_of(query, "warehouse")}
    mv.save(v)
    return v["id"]


def section2():
    import shutil, sqlite3, threading
    from web import mviews as mv, auth
    from web.governance import tags, row_filters, store
    print("2. the refresh")
    for key in ("pii", "regional"):
        try:
            tags.create_definition(key, key)
        except ValueError:
            pass
    tags.set_tag(catalog="warehouse", schema_name="sales", table_name="orders", column_name="email", tag_key="pii", tag_value="email")
    tags.set_tag(catalog="warehouse", schema_name="sales", table_name="orders", tag_key="regional", tag_value="")
    row_filters.create_row_policy({"name": "By region", "tag_key": "regional", "filter_column": "region", "filter_mode": "attribute",
                                   "attribute_key": "region", "except_roles": ["admin"]}, "admin")
    for u, region in (("rita", "EU"), ("uwe", "US"), ("olga", "EU")):
        auth.create_user(u, "userpass1234", u.title(), role="user")
        row_filters.set_attribute_values("user", u, "region", [region], "admin")
    admin, rita, uwe, olga = (auth.get_user_by_username(u) for u in ("admin", "rita", "uwe", "olga"))

    q = "SELECT id, region, amount, email FROM warehouse.sales.orders"
    v1 = make_view("v1", q, "admin")
    r = mv.refresh(v1)
    check("a refresh by an admin owner writes every row", r["ok"] and r["rows"] == 4 and mv.get_by_id(v1)["state"] == "ok", r)
    ver = DeltaTable(f"{WH}/sales/v1").version()
    mv.refresh(v1)
    check("each refresh is one new Delta version", DeltaTable(f"{WH}/sales/v1").version() == ver + 1)
    eff = tags.effective_tags("warehouse", "sales", "v1", ["email"]).get("email", {})
    check("a source column's tag reaches the view's column", eff.get("pii", {}).get("value") == "email", eff)
    check("the source's table tag reaches the view", "regional" in tags.effective_table_tags("warehouse", "sales", "v1"))
    rows = read_as(uwe, "SELECT region FROM warehouse.sales.v1")
    check("a reader under a row filter sees only their rows of the view", sorted(x[0] for x in rows) == ["US", "US"], rows)

    v2 = make_view("v2", q, "rita")
    r = mv.refresh(v2)
    check("a filtered owner writes only the rows they may read", r["ok"] and r["rows"] == 2, r)
    rows = read_as(uwe, "SELECT * FROM warehouse.sales.v2")
    check("...and a reader under another filter value sees none of them", rows == [], rows)
    rows = read_as(admin, "SELECT region FROM warehouse.sales.v2")
    check("...the view holds no more than its owner may read", sorted(x[0] for x in rows) == ["EU", "EU"], rows)

    v3 = make_view("v3", q, "olga")
    check("a refresh as a plain user owner works", mv.refresh(v3)["ok"])
    auth.update_user(olga["id"], is_active=False)
    r = mv.refresh(v3)
    st = mv.get_by_id(v3)
    check("an inactive owner: the refresh fails with the reason", not r["ok"] and st["state"] == "failed"
          and "the owner's account is not active" in st["message"], st)
    check("...and the view is emptied", DeltaTable(f"{WH}/sales/v3").to_pyarrow_table().num_rows == 0)
    ok, _ = raises(Exception, lambda: DeltaTable(f"{WH}/sales/v3", version=0).to_pyarrow_table())
    check("...and its old versions cannot be read any more", ok)

    write_deltalake(f"{WH}/sales/temp", pa.table({"a": pa.array([1, 2], pa.int64())}))
    v4 = make_view("v4", "SELECT a FROM warehouse.sales.temp", "admin")
    check("a view over a second table refreshes", mv.refresh(v4)["rows"] == 2)
    shutil.rmtree(f"{WH}/sales/temp")
    r = mv.refresh(v4)
    check("a dropped source: the refresh fails and the view is emptied", not r["ok"]
          and DeltaTable(f"{WH}/sales/v4").to_pyarrow_table().num_rows == 0, r)

    write_deltalake(f"{WH}/sales/shaky", pa.table({"qty": pa.array([5], pa.int64())}))
    v5 = make_view("v5", "SELECT qty FROM warehouse.sales.shaky", "admin")
    mv.refresh(v5)
    write_deltalake(f"{WH}/sales/shaky", pa.table({"other": pa.array([1], pa.int64())}), mode="overwrite", schema_mode="overwrite")
    r = mv.refresh(v5)
    check("a query that fails for another reason keeps the last result", not r["ok"] and mv.get_by_id(v5)["state"] == "failed"
          and DeltaTable(f"{WH}/sales/v5").to_pyarrow_table().num_rows == 1, r)

    gate, inside = threading.Event(), threading.Event()
    real = mv._read_result

    def slow(*a, **k):
        inside.set()
        gate.wait(30)
        return real(*a, **k)
    mv._read_result = slow
    t = threading.Thread(target=mv.refresh, args=(v1,))
    t.start()
    inside.wait(30)
    ok, msg = raises(mv.MviewConflict, mv.refresh, v1)
    gate.set()
    t.join(60)
    mv._read_result = real
    check("a second refresh while one runs is refused", ok, msg)

    h = sqlite3.connect(f"{WH}/.metadata/history.db")
    hist = h.execute("SELECT user, client FROM query_history WHERE client = 'MATERIALIZED_VIEW'").fetchall()
    check("each refresh is in the query history as the owner", ("rita", "MATERIALIZED_VIEW") in hist and ("admin", "MATERIALIZED_VIEW") in hist, hist[:5])
    lg = sqlite3.connect(f"{WH}/.metadata/lineage.db")
    e = lg.execute("SELECT recorded_by FROM lineage_edges WHERE target_id LIKE '%sales.v2%' AND source_id LIKE '%sales.orders%'").fetchall()
    check("a lineage link source -> view is recorded by the owner", e and e[0][0] == "rita", e)
    c = store.get_db()
    a = c.execute("SELECT detail FROM governance_audit WHERE action = 'MVIEW_REFRESH_REFUSED'").fetchall()
    check("a refused refresh is audited, without the query", a and not any("SELECT" in x[0] for x in a), a)


def main():
    section1()
    section2()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("the test ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
