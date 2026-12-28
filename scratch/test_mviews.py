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
    d3 = DeltaTable(f"{WH}/sales/v3")
    check("...and its old versions cannot be read any more (a new log: only the empty version)", len(d3.history()) == 1
          and DeltaTable(f"{WH}/sales/v3", version=0).to_pyarrow_table().num_rows == 0, d3.history())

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


def section3():
    import time
    from fastapi.testclient import TestClient
    from web import auth, mviews as mv, workflow, autoloader, groups, app_forms as af
    import web.app as app_module
    print("3. SQL statements, the managed job, write guards")
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    auth.create_user("pete", "userpass1234", "Pete", role="power_user")

    def client(u):
        C = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
        C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(u)))
        return C
    A, P, U = client("admin"), client("pete"), client("uwe")

    def sql(C, q):
        r = C.post("/api/sql/execute", json={"query": q})
        try:
            return r.json()
        except Exception:
            return {"status": r.status_code, "text": r.text}

    def err(r):
        return str(r.get("error") or r.get("detail") or r.get("text") or "")

    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mv1 AS SELECT region, sum(amount) AS total FROM warehouse.sales.orders GROUP BY region")
    v = mv.get("warehouse", "sales", "mv1")
    check("CREATE in the editor makes the view and says how many rows it holds", r.get("success") and v and "2 rows" in (r.get("message") or ""), r)
    check("...its table is readable", DeltaTable(f"{WH}/sales/mv1").to_pyarrow_table().num_rows == 2)
    job = workflow.get_job(f"mview_{v['id']}") if v else None
    check("...a managed job refreshes it when the source changes", job and job.get("managed_by") == "mview"
          and {"type": "table", "table": "warehouse.sales.orders"} in (job.get("triggers") or []), job)
    check("...and the jobs API may not delete that job", A.delete(f"/api/jobs/mview_{v['id']}").status_code == 409)
    r = sql(A, "CREATE MATERIALIZED VIEW IF NOT EXISTS warehouse.sales.mv1 AS SELECT 1 AS x")
    check("IF NOT EXISTS on an existing view changes nothing", r.get("success") and mv.get("warehouse", "sales", "mv1")["query"] == v["query"], r)
    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mv1 AS SELECT 1 AS x")
    check("CREATE of an existing view is refused", not r.get("success") and "OR REPLACE" in err(r), r)
    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.orders AS SELECT 1 AS x")
    check("a view cannot take the name of an existing table", not r.get("success") and "orders" in err(r), r)

    r = sql(P, "CREATE OR REPLACE MATERIALIZED VIEW warehouse.sales.mv1 REFRESH EVERY '1 hour' AS SELECT region FROM warehouse.sales.orders")
    v1 = mv.get("warehouse", "sales", "mv1")
    check("OR REPLACE by another user makes them the owner", r.get("success") and v1["owner"] == "pete" and v1["id"] == v["id"], (r, v1))
    d1 = DeltaTable(f"{WH}/sales/mv1")
    check("...and the previous owner's versions are gone (a new log: only the new owner's result)", len(d1.history()) == 1
          and DeltaTable(f"{WH}/sales/mv1", version=0).to_pyarrow_table().equals(d1.to_pyarrow_table()), d1.history())
    job = workflow.get_job(f"mview_{v['id']}")
    check("...the job now runs on the schedule", job and job.get("schedule_cron") == "0 * * * *" and not job.get("triggers"), job)

    check("a catalog for the rights check", A.post("/api/catalogs", json={"name": "Fin", "id": "fin"}).status_code == 200)
    r = sql(U, "CREATE MATERIALIZED VIEW fin.dbo.mine AS SELECT 1 AS x")
    check("a user who may not write the target schema is refused", not r.get("success"), r)
    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mvx AS SELECT * FROM lake.dbo.t")
    check("ON CHANGE over a table outside the local catalogs is refused with the hint", not r.get("success") and "REFRESH EVERY" in err(r), r)
    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mvself AS SELECT * FROM warehouse.sales.mvself")
    check("a view that reads itself is refused", not r.get("success") and "itself" in err(r), r)
    check("a view over a view is fine", sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mva AS SELECT id, region FROM warehouse.sales.orders").get("success")
          and sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mvb AS SELECT id FROM warehouse.sales.mva").get("success"))
    r = sql(A, "CREATE OR REPLACE MATERIALIZED VIEW warehouse.sales.mva AS SELECT id, 'x' AS region FROM warehouse.sales.mvb")
    check("...but not one that reads itself through another view", not r.get("success") and "itself" in err(r), r)

    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.totals AS SELECT sum(amount) AS total FROM warehouse.sales.orders")
    want = "Readers under the row filter 'By region' will see no rows: the view leaves out the column 'region'."
    check("leaving out a row filter's column warns the owner", r.get("success") and want in (r.get("warnings") or []), r)

    r = sql(U, "REFRESH MATERIALIZED VIEW warehouse.sales.mva")
    check("a reader may not refresh a view", not r.get("success") and "may not" in err(r), r)
    check("the owner may", sql(A, "REFRESH MATERIALIZED VIEW warehouse.sales.mva").get("success"))
    va = mv.get("warehouse", "sales", "mva")
    mv._RUNNING.add(va["id"])
    r = sql(A, "REFRESH MATERIALIZED VIEW warehouse.sales.mva")
    mv._RUNNING.discard(va["id"])
    check("a refresh while one runs is refused", not r.get("success") and "already" in err(r), r)
    sql(A, "ALTER MATERIALIZED VIEW warehouse.sales.mva PAUSE")
    check("PAUSE switches its job off", workflow.get_job(f"mview_{va['id']}").get("enabled") is False and mv.get_by_id(va["id"])["paused"])
    sql(A, "ALTER MATERIALIZED VIEW warehouse.sales.mva RESUME")
    check("RESUME switches it on again", workflow.get_job(f"mview_{va['id']}").get("enabled") is True and not mv.get_by_id(va["id"])["paused"])

    for stmt in ("INSERT INTO warehouse.sales.mva VALUES (9, 'EU')", "DELETE FROM warehouse.sales.mva", "DROP TABLE warehouse.sales.mva",
                 "CREATE OR REPLACE TABLE warehouse.sales.mva AS SELECT 1 AS id"):
        r = sql(A, stmt)
        check(f"an admin's {stmt.split()[0]} on a view's table is refused", not r.get("success") and "self-refreshing view" in err(r), r)
    ok, msg = raises(autoloader.TargetError, autoloader.resolve_target, "warehouse", "sales", "mva")
    check("an ingestion pipeline or stream cannot target a view", ok and "self-refreshing view" in (msg or ""), msg)
    ok, msg = raises(af.FormError, af.table_schema, "warehouse.sales.mva")
    check("an app form cannot target a view", ok and "self-refreshing view" in (msg or ""), msg)

    vb = mv.get("warehouse", "sales", "mvb")
    uwe = auth.get_user_by_username("uwe")
    groups.grant("table", "warehouse.sales.mvb", f"user:{uwe['id']}", "SELECT", "admin")
    r = sql(A, "DROP MATERIALIZED VIEW warehouse.sales.mvb")
    check("DROP MATERIALIZED VIEW removes the view, its table, its job and its grants", r.get("success")
          and mv.get("warehouse", "sales", "mvb") is None and not os.path.exists(f"{WH}/sales/mvb")
          and workflow.get_job(f"mview_{vb['id']}") is None and not groups.list_grants("table", "warehouse.sales.mvb"), r)
    check("DROP ... IF EXISTS of a missing view is fine", sql(A, "DROP MATERIALIZED VIEW IF EXISTS warehouse.sales.mvb").get("success"))
    sql(A, "CREATE SCHEMA warehouse.lonely")
    r = sql(A, "CREATE MATERIALIZED VIEW warehouse.lonely.v AS SELECT 1 AS x")
    check("a view without sources is made", r.get("success"), r)
    r = sql(A, "DROP SCHEMA warehouse.lonely")
    check("DROP SCHEMA of a schema holding a view is refused", not r.get("success") and os.path.isdir(f"{WH}/lonely/v"), r)

    write_deltalake(f"{WH}/sales/trig", pa.table({"a": pa.array([1], pa.int64())}))
    sql(A, "CREATE MATERIALIZED VIEW warehouse.sales.mvt AS SELECT a FROM warehouse.sales.trig")
    workflow.check_table_triggers()
    write_deltalake(f"{WH}/sales/trig", pa.table({"a": pa.array([2, 3], pa.int64())}), mode="append")
    fired = workflow.check_table_triggers()
    deadline, n = time.time() + 90, 0
    while time.time() < deadline:
        n = DeltaTable(f"{WH}/sales/mvt").to_pyarrow_table().num_rows
        if n == 3:
            break
        time.sleep(1)
    check("a change of the source refreshes the view", n == 3, (fired, n))


def section4():
    import json as _json
    from fastapi.testclient import TestClient
    from web import auth, mviews as mv, workflow
    import web.app as app_module
    print("4. routes and the catalog tree")

    def client(u):
        C = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
        C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(u)))
        return C
    A, U = client("admin"), client("uwe")
    r = U.get("/api/mviews/warehouse/sales/mva")
    body = r.json() if r.status_code == 200 else {}
    check("a reader gets the view's state", r.status_code == 200 and body.get("state") in ("ok", "new") and body.get("rows") is not None
          and body.get("refresh", {}).get("mode") == "on_change" and body.get("can_manage") is False, (r.status_code, body))
    check("...but not its query, sources or errors", not ({"query", "sources", "refreshes", "message"} & set(body))
          and "sales.orders" not in r.text and "SELECT" not in r.text, body)
    r = A.get("/api/mviews/warehouse/sales/mva")
    body = r.json()
    check("a manager also gets the query, the sources and the refreshes", body.get("can_manage") is True and "SELECT" in body.get("query", "")
          and body.get("sources") == ["warehouse.sales.orders"] and body.get("refreshes") and "status" in body["refreshes"][0], body)
    A.post("/api/sql/execute", json={"query": "CREATE MATERIALIZED VIEW fin.dbo.fv AS SELECT 1 AS x"})
    check("someone who may not read the view gets 404", U.get("/api/mviews/fin/dbo/fv").status_code == 404)
    check("an unknown view is 404", A.get("/api/mviews/warehouse/sales/nope").status_code == 404)
    check("a reader may not refresh it", U.post("/api/mviews/warehouse/sales/mva/refresh").status_code == 403)
    r = A.post("/api/mviews/warehouse/sales/mva/refresh")
    check("the owner refreshes it", r.status_code == 200 and r.json().get("ok") and r.json().get("rows") == 4, r.text[:200])
    check("pause and resume", A.post("/api/mviews/warehouse/sales/mva/pause").json().get("paused") is True
          and A.post("/api/mviews/warehouse/sales/mva/resume").json().get("paused") is False)
    A.post("/api/sql/execute", json={"query": "CREATE MATERIALIZED VIEW warehouse.sales.gone AS SELECT 1 AS x"})
    gone = mv.get("warehouse", "sales", "gone")
    check("a reader may not delete a view", gone and U.post("/api/mviews/warehouse/sales/gone/drop").status_code == 403
          and mv.get("warehouse", "sales", "gone"))
    r = A.post("/api/mviews/warehouse/sales/gone/drop")
    check("Delete view removes the view, its table and its job", r.status_code == 200 and r.json().get("dropped") is True
          and mv.get("warehouse", "sales", "gone") is None and not os.path.exists(f"{WH}/sales/gone")
          and workflow.get_job(mv.job_id_for(gone["id"])) is None, r.text[:200])
    check("deleting it twice is 404", A.post("/api/mviews/warehouse/sales/gone/drop").status_code == 404)
    cats = A.get("/api/catalogs").json()
    cats = cats.get("catalogs", cats) if isinstance(cats, dict) else cats
    tables = {t["name"]: t for c in cats if c.get("id") == "warehouse" for sch in c.get("schemas", []) if sch["name"] == "sales"
              for t in sch.get("tables", [])}
    check("the catalog tree marks a view", tables.get("mva", {}).get("materialized") is True
          and not tables.get("orders", {}).get("materialized"), {k: v.get("materialized") for k, v in tables.items()})


def section5():
    import shutil, time
    from fastapi.testclient import TestClient
    from web import auth, mviews as mv
    from web.governance import tags
    import web.app as app_module
    print("5. the review's findings")

    def client(u):
        C = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
        C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(u)))
        return C
    A = client("admin")

    def sql(q):
        r = A.post("/api/sql/execute", json={"query": q})
        try:
            return r.json()
        except Exception:
            return {"status": r.status_code, "text": r.text}

    def err(r):
        return str(r.get("error") or r.get("detail") or r.get("text") or "")

    def col_tags(view, col):
        return tags.effective_tags("warehouse", "sales", view, [col]).get(col, {})

    print(" C1: tags that could not follow")
    r = sql("CREATE MATERIALIZED VIEW warehouse.sales.u1 AS SELECT email AS e FROM warehouse.sales.orders UNION ALL SELECT email FROM warehouse.sales.orders")
    check("a UNION over a source with tagged columns is refused", not r.get("success") and "UNION" in err(r)
          and mv.get("warehouse", "sales", "u1") is None, r)
    for q in (f"SELECT * FROM delta_scan('{WH}/sales/orders')", f"SELECT * FROM read_parquet('{WH}/sales/orders/*.parquet')",
              "SELECT * FROM table_changes('warehouse.sales.orders', 0)"):
        r = sql(f"CREATE MATERIALIZED VIEW warehouse.sales.f1 AS {q}")
        check(f"a file scan or table function is refused: {q.split('FROM ')[1][:14]}", not r.get("success") and "by name" in err(r), r)
    r = sql("CREATE MATERIALIZED VIEW warehouse.sales.n1 AS SELECT id FROM sales.orders")
    check("a table not named in full is refused", not r.get("success") and "catalog.schema.table" in err(r), r)
    r = sql("CREATE MATERIALIZED VIEW warehouse.sales.agg AS SELECT count(*) AS n, max(email) AS m FROM warehouse.sales.orders")
    check("an aggregate keeps the tag of the column it reads", r.get("success") and col_tags("agg", "m").get("pii", {}).get("value") == "email", r)
    r = sql("CREATE MATERIALIZED VIEW warehouse.sales.nest AS SELECT x.e FROM (SELECT email AS e FROM warehouse.sales.orders) x")
    check("a column read through a subquery keeps its tag", r.get("success") and "pii" in col_tags("nest", "e"), r)

    print(" I1: tags before rows")
    seen, real = {}, mv._write

    def spy(view, table):
        seen.setdefault("tags", col_tags(view["name"], "email"))
        return real(view, table)
    mv._write = spy
    sql("CREATE MATERIALIZED VIEW warehouse.sales.early AS SELECT id, email FROM warehouse.sales.orders")
    mv._write = real
    check("a view's tags are set before its rows are written", "pii" in seen.get("tags", {}), seen)

    print(" I3: other writers")
    for q in ("RESTORE TABLE warehouse.sales.mva TO VERSION AS OF 0",
              "CREATE OR REPLACE TABLE warehouse.sales.mva SHALLOW CLONE warehouse.sales.orders",
              "USE warehouse.sales; INSERT INTO mva VALUES (9, 'EU')",
              "INSERT INTO warehouse.sales.mva BY NAME garbage ((("):
        r = sql(q)
        check(f"refused: {q[:40]}", not r.get("success") and "self-refreshing view" in err(r), r)
    r = sql("INSERT INTO warehouse.sales.orders SELECT * FROM warehouse.sales.orders LIMIT 0;\n\n-- SELECT * FROM warehouse.sales.mva")
    check("a write to another table passes when a comment after it names a view (hand test N71)", r.get("success"), r)
    try:
        mv.guard_unreadable("-- INSERT INTO warehouse.sales.mva\nGARBAGE (((")
        ok = True
    except mv.MviewRefused:
        ok = False
    check("a view named only in a comment does not refuse an unreadable statement", ok)
    r = A.post("/api/table/sales/mva/restore", json={"target_version": 0, "catalog": "warehouse"})
    check("the Restore button is refused", r.status_code == 403 and "self-refreshing view" in r.text, (r.status_code, r.text[:200]))
    r = A.delete("/api/table/sales/mva?catalog=warehouse")
    check("the Drop Table button is refused and the table stays", r.status_code == 403 and os.path.isdir(f"{WH}/sales/mva/_delta_log"),
          (r.status_code, r.text[:200]))

    print(" I4: changes no trigger sees")
    write_deltalake(f"{WH}/sales/temp2", pa.table({"a": pa.array([1, 2], pa.int64())}))
    w1 = make_view("w1", "SELECT a FROM warehouse.sales.temp2", "admin")
    mv.refresh(w1)
    mv.watch_tick()
    shutil.rmtree(f"{WH}/sales/temp2")
    mv.watch_tick()
    check("a dropped source empties the view without a refresh by hand", DeltaTable(f"{WH}/sales/w1").to_pyarrow_table().num_rows == 0
          and mv.get_by_id(w1)["state"] == "failed")
    ver = DeltaTable(f"{WH}/sales/w1").version()
    mv.watch_tick()
    check("...and is not written again at every look", DeltaTable(f"{WH}/sales/w1").version() == ver)
    auth.create_user("ola", "userpass1234", "Ola", role="user")
    w2 = make_view("w2", "SELECT id FROM warehouse.sales.orders", "ola")
    mv.refresh(w2)
    mv.watch_tick()
    auth.update_user(auth.get_user_by_username("ola")["id"], is_active=False)
    mv.watch_tick()
    check("a deactivated owner empties the view", DeltaTable(f"{WH}/sales/w2").to_pyarrow_table().num_rows == 0)
    w3 = make_view("w3", "SELECT id, amount FROM warehouse.sales.orders", "admin")
    mv.refresh(w3)
    mv.watch_tick()
    try:
        tags.create_definition("money", "money")
    except ValueError:
        pass
    tags.set_tag(catalog="warehouse", schema_name="sales", table_name="orders", column_name="amount", tag_key="money", tag_value="eur")
    mv.watch_tick()
    check("a new tag on a source column reaches the view", "money" in col_tags("w3", "amount"), col_tags("w3", "amount"))

    print(" I5: one change at a time")
    va = mv.get("warehouse", "sales", "mva")
    mv._RUNNING.add(va["id"])
    r1 = sql("DROP MATERIALIZED VIEW warehouse.sales.mva")
    r2 = sql("CREATE OR REPLACE MATERIALIZED VIEW warehouse.sales.mva AS SELECT id FROM warehouse.sales.orders")
    mv._RUNNING.discard(va["id"])
    check("DROP while a refresh runs is refused and changes nothing", not r1.get("success") and mv.get("warehouse", "sales", "mva"), r1)
    check("OR REPLACE while a refresh runs is refused and changes nothing", not r2.get("success")
          and mv.get("warehouse", "sales", "mva")["query"] == va["query"], r2)

    print(" I6: time limit")
    keep = mv.REFRESH_TIMEOUT
    mv.REFRESH_TIMEOUT = 2
    joins = ", ".join(f"warehouse.sales.orders t{i}" for i in range(16))
    slow = make_view("slow", f"SELECT sum(t0.id * t15.id) AS s FROM {joins}", "admin")
    t0 = time.time()
    r = mv.refresh(slow)
    mv.REFRESH_TIMEOUT = keep
    check("a refresh that runs too long is stopped", not r["ok"] and "ran out of time" in r["message"] and time.time() - t0 < 60, r)
    mv.set_state(slow, state="refreshing")
    mv.reset_stale()
    st = mv.get_by_id(slow)
    check("a refresh cut off by a restart is marked failed at the next start", st["state"] == "failed" and "restart" in st["message"], st)


def section6():
    import asyncio, sqlite3
    from deltalake import DeltaTable
    from fastapi.testclient import TestClient
    from web import auth, mviews as mv, workflow, dbt_governance, dbt_service, dbt_launch
    import web.app as app_module
    print("6. the follow-ups")
    admin = auth.get_user_by_username("admin")

    print(" 1: the history label follows the door")
    r = asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query="REFRESH MATERIALIZED VIEW warehouse.sales.mva"), admin,
                                          client="NOTEBOOK_SANDBOX"))
    h = sqlite3.connect(f"{WH}/.metadata/history.db")
    row = h.execute("SELECT client FROM query_history WHERE query_text = 'REFRESH MATERIALIZED VIEW warehouse.sales.mva' "
                    "ORDER BY executed_at DESC LIMIT 1").fetchone()
    h.close()
    check("a view statement from a sandboxed notebook is labelled NOTEBOOK_SANDBOX", r.get("success") and row == ("NOTEBOOK_SANDBOX",), (r, row))

    print(" 2: an emptied view keeps no history")
    auth.create_user("ema", "userpass1234", "Ema", role="user")
    e1 = make_view("e1", "SELECT id, amount FROM warehouse.sales.orders", "ema")
    mv.refresh(e1)
    mv.refresh(e1)
    auth.update_user(auth.get_user_by_username("ema")["id"], is_active=False)
    mv.refresh(e1)
    dt = DeltaTable(f"{WH}/sales/e1")
    hist = dt.history()
    check("an emptied view's log starts again: one commit, no rows, no counts of the old rows", len(hist) == 1 and dt.to_pyarrow_table().num_rows == 0
          and all(str((c.get("operationMetrics") or {}).get("num_output_rows", "0")) == "0" for c in hist), hist)
    check("...and keeps its columns", [f.name for f in dt.schema().fields] == ["id", "amount"])
    auth.create_user("oto", "userpass1234", "Oto", role="admin")
    rr = asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query="CREATE OR REPLACE MATERIALIZED VIEW warehouse.sales.e2 AS SELECT id FROM warehouse.sales.orders"), admin))
    asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query="REFRESH MATERIALIZED VIEW warehouse.sales.e2"), admin))
    asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query="CREATE OR REPLACE MATERIALIZED VIEW warehouse.sales.e2 AS SELECT id FROM warehouse.sales.orders"),
                                      auth.get_user_by_username("oto")))
    check("a view taken over by another owner keeps none of the earlier owner's commits", rr.get("success")
          and len(DeltaTable(f"{WH}/sales/e2").history()) == 1, DeltaTable(f"{WH}/sales/e2").history())

    print(" 3: system tables")
    r = asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query="CREATE MATERIALIZED VIEW warehouse.sales.sys AS SELECT * FROM warehouse.information_schema.tables"), admin))
    check("a view over information_schema is refused at once, with a clear reason", not r.get("success") and "lakehouse tables" in str(r.get("error")), r)

    print(" 4/5: a job run meeting a refresh")
    va = mv.get("warehouse", "sales", "mva")
    mv._RUNNING.add(va["id"])
    try:
        run = workflow.run_pipeline(mv.job_id_for(va["id"]), trigger="SCHEDULE")
    finally:
        mv._RUNNING.discard(va["id"])
    tasks = run.get("task_runs") or []
    check("a scheduled run while the view is refreshing is skipped, not failed", run.get("status") == "SUCCESS"
          and any(t.get("status") == "SKIPPED" for t in tasks), run)

    print(" 6: no store lookups on the hot path")
    mv.is_view("warehouse", "sales", "orders")
    calls, real = [], mv._conn

    def counting():
        calls.append(1)
        return real()
    mv._conn = counting
    try:
        for _ in range(50):
            mv.guard_write("warehouse", "sales", "orders")
        quiet = len(calls)
        nv = make_view("late", "SELECT id FROM warehouse.sales.orders", "admin")
        seen = mv.is_view("warehouse", "sales", "late")
    finally:
        mv._conn = real
    check("checking 50 writes opens the view store no more than once", quiet <= 1, quiet)
    check("...and a view saved meanwhile is seen at once", seen)
    mv.delete(nv)
    check("...and one deleted is gone at once", not mv.is_view("warehouse", "sales", "late"))

    print(" 7: the owner's name")
    C = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
    C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("uwe")))
    body = C.get("/api/mviews/warehouse/sales/mva").json()
    check("a reader does not get the owner's account name", "owner" not in body and body.get("state"), body)

    print(" 8: dbt")
    keep = (dbt_governance.list_models, dbt_governance._dest_catalog, dbt_launch.run, dbt_service._save_run_record)
    ran, saved = [], []
    dbt_service._save_run_record = saved.append     # never a file: the gate's copy of the project must stay removable
    dbt_governance.list_models = lambda: [{"name": "mva", "alias": "mva", "schema": "sales", "materialized": "table", "depends_on": []}]
    dbt_governance._dest_catalog = lambda: "warehouse"
    dbt_launch.run = lambda *a, **k: ran.append(a)
    try:
        rec = dbt_service.run_dbt_cli("run", user="admin")
    finally:
        dbt_governance.list_models, dbt_governance._dest_catalog, dbt_launch.run, dbt_service._save_run_record = keep
    check("a dbt run whose model would write a view's table is refused before dbt runs", rec["status"] == "FAILED"
          and "warehouse.sales.mva" in rec["output"] and not ran, rec.get("output"))
    check("...and the refusal is recorded as a failed run", [r.get("status") for r in saved] == ["FAILED"], saved)


def main():
    section1()
    section2()
    section3()
    section4()
    section5()
    section6()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("the test ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
