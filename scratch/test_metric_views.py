#!/usr/bin/env python3
"""Metric views (docs/superpowers/specs/2026-12-31-metric-views-design.md): definitions and their refusals, rights, MEASURE() queries
checked against the same query written by hand (ratios, grains, filters, HAVING, ORDER BY, a CTE), refused query shapes, masks applied,
a source someone may not read = "does not exist", the listing, the prompt block for Ask Data / the copilot, purge on DROP TABLE, and a
self-refreshing view that may not read one. Throwaway warehouse, in-process API."""
import json, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="mviews_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata", "volumes"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9", RESULT_CACHE="off",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from fastapi.testclient import TestClient
from web import auth
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
def sql(c, q):
    r = c.post("/api/sql/execute", json={"query": q})
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    d["_ok"] = r.status_code == 200 and d.get("success") is not False and not d.get("error")
    return d
def rows(d): return [tuple(r.values()) for r in (d.get("rows") or [])]
def err(d): return str(d.get("error") or d.get("detail") or "")

MV = {
    "name": "warehouse.sales.revenue", "description": "Revenue of real orders",
    "source": "warehouse.sales.orders",
    "joins": [{"left_table": "warehouse.sales.orders", "left_column": "customer_id", "right_table": "warehouse.sales.customers",
               "right_column": "id", "kind": "many_to_one"}],
    "filter": "status <> 'test'",
    "measures": [{"name": "revenue", "expr": "sum(amount)", "description": "Order amounts in EUR"},
                 {"name": "order_count", "expr": "count(*)"},
                 {"name": "buyers", "expr": "count(DISTINCT customer_id)"},
                 {"name": "avg_order", "ratio": {"numerator": "revenue", "denominator": "order_count"}}],
    "dimensions": [{"name": "region", "expr": "customers.region", "description": "Sales region of the customer"},
                   {"name": "status"}, {"name": "order_date", "grains": ["month", "year"]}],
}
HAND = ("SELECT c.region, {agg} FROM warehouse.sales.orders o LEFT JOIN warehouse.sales.customers c ON o.customer_id = c.id "
        "WHERE o.status <> 'test' GROUP BY ALL ORDER BY 1")

try:
    for name in ("bob", "carol"):
        auth.create_user(name, "userpass1234", name.title(), role="user")
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    ADMIN, BOB, CAROL = (client(n) for n in ("admin", "bob", "carol"))
    for q in ("CREATE TABLE warehouse.sales.customers AS SELECT * FROM (VALUES (1, 'EU'), (2, 'US'), (3, 'EU')) v(id, region)",
              "CREATE TABLE warehouse.sales.orders AS SELECT * FROM (VALUES (1, 1, 10.0, 'paid', DATE '2026-01-05'), (2, 1, 20.0, 'paid', DATE '2026-02-07'), "
              "(3, 2, 5.0, 'paid', DATE '2026-02-09'), (4, 3, 7.5, 'open', DATE '2026-03-01'), (5, 2, 1000.0, 'test', DATE '2026-03-02')) "
              "v(id, customer_id, amount, status, order_date)"):
        d = sql(ADMIN, q); check("setup: " + q[:45], d["_ok"], err(d))

    print("definitions")
    r = ADMIN.post("/api/metric-views", json=MV)
    check("an admin saves a metric view", r.status_code == 200 and r.json().get("name") == "warehouse.sales.revenue", r.text[:300])
    mv_id = r.json().get("id")
    saved = r.json()
    check("columns are written with their table", any(m["expr"] == "SUM(orders.amount)" for m in saved.get("measures", [])), saved.get("measures"))
    def refused(what, change, status=400, needle=""):
        body = json.loads(json.dumps(MV)); body["name"] = "warehouse.sales.other"
        change(body)
        r = ADMIN.post("/api/metric-views", json=body)
        check(f"refused: {what}", r.status_code == status and needle.lower() in r.text.lower(), (r.status_code, r.text[:200]))
    refused("a one-to-many join", lambda b: b["joins"][0].update(kind="one_to_many"), needle="count rows twice")
    refused("a join from a table that is not in the view", lambda b: b["joins"][0].update(left_table="warehouse.sales.customers",
            right_table="warehouse.sales.orders"), needle="not the source")
    refused("a measure that does not aggregate", lambda b: b["measures"].__setitem__(0, {"name": "revenue", "expr": "amount"}), needle="must aggregate")
    refused("an aggregate inside an aggregate", lambda b: b["measures"].__setitem__(0, {"name": "revenue", "expr": "sum(max(amount))"}), needle="inside")
    refused("a subquery in a measure", lambda b: b["measures"].__setitem__(0, {"name": "revenue", "expr": "sum((SELECT 1))"}), needle="subquery")
    refused("a file function", lambda b: b["measures"].__setitem__(0, {"name": "revenue", "expr": "count(read_csv('x'))"}), needle="read_csv")
    refused("an unknown column", lambda b: b["measures"].__setitem__(0, {"name": "revenue", "expr": "sum(price)"}), needle="does not exist")
    refused("a dimension that aggregates", lambda b: b["dimensions"].__setitem__(1, {"name": "status", "expr": "max(status)"}), needle="may not aggregate")
    refused("grains on a text column", lambda b: b["dimensions"].__setitem__(1, {"name": "status", "grains": ["month"]}), needle="date or timestamp")
    refused("a name used twice", lambda b: b["dimensions"].append({"name": "revenue", "expr": "status"}), needle="twice")
    refused("a grain that clashes", lambda b: b["dimensions"].append({"name": "order_date_month", "expr": "status"}), needle="twice")
    refused("a ratio of an unknown measure", lambda b: b["measures"][3]["ratio"].update(denominator="nope"), needle="ratio")
    refused("no measure", lambda b: b.update(measures=[]), needle="measures")
    refused("the name of an existing table", lambda b: b.update(name="warehouse.sales.orders"), needle="already a table")
    refused("a name that is not catalog.schema.name", lambda b: b.update(name="sales.other"), needle="catalog.schema")
    refused("a filter that aggregates", lambda b: b.update(filter="sum(amount) > 0"), needle="aggregate")
    r = ADMIN.post("/api/metric-views", json=MV)
    check("the same name twice is refused", r.status_code == 400 and "exists already" in r.text, r.text[:200])
    r = BOB.post("/api/metric-views", json={**MV, "name": "warehouse.sales.bobs"})
    check("a plain user may not define one (403)", r.status_code == 403, (r.status_code, r.text[:200]))

    print("queries, against the same SQL written by hand")
    q = sql(ADMIN, "SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue GROUP BY ALL ORDER BY region")
    h = sql(ADMIN, HAND.format(agg="sum(o.amount)"))
    check("revenue by region = the hand-written sum (the test order filtered out)", q["_ok"] and rows(q) == rows(h) and rows(q) == [("EU", 37.5), ("US", 5.0)],
          (err(q), rows(q), rows(h)))
    check("...columns are named after the dimension and the measure", [c["name"] for c in q.get("columns", [])] == ["region", "revenue"], q.get("columns"))
    q = sql(ADMIN, "SELECT region, MEASURE(avg_order) AS a FROM warehouse.sales.revenue GROUP BY ALL ORDER BY region")
    h = sql(ADMIN, HAND.format(agg="sum(o.amount) / count(*)"))
    check("a ratio = total / total per group, not an average of row ratios", q["_ok"] and rows(q) == rows(h), (err(q), rows(q), rows(h)))
    q = sql(ADMIN, "SELECT MEASURE(revenue), MEASURE(buyers) FROM warehouse.sales.revenue")
    check("only measures: one row", q["_ok"] and rows(q) == [(42.5, 3)], (err(q), rows(q)))
    q = sql(ADMIN, "SELECT order_date_month, MEASURE(order_count) FROM warehouse.sales.revenue WHERE region = 'EU' GROUP BY ALL ORDER BY 1")
    check("a month grain, WHERE on a dimension", q["_ok"] and [r[1] for r in rows(q)] == [1, 1, 1] and len(rows(q)) == 3, (err(q), rows(q)))
    q = sql(ADMIN, "SELECT status, MEASURE(revenue) FROM warehouse.sales.revenue GROUP BY status HAVING MEASURE(revenue) > 8 ORDER BY revenue DESC LIMIT 1")
    check("HAVING on a measure, ORDER BY the measure's name, LIMIT", q["_ok"] and rows(q) == [("paid", 35.0)], (err(q), rows(q)))
    q = sql(ADMIN, "SELECT x.region AS r, MEASURE(revenue) AS rev FROM warehouse.sales.revenue AS x GROUP BY ALL ORDER BY rev")
    check("an alias for the view and the outputs", q["_ok"] and rows(q) == [("US", 5.0), ("EU", 37.5)], (err(q), rows(q)))
    q = sql(ADMIN, "WITH r AS (SELECT region, MEASURE(revenue) AS rev FROM warehouse.sales.revenue GROUP BY ALL) "
                   "SELECT r.region, r.rev, c.n FROM r JOIN (SELECT region, count(*) AS n FROM warehouse.sales.customers GROUP BY ALL) c USING (region) ORDER BY 1")
    check("in a CTE, joined to something else outside it", q["_ok"] and rows(q) == [("EU", 37.5, 2), ("US", 5.0, 1)], (err(q), rows(q)))

    print("refused queries")
    for what, q, needle in (
            ("SELECT *", "SELECT * FROM warehouse.sales.revenue", "select *"),
            ("a column that is no dimension", "SELECT amount, MEASURE(revenue) FROM warehouse.sales.revenue GROUP BY ALL", "not a dimension"),
            ("an aggregate written by hand", "SELECT region, sum(amount) FROM warehouse.sales.revenue GROUP BY ALL", "measure("),
            ("MEASURE in WHERE", "SELECT region FROM warehouse.sales.revenue WHERE MEASURE(revenue) > 1", "having"),
            ("an unknown measure", "SELECT MEASURE(profit) FROM warehouse.sales.revenue", "no measure profit"),
            ("MEASURE on a table", "SELECT MEASURE(amount) FROM warehouse.sales.orders", "only in a query on a metric view"),
            ("a join at the same level", "SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue JOIN warehouse.sales.customers c ON 1 = 1 GROUP BY ALL", "cte"),
            ("DISTINCT", "SELECT DISTINCT region FROM warehouse.sales.revenue", "distinct"),
            ("a write (tags would not follow)", "CREATE TABLE warehouse.sales.copy AS SELECT region, MEASURE(revenue) AS r FROM warehouse.sales.revenue GROUP BY ALL", "only in a query"),
            ("an INSERT from it", "INSERT INTO warehouse.sales.orders SELECT MEASURE(order_count), 1, 1.0, 'x', DATE '2026-01-01' FROM warehouse.sales.revenue", "only in a query"),
            ("GROUP BY a non-dimension", "SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue GROUP BY amount", "group by")):
        d = sql(ADMIN, q)
        check(f"refused: {what}", not d["_ok"] and needle in err(d).lower() and not d.get("governance_blocked"), (err(d)[:200], d.get("governance_blocked")))

    print("governance applies")
    d = sql(ADMIN, "GRANT SELECT (amount) ON TABLE warehouse.sales.orders TO carol")
    check("setup: amount masked for everyone but carol and admins", d["_ok"], err(d))
    qb = sql(BOB, "SELECT region, MEASURE(revenue), MEASURE(order_count) FROM warehouse.sales.revenue GROUP BY ALL ORDER BY region")
    check("bob (masked): the revenue is NULL, the count is real", qb["_ok"] and rows(qb) == [("EU", None, 3), ("US", None, 1)], (err(qb), rows(qb)))
    qc = sql(CAROL, "SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue GROUP BY ALL ORDER BY region")
    check("carol (granted) gets the real revenue", qc["_ok"] and rows(qc) == [("EU", 37.5), ("US", 5.0)], (err(qc), rows(qc)))
    r = ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"})
    d = sql(ADMIN, "CREATE TABLE private.dbo.money AS SELECT * FROM (VALUES ('EU', 42)) v(region, amount)")
    r = ADMIN.post("/api/metric-views", json={"name": "warehouse.sales.secret_money", "source": "private.dbo.money",
                                              "measures": [{"name": "total", "expr": "sum(amount)"}], "dimensions": [{"name": "region"}]})
    check("setup: a metric view in warehouse over a private catalog", r.status_code == 200, r.text[:200])
    secret_id = r.json().get("id")
    qa = sql(ADMIN, "SELECT MEASURE(total) FROM warehouse.sales.secret_money")
    check("the admin reads it", qa["_ok"] and rows(qa) == [(42,)], (err(qa), rows(qa)))
    qb = sql(BOB, "SELECT MEASURE(total) FROM warehouse.sales.secret_money")
    check("bob cannot read the source: 'does not exist', no number", not qb["_ok"] and "does not exist" in err(qb) and "42" not in json.dumps(qb), err(qb))

    print("listing and the prompt block")
    lb = BOB.get("/api/metric-views").json().get("metric_views", [])
    check("bob's list has the readable one only", [v["name"] for v in lb] == ["warehouse.sales.revenue"], [v["name"] for v in lb])
    check("...and he may not edit it", lb and lb[0].get("can_edit") is False, lb[:1])
    la = ADMIN.get("/api/metric-views").json().get("metric_views", [])
    check("the admin's list has both, editable", sorted(v["name"] for v in la) == ["warehouse.sales.revenue", "warehouse.sales.secret_money"]
          and all(v["can_edit"] for v in la), [v["name"] for v in la])
    check("by name: bob 404 for the hidden one, 200 for the other",
          BOB.get("/api/metric-views/warehouse/sales/secret_money").status_code == 404 and BOB.get("/api/metric-views/warehouse/sales/revenue").status_code == 200)
    check("bob cannot change or delete the hidden one (404)", BOB.put(f"/api/metric-views/{secret_id}", json=MV).status_code == 404
          and BOB.delete(f"/api/metric-views/{secret_id}").status_code == 404)
    check("...nor the visible one (403)", BOB.delete(f"/api/metric-views/{mv_id}").status_code == 403)
    from web import semantics
    vis = {"warehouse.sales.orders", "warehouse.sales.customers"}
    block = semantics.context_for(auth.get_user_by_username("bob"), "revenue by region", vis)
    check("the prompt block names the metric view, its measures and the MEASURE() rule",
          "warehouse.sales.revenue" in block and "measure revenue = SUM(orders.amount)" in block and "MEASURE(<measure>)" in block, block[-600:])
    check("...and nothing of the hidden one", "secret_money" not in block and "private" not in block)
    block2 = semantics.context_for(auth.get_user_by_username("bob"), "revenue", {"warehouse.sales.orders"})
    check("a metric view is left out when one of its tables is not in the prompt's tables", "warehouse.sales.revenue" not in block2)

    print("changing, self-refreshing views, purge")
    body = json.loads(json.dumps(MV)); body["description"] = "Changed"
    r = ADMIN.put(f"/api/metric-views/{mv_id}", json=body)
    check("an admin changes it", r.status_code == 200 and r.json().get("description") == "Changed", r.text[:200])
    d = sql(ADMIN, "CREATE MATERIALIZED VIEW warehouse.sales.mv AS SELECT region, MEASURE(revenue) AS r FROM warehouse.sales.revenue GROUP BY ALL")
    check("a self-refreshing view may not read a metric view", not d["_ok"] and "metric view" in err(d).lower(), err(d)[:200])
    d = sql(ADMIN, "DROP TABLE warehouse.sales.customers")
    check("setup: drop a table the metric view joins", d["_ok"], err(d))
    names = [v["name"] for v in ADMIN.get("/api/metric-views").json().get("metric_views", [])]
    check("the metric view went with it", "warehouse.sales.revenue" not in names, names)
    r = ADMIN.delete(f"/api/metric-views/{secret_id}")
    check("an admin deletes the other one", r.status_code == 200 and not ADMIN.get("/api/metric-views").json().get("metric_views"), r.text[:200])
    from web.governance import store
    c = store.get_db()
    acts = [a for (a,) in c.execute("SELECT action FROM governance_audit WHERE action LIKE 'SEMANTICS_METRIC_VIEW%'").fetchall()]
    check("saves and deletes are audited", "SEMANTICS_METRIC_VIEW_SAVE" in acts and "SEMANTICS_METRIC_VIEW_DELETE" in acts, acts)
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
