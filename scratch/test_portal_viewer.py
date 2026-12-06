#!/usr/bin/env python3
"""What a supplier sees on the portal (web/portal_apps.py, routes in web/portal.py), against a throwaway WAREHOUSE_DIR: apps released to
their audience only (and only while every dataset is published), no SQL in anything the portal sends, widget SQL limited to the
audience's own datasets (`ds.<name>`, rewritten to `portal.<audience>.<name>`) at validation AND at query time, stale copies answer
503, row/time/rate limits, downloads only for downloadable datasets with spreadsheet formulas escaped, a cache that never outlives
the copy's version.
    ci/run_test.sh portal_viewer"""
import io, json, os, sqlite3, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="pview_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR", "PORTAL",
          "PORTAL_QUERY_TIMEOUT", "PORTAL_QUERIES_PER_MINUTE", "PORTAL_EXPORTS_PER_HOUR"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
os.environ["WH_STARTER_ENDPOINT"] = os.environ["WH_ANALYTICS_ENDPOINT"] = os.environ["WH_ETL_ENDPOINT"] = "http://127.0.0.1:9"
os.environ["CONTROLLER_URL"] = "http://127.0.0.1:9"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, ".."))); sys.path.insert(0, HERE)
FAIL = []
WH = os.environ["WAREHOUSE_DIR"]


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


try:
    import duckrun
    import pyarrow as pa
    import pyarrow.parquet as pq
    from deltalake import DeltaTable, write_deltalake
    from fastapi.testclient import TestClient
    from web import app as app_module, auth, dashboard_apps, groups, portal_admin, portal_apps, portal_build, portal_store
    from web.dashboards import load_dashboards_store, save_dashboards_store
    from web.governance import policies, tags
    from web.portal import portal, PORTAL_COOKIE

    def conn():
        return duckrun.connect(WH, read_only=False)

    def publish(ds_id):
        r = portal_build.compute(portal_store.get_dataset(ds_id), conn())
        assert r.error is None, r.error
        with sqlite3.connect(portal_store.db_path()) as c:
            c.execute("UPDATE portal_datasets SET state = 'approved', approved_hash = ?, approved_profile = ? WHERE id = ?", (r.profile_hash, json.dumps(r.profile), ds_id))
        out = portal_build.run_task(ds_id, conn())
        assert out["status"] == "ok", out

    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    A = TestClient(app_module.app, client=("203.0.113.70", 4000)); A.cookies.set(auth.COOKIE_NAME, auth.create_access_token(admin))
    acme = portal_admin.create_audience("supplier_acme", "ACME", "admin")
    beta = portal_admin.create_audience("supplier_beta", "Beta", "admin")
    jan = portal_admin.invite(acme["id"], "jan.acme", "Jan", "admin")["user"]
    bob = portal_admin.invite(beta["id"], "bob.beta", "Bob", "admin")["user"]

    def viewer(u):
        c = TestClient(portal, client=("203.0.113.71", 4000)); c.cookies.set(PORTAL_COOKIE, auth.create_access_token(auth.get_user_by_id(u["id"])))
        return c
    J, B = viewer(jan), viewer(bob)

    os.makedirs(os.path.join(WH, "dbo"), exist_ok=True)
    ORD = os.path.join(WH, "dbo", "orders")
    write_deltalake(ORD, pa.table({"id": [1, 2, 3, 4, 5, 6], "amount": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0],
                                   "note": ["=1+1", "+cmd", "-2", "@SUM(A1)", "\tlead", "\rret"]}))
    write_deltalake(os.path.join(WH, "dbo", "big"), pa.table({"id": list(range(6000))}))
    for g in (acme, beta):
        groups.grant("schema", "warehouse.dbo", f"group:{g['id']}", "SELECT", "admin")
    d_orders = portal_store.create_dataset({"name": "orders", "audience_group_id": acme["id"], "source_sql": "SELECT id, amount, note FROM warehouse.dbo.orders",
                                            "columns": ["id", "amount", "note"], "downloadable": True}, admin)
    d_big = portal_store.create_dataset({"name": "big", "audience_group_id": acme["id"], "source_sql": "SELECT id FROM warehouse.dbo.big", "columns": ["id"]}, admin)
    d_pending = portal_store.create_dataset({"name": "pending", "audience_group_id": acme["id"], "source_sql": "SELECT id FROM warehouse.dbo.orders", "columns": ["id"]}, admin)
    d_beta = portal_store.create_dataset({"name": "orders", "audience_group_id": beta["id"], "source_sql": "SELECT id, amount, note FROM warehouse.dbo.orders",
                                          "columns": ["id", "amount", "note"]}, admin)
    for d in (d_orders, d_big, d_beta):
        publish(d["id"])
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'pending_review' WHERE id = ?", (d_pending["id"],))

    spec = {"parameters": [{"id": "min_amount", "type": "number", "label": "Minimum amount"}],
            "pages": [{"id": "p1", "title": "Orders"}, {"id": "p2", "title": "Volume"}],
            "widgets": [
                {"id": "w_kpi", "type": "kpi", "title": "Orders", "page": "p1", "query": "SELECT count(*) AS n FROM ds.orders WHERE (:min_amount IS NULL OR amount >= :min_amount)"},
                {"id": "w_tab", "type": "table", "title": "Order lines", "page": "p1", "query": "SELECT id, amount, note FROM ds.orders WHERE (:min_amount IS NULL OR amount >= :min_amount) ORDER BY id"},
                {"id": "w_big", "type": "table", "title": "All ids", "page": "p2", "query": "SELECT id FROM ds.big ORDER BY id"},
                {"id": "w_slow", "type": "kpi", "title": "Slow", "page": "p2", "query": "SELECT sum(a.id * b.id + c.id) AS s FROM ds.big a, ds.big b, ds.big c"},
                {"id": "w_txt", "type": "text", "title": "About", "page": "p1", "markdown": "**Weekly** figures"}]}
    appA = dashboard_apps.materialize(spec, "ACME orders", "Orders for ACME", "admin")
    for i, w in enumerate(appA["widgets"]):
        w["id"] = spec["widgets"][i]["id"]
    dashboard_apps._save_new(appA, "admin")
    r = A.put(f"/api/portal/apps/{appA['id']}", json={"audiences": [acme["id"]]})
    check("an admin releases the app to the acme audience", r.status_code == 200, (r.status_code, r.text[:300]))
    appB = dashboard_apps.materialize({"pages": [{"id": "p1", "title": "x"}], "widgets": [{"type": "table", "title": "pending", "page": "p1", "query": "SELECT id FROM ds.pending"}]},
                                      "Pending app", "", "admin")
    dashboard_apps._save_new(appB, "admin")
    check("(an app over a not yet published dataset can be released)", A.put(f"/api/portal/apps/{appB['id']}", json={"audiences": [acme["id"]]}).status_code == 200)

    print("apps_per_audience")
    r = J.get("/portal/api/apps")
    listed = [a["id"] for a in r.json().get("apps", [])] if r.status_code == 200 else None
    check("the acme supplier lists app A", r.status_code == 200 and listed == [appA["id"]], (r.status_code, r.text[:300]))
    check("the beta supplier lists nothing", B.get("/portal/api/apps").json().get("apps") == [])
    det = J.get(f"/portal/api/apps/{appA['id']}")
    blob = json.dumps(det.json()) + r.text
    check("the app opens for acme", det.status_code == 200 and len(det.json()["app"]["widgets"]) == 5, det.text[:200])
    check("...and the JSON carries no query or SQL text", "query" not in blob and "SELECT" not in blob and "ds." not in blob and "warehouse" not in blob, blob[:400])
    check("beta gets 404 for app A", B.get(f"/portal/api/apps/{appA['id']}").status_code == 404)
    check("...and for its widgets", B.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={}).status_code == 404)
    check("me names the organisation", J.get("/portal/api/me").json().get("organisation") == "ACME")

    print("app_hidden_until_published")
    check("an app over a pending_review dataset is not listed", appB["id"] not in [a["id"] for a in J.get("/portal/api/apps").json()["apps"]])
    check("...nor opened", J.get(f"/portal/api/apps/{appB['id']}").status_code == 404)
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'needs_reapproval' WHERE id = ?", (d_big["id"],))
    check("app A disappears while one of its datasets needs re-approval", J.get("/portal/api/apps").json()["apps"] == [])
    check("...and its widget queries answer 404", J.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={}).status_code == 404)
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'published' WHERE id = ?", (d_big["id"],))

    print("widget queries")
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={"params": {"min_amount": 30}})
    j = r.json() if r.status_code == 200 else {}
    check("a widget query answers with the copy's rows", r.status_code == 200 and [x["id"] for x in j.get("rows", [])] == [3, 4, 5, 6], (r.status_code, r.text[:300]))
    check("...and the copy's as-of time", j.get("as_of") and abs(int(j["as_of"]) - time.time()) < 3600, j.get("as_of"))
    check("...and no SQL", "query" not in json.dumps(j) and "SELECT" not in json.dumps(j))
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={"params": {"min_amount": "1; DROP TABLE x"}})
    check("a bad parameter value is 400, not SQL", r.status_code == 400, (r.status_code, r.text[:200]))
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={"params": {}, "query": "SELECT * FROM portal.supplier_beta.orders", "sql": "x"})
    check("extra fields in the body are ignored (only the saved query runs)", r.status_code == 200 and len(r.json()["rows"]) == 6, r.text[:200])
    check("a text widget answers without data", (lambda r: r.status_code == 200 and r.json().get("rows") == [])(J.post(f"/portal/api/apps/{appA['id']}/widgets/w_txt/query", json={})))
    check("an unknown widget is 404", J.post(f"/portal/api/apps/{appA['id']}/widgets/nope/query", json={}).status_code == 404)

    print("foreign_table_refused")
    bad_sql = ["SELECT id FROM portal.supplier_beta.orders", "SELECT id FROM warehouse.dbo.orders", "SELECT id FROM orders",
               "SELECT * FROM read_parquet('x')", "SELECT * FROM delta_scan('/workspace/warehouse/dbo/orders')",
               "SELECT id FROM ds.orders VERSION AS OF 0", "WITH ds AS (SELECT 1 AS id) SELECT id FROM ds", "SELECT id FROM ds.unknown",
               "SELECT id FROM ds.orders WHERE id IN (SELECT id FROM warehouse.dbo.orders)", "SELECT read_text('/etc/passwd') AS t FROM ds.orders",
               "SELECT id FROM ds.orders; DROP TABLE x"]
    for sql in bad_sql:
        dash = dict(appA, widgets=[{"id": "w1", "type": "table", "title": "t", "page": "p1", "query": sql}], portal={"audiences": [acme["id"]]})
        try:
            portal_apps.validate_portal_app(dash); refused = False
        except ValueError:
            refused = True
        check(f"validation refuses: {sql[:70]}", refused)
    store = load_dashboards_store()
    for x in store:
        if x["id"] == appA["id"]:
            x["widgets"][1]["query"] = "SELECT id, amount, note FROM portal.supplier_beta.orders"
    save_dashboards_store(store)
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={})
    check("a widget changed behind validation's back is refused at query time", r.status_code in (400, 403) and "rows" not in r.json(), (r.status_code, r.text[:200]))
    for x in store:
        if x["id"] == appA["id"]:
            x["widgets"][1]["query"] = spec["widgets"][1]["query"]
    save_dashboards_store(store)
    r = A.put(f"/api/portal/apps/{appB['id']}", json={"audiences": [beta["id"]]})
    check("an app is refused for an audience without its datasets", r.status_code == 400, (r.status_code, r.text[:200]))
    check("the portal app admin routes are admin-only", TestClient(app_module.app).put(f"/api/portal/apps/{appA['id']}", json={"audiences": []}).status_code in (401, 403))

    r = A.put(f"/api/dashboards/{appA['id']}/widgets/w_tab", json={"query": "SELECT id FROM warehouse.dbo.orders"})
    check("the studio refuses to save a released app's widget that reads outside its datasets", r.status_code == 400 and "portal" in r.text.lower(), (r.status_code, r.text[:200]))

    print("release_list")
    listed = lambda: {a["id"]: a for a in A.get("/api/portal/apps").json()["apps"]}
    appC = dashboard_apps.materialize({"pages": [{"id": "p1", "title": "x"}], "widgets": [{"type": "table", "title": "t", "page": "p1", "query": "SELECT id FROM ds.orders"}]},
                                      "Shared orders", "", "admin")
    dashboard_apps._save_new(appC, "admin")
    row = listed().get(appC["id"]) or {}
    check("the list also has apps that are not released yet", row.get("audiences") == [] and row.get("status") == [], row)
    st = (listed()[appA["id"]].get("status") or [{}])[0]
    check("a released app over published datasets is visible to its audience, and names its datasets",
          st.get("audience") == acme["id"] and st.get("visible") is True and not st.get("problem") and "orders" in st.get("datasets", []), st)
    st = (listed()[appB["id"]].get("status") or [{}])[0]
    check("a released app over an unpublished dataset is not visible, and says what it waits for",
          st.get("visible") is False and st.get("waiting") == [{"name": "pending", "state": "pending_review"}], st)
    events = lambda: [(r["event"], r["audience"]) for r in portal_store.audit_rows(events=["app_released", "app_unreleased"]) if (r["detail"] or {}).get("app") == appC["id"]]
    put = lambda *auds: A.put(f"/api/portal/apps/{appC['id']}", json={"audiences": [a["id"] for a in auds]}).status_code
    check("(released to acme, then to both, then saved unchanged)", [put(acme), put(acme, beta), put(acme, beta)] == [200, 200, 200])
    check("only a newly added audience is audited as released", events() == [("app_released", acme["id"]), ("app_released", beta["id"])], events())
    check("(beta sees it)", appC["id"] in [a["id"] for a in B.get("/portal/api/apps").json()["apps"]])
    check("taking an audience off is audited, and that supplier loses the app", put(acme) == 200 and events()[-1] == ("app_unreleased", beta["id"])
          and appC["id"] not in [a["id"] for a in B.get("/portal/api/apps").json()["apps"]], events())
    check("taking the last one off too", put() == 200 and events()[-1] == ("app_unreleased", acme["id"]) and listed()[appC["id"]]["audiences"] == [], events())
    gone = load_dashboards_store()
    next(x for x in gone if x["id"] == appC["id"])["portal"] = {"audiences": [acme["id"], "grp_deleted"]}
    save_dashboards_store(gone)
    sts = listed()[appC["id"]].get("status") or []
    check("an app the portal would refuse to query is never reported as visible", len(sts) == 2 and not any(x["visible"] for x in sts) and all(x["problem"] for x in sts), sts)
    check("(saving it with the remaining audience repairs it)", put(acme) == 200 and listed()[appC["id"]]["status"][0]["visible"] is True)
    put()

    print("studio_preview")
    os.environ["PORTAL_QUERY_TIMEOUT"] = "4"
    prev = lambda app, client=A, **q: client.get(f"/api/dashboards/{app['id']}", params={k: (json.dumps(v) if isinstance(v, dict) else v) for k, v in q.items()}).json()
    res = lambda d, wid: next(w["result"] for w in d["widgets"] if w["id"] == wid)
    audits = lambda: len(portal_store.audit_rows(events=["widget_query", "app_view", "export"]))
    n_audit = audits()
    cid = appC["widgets"][0]["id"]
    d = prev(appC)
    check("an admin sees a ds. widget's data in the studio before the app is released", res(d, cid).get("success") is True and [x["id"] for x in res(d, cid)["rows"]] == [1, 2, 3, 4, 5, 6], res(d, cid))
    pp = d.get("portal_preview") or {}
    check("...and which audience it is shown for, with the others to choose from", pp.get("audience") in (acme["id"], beta["id"]) and {a["id"] for a in pp.get("audiences", [])} == {acme["id"], beta["id"]}, pp)
    d = prev(appC, preview_audience=beta["id"])
    check("another audience can be chosen", (d.get("portal_preview") or {}).get("audience") == beta["id"] and res(d, cid).get("success") is True, d.get("portal_preview"))
    d = prev(appA)
    check("a released app is previewed for its own audience", (d.get("portal_preview") or {}).get("audience") == acme["id"] and len(res(d, "w_tab")["rows"]) == 6, d.get("portal_preview"))
    check("...with the portal's row limit", len(res(d, "w_big")["rows"]) == 5000 and res(d, "w_big").get("truncated") is True, res(d, "w_big").get("row_count"))
    check("...and its parameters", [x["id"] for x in res(prev(appA, params={"min_amount": 30}), "w_tab")["rows"]] == [3, 4, 5, 6])
    r = A.post(f"/api/dashboards/{appA['id']}/query", json={"parameters": {"min_amount": 50}, "preview_audience": acme["id"]}).json()
    check("applying parameters previews too", [x["id"] for x in res(r, "w_tab")["rows"]] == [5, 6], str(r)[:300])
    e = res(prev(appA, preview_audience=beta["id"]), "w_big")
    check("a dataset the chosen audience does not have is named, and nothing is shown", e.get("success") is False and "big" in e.get("error", "") and not e["rows"], e)
    e = res(prev(appA, preview_audience="grp_nope"), "w_tab")
    check("an unknown audience shows nothing", e.get("success") is False and not e["rows"], e)
    e = res(prev(appB), appB["widgets"][0]["id"])
    check("an unpublished dataset has no preview, and its state is named", e.get("success") is False and "pending" in e["error"] and "pending review" in e["error"] and not e["rows"], e)
    pv = lambda sql, client=A, **kw: client.post("/api/dashboards/preview-widget", json={"query": sql, "dashboard_id": appC["id"], "type": "table", **kw}).json()
    check("Test & Infer Columns reads ds. too", [c["name"] for c in pv("SELECT id, amount FROM ds.orders").get("columns", [])] == ["id", "amount"], pv("SELECT id, amount FROM ds.orders"))
    check("...and refuses what a release would refuse", all(pv(q).get("success") is False and not pv(q)["rows"] for q in (
        "SELECT o.id FROM ds.orders o JOIN warehouse.dbo.orders w ON o.id = w.id", "SELECT o.id FROM ds.orders o JOIN portal.supplier_beta.orders w ON o.id = w.id",
        "SELECT read_text('/etc/passwd') AS t FROM ds.orders", "SELECT id FROM ds.orders; DROP TABLE x")))
    e = pv("SELECT id FROM ds.orders", type="pie")
    check("...also a chart type the portal does not show", e.get("success") is False and "kpi, table, bar, line, text" in e.get("error", ""), e)
    e = pv("SELECT o.id FROM ds.orders o JOIN warehouse.dbo.orders w ON o.id = w.id", type="text")
    check("...and 'text' as the type does not skip those checks", e.get("success") is False and not e["rows"], e)
    check("a query without ds. still runs as before", pv("SELECT count(*) AS n FROM warehouse.dbo.orders").get("rows") == [{"n": 6}], pv("SELECT count(*) AS n FROM warehouse.dbo.orders"))
    auth.create_user("pat", "PatPassword123!", "Pat", "power_user")
    from web.dashboard_permissions import grant_permission
    for x in (appA, appC):
        grant_permission(x["id"], user="pat", level="editor")
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    P = TestClient(app_module.app, client=("203.0.113.72", 4000)); P.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("pat")))
    d = prev(appA, P, preview_audience=acme["id"])
    check("an editor who is not an admin gets no supplier data and no audience list", res(d, "w_tab").get("success") is False and not res(d, "w_tab")["rows"]
          and "administrator" in res(d, "w_tab")["error"] and not d.get("portal_preview"), (res(d, "w_tab"), d.get("portal_preview")))
    e = pv("SELECT id FROM ds.orders", P)
    check("...nor through Test & Infer Columns", e.get("success") is False and not e["rows"], e)
    r = A.get(f"/api/dashboards/{appA['id']}/widgets/w_tab/export?format=csv")
    check("the studio does not export supplier data (the portal's download rules and audit apply there)", r.status_code == 400 and "portal" in r.text, (r.status_code, r.text[:200]))
    check("a preview is never recorded as a supplier's view", audits() == n_audit, (n_audit, audits()))
    write_deltalake(os.path.join(WH, "ds", "orders"), pa.table({"id": [99]}))
    check("a warehouse's own schema named ds is left alone in an app that is not released", not prev(appC).get("portal_preview"), prev(appC).get("portal_preview"))
    check("...while a released app still previews its datasets", len(res(prev(appA), "w_tab")["rows"]) == 6)
    import shutil
    shutil.rmtree(os.path.join(WH, "ds"))
    import asyncio, httpx

    async def while_slow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_module.app, client=("203.0.113.70", 4000)), base_url="http://testserver",
                                     cookies={auth.COOKIE_NAME: auth.create_access_token(admin)}, timeout=60) as h:
            slow = asyncio.create_task(h.get(f"/api/dashboards/{appA['id']}"))
            await asyncio.sleep(1.5)
            t0 = time.time()
            code = (await h.get("/healthz")).status_code
            took, pending = time.time() - t0, not slow.done()
            return code, took, pending, (await slow).json()
    code, took, pending, d = asyncio.run(while_slow())
    check("a slow preview does not stall the studio", code == 200 and took < 1.0 and pending, (code, round(took, 2), pending))
    check("...and is stopped at the portal's timeout", "too long" in (res(d, "w_slow").get("error") or ""), res(d, "w_slow"))
    os.environ.pop("PORTAL_QUERY_TIMEOUT")

    print("rewrite")
    out = portal_apps.rewrite_ds("SELECT a FROM ds.orders o JOIN ds.items i ON o.id = i.id", "acme")
    import sqlglot
    names = sorted(".".join(p for p in (t.catalog, t.db, t.name) if p) for t in sqlglot.parse_one(out, read="duckdb").find_all(sqlglot.exp.Table))
    check("rewrite_ds names portal.acme.orders and portal.acme.items and nothing else", names == ["portal.acme.items", "portal.acme.orders"], (out, names))

    print("limits")
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_big/query", json={})
    j = r.json() if r.status_code == 200 else {}
    check("a 6,000-row widget is cut to 5,000 with truncated", r.status_code == 200 and len(j.get("rows", [])) == 5000 and j.get("truncated") is True, (r.status_code, len(j.get("rows", []))))
    os.environ["PORTAL_QUERY_TIMEOUT"] = "3"
    t0 = time.time()
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_slow/query", json={})
    took = time.time() - t0
    os.environ.pop("PORTAL_QUERY_TIMEOUT")
    check("a long query is interrupted at the timeout (504)", r.status_code == 504 and took < 20, (r.status_code, round(took, 1), r.text[:200]))
    portal_apps.QUERY_LIMITER.reset(); portal_apps.EXPORT_LIMITER.reset()
    codes = [J.post(f"/portal/api/apps/{appA['id']}/widgets/w_kpi/query", json={}).status_code for _ in range(61)]
    check("60 queries in a minute pass, the 61st is 429", codes[:60] == [200] * 60 and codes[60] == 429, codes[-3:])
    check("...per user: another supplier is not affected", B.get("/portal/api/apps").status_code == 200)
    portal_apps.QUERY_LIMITER.reset()

    print("downloads")
    r = J.get(f"/portal/api/apps/{appA['id']}/widgets/w_big/export?format=csv")
    check("a widget over a non-downloadable dataset: 403", r.status_code == 403, r.status_code)
    r = J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=csv")
    txt = r.text if r.status_code == 200 else ""
    check("CSV downloads", r.status_code == 200 and r.headers.get("content-type", "").startswith("text/csv"), (r.status_code, r.text[:200]))
    for raw in ("=1+1", "+cmd", "-2", "@SUM(A1)", "\tlead", "\rret"):
        check(f"CSV cell {raw!r} comes out prefixed with '", ("'" + raw) in txt, txt[:300])
    r = J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=xlsx")
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(r.content)) if r.status_code == 200 else None
    vals = [c.value for row in wb.active.iter_rows() for c in row] if wb else []
    check("XLSX downloads with every formula-like cell escaped", wb and all(("'" + raw) in vals for raw in ("=1+1", "+cmd", "-2", "@SUM(A1)", "\tlead", "\rret")), vals[:20])
    check("...and no cell is stored as a formula", wb and not any(isinstance(v, str) and v.startswith("=") for v in vals))
    r = J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=parquet")
    t = pq.read_table(io.BytesIO(r.content)) if r.status_code == 200 else None
    check("Parquet is untouched", t is not None and t.column("note").to_pylist() == ["=1+1", "+cmd", "-2", "@SUM(A1)", "\tlead", "\rret"], t and t.column("note").to_pylist())
    check("an unknown format is 400", J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=json").status_code == 400)
    xurl = f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=csv"
    check("a cross-site export (a link on another site) is 403", J.get(xurl, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403)
    check("...and so is one from a sibling subdomain", J.get(xurl, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403)
    check("...and one with a foreign Referer and no Fetch Metadata", J.get(xurl, headers={"Referer": "https://evil.example/x"}).status_code == 403)
    check("a same-origin download (the portal's own button) passes", J.get(xurl, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200)
    ex = [a for a in portal_store.audit_rows(audience=acme["id"]) if a["event"] == "export"]
    check("each download is audited with dataset, format and row count (refused cross-site ones never)", len(ex) == 4 and ex[0]["dataset"] == d_orders["id"] and ex[0]["detail"].get("format") == "csv"
          and ex[0]["detail"].get("rows") == 6, ex[:1])
    portal_apps.EXPORT_LIMITER.reset()
    codes = [J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=parquet").status_code for _ in range(21)]
    check("20 exports in an hour pass, the 21st is 429", codes[:20] == [200] * 20 and codes[20] == 429, codes[-3:])

    print("downloads cannot exhaust the portal's memory (security check P3)")
    portal_apps.EXPORT_LIMITER.reset()
    os.environ["PORTAL_XLSX_MAX_ROWS"] = "3"
    r = J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=xlsx")
    check("an Excel download above its row cap is refused with a hint", r.status_code == 413 and "CSV" in r.text, (r.status_code, r.text[:200]))
    check("...CSV of the same widget still works", J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=csv").status_code == 200)
    os.environ.pop("PORTAL_XLSX_MAX_ROWS")
    import threading as _th
    gate, entered = _th.Event(), _th.Event()
    real_exec = portal_apps._execute
    def slow_exec(*a, **k):
        entered.set(); gate.wait(20)
        return real_exec(*a, **k)
    portal_apps._execute = slow_exec
    first = {}
    t = _th.Thread(target=lambda: first.update(r=J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=csv")))
    t.start(); entered.wait(20)
    portal_apps._execute = real_exec
    r2 = J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=parquet")
    gate.set(); t.join(30)
    check("one download at a time per supplier: a second while one runs is 429", r2.status_code == 429, (r2.status_code, r2.text[:200]))
    check("...the first one completes", first.get("r") is not None and first["r"].status_code == 200)
    check("...and afterwards the next one works", J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=parquet").status_code == 200)
    portal_apps.EXPORT_LIMITER.reset()
    check("views are audited once per session per widget", sum(1 for a in portal_store.audit_rows(audience=acme["id"]) if a["event"] == "widget_query"
                                                                and (a["detail"] or {}).get("widget") == "w_kpi") == 1)

    print("cache_key")
    portal_apps.QUERY_LIMITER.reset()
    first = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_kpi/query", json={}).json()["rows"]
    v_before = DeltaTable(portal_store.copy_location(d_orders)).version()
    write_deltalake(ORD, pa.table({"id": [7], "amount": [70.0], "note": ["x"]}), mode="append")
    out = portal_build.run_task(d_orders["id"], conn())
    check("(the copy was rebuilt to a new version)", out["status"] == "ok" and DeltaTable(portal_store.copy_location(d_orders)).version() > v_before, out)
    second = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_kpi/query", json={}).json()["rows"]
    check("a result cached for the old version is not served after the rebuild", first != second and list(second[0].values())[0] == 7, (first, second))

    print("audience_deleted")
    portal_apps.QUERY_LIMITER.reset()
    gone_aud = portal_admin.create_audience("supplier_gone", "", "admin")
    groups.grant("schema", "warehouse.dbo", f"group:{gone_aud['id']}", "SELECT", "admin")
    portal_store.create_dataset({"name": "orders", "audience_group_id": gone_aud["id"], "source_sql": "SELECT id FROM warehouse.dbo.orders", "columns": ["id"]}, admin)
    only = dashboard_apps.materialize({"pages": [{"id": "p1", "title": "x"}], "widgets": [{"type": "table", "title": "t", "page": "p1", "query": "SELECT id FROM ds.orders"}]},
                                      "Only theirs", "", "admin")
    dashboard_apps._save_new(only, "admin")
    check("(one app released to acme and another audience, one only to the other)", put(acme, gone_aud) == 200
          and A.put(f"/api/portal/apps/{only['id']}", json={"audiences": [gone_aud["id"]]}).status_code == 200)
    wq = lambda: J.post(f"/portal/api/apps/{appC['id']}/widgets/{cid}/query", json={})
    check("(acme reads the shared app)", wq().status_code == 200, wq().text[:200])
    r = A.delete(f"/api/portal/audiences/{gone_aud['id']}")
    check("(the audience is deleted)", r.status_code == 200 and groups.get_group(gone_aud["id"]) is None, (r.status_code, r.text[:200]))
    r = wq()
    check("the remaining audience still gets the shared app's data", r.status_code == 200 and r.json().get("rows"), (r.status_code, r.text[:200]))
    apps_now = {d["id"]: d for d in load_dashboards_store()}
    check("the deleted audience is off the shared app, the other one stays", apps_now[appC["id"]].get("portal") == {"audiences": [acme["id"]]}, apps_now[appC["id"]].get("portal"))
    check("an app released to nobody else is no longer released", "portal" not in apps_now[only["id"]], apps_now[only["id"]].get("portal"))
    check("an app of another audience is untouched", apps_now[appA["id"]].get("portal") == {"audiences": [acme["id"]]}, apps_now[appA["id"]].get("portal"))
    un = [(a["detail"] or {}).get("app") for a in portal_store.audit_rows(audience=gone_aud["id"], events=["app_unreleased"])]
    check("both changes are audited, once each, under the admin's name", sorted(un) == sorted([appC["id"], only["id"]])
          and {a["actor_name"] for a in portal_store.audit_rows(audience=gone_aud["id"], events=["app_unreleased"])} == {"admin"}, un)
    put()

    print("stale_answers_503")
    pol = policies.create_policy({"name": "Redact notes", "tag_key": "pii", "mask_type": "redact", "except_roles": ["admin"]}, "admin")
    r = J.post(f"/portal/api/apps/{appA['id']}/widgets/w_tab/query", json={})
    check("a stale copy answers 503 'being updated', nothing from the old copy", r.status_code == 503 and "rows" not in r.json() and "updated" in r.text.lower(), (r.status_code, r.text[:200]))
    check("...and its download too", J.get(f"/portal/api/apps/{appA['id']}/widgets/w_tab/export?format=csv").status_code == 503)
    e = res(prev(appA), "w_tab")
    check("the studio preview does not show a stale copy either", e.get("success") is False and not e["rows"] and "updated" in e["error"], e)
    check("the app stays listed (it is still released)", appA["id"] in [a["id"] for a in J.get("/portal/api/apps").json()["apps"]])
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
