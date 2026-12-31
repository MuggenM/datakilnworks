#!/usr/bin/env python3
"""Deleting a catalog takes its data along, and Ask Data reads every catalog (hand test N80, 2026-12-31).
1. A power user's catalog with a table and a tag: deleting it removes its folder, its tags and its grants, so a NEW catalog of the same
   id (anyone's) starts empty. Before, only the catalog's entry went: the next owner of that id read the old tables.
2. A folder left by a deletion before this fix: creating a catalog of that id is refused (409, the folder says why), nothing changed.
3. A catalog created with its own path outside catalogs/: deleting it keeps that folder (it is the caller's data elsewhere).
4. Ask Data runs its SQL on a connection with every catalog attached: before, it had only `warehouse`, so a query on any other catalog
   failed with "schema ... does not exist" although the prompt listed the table.
Throwaway warehouse, in-process API."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="catclean_")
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
def err(d): return str(d.get("error") or d.get("detail") or "")
CATS = os.path.join(WH, "catalogs")

try:
    for name, role in (("pat", "power_user"), ("quinn", "power_user")):
        auth.create_user(name, "userpass1234", name.title(), role=role)
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    ADMIN, PAT, QUINN = (client(n) for n in ("admin", "pat", "quinn"))

    print("1. deleting a catalog takes its data along")
    r = PAT.post("/api/catalogs", json={"name": "Sales lab", "id": "saleslab"})
    check("pat creates catalog saleslab", r.status_code == 200, r.text[:200])
    d = sql(PAT, "CREATE TABLE saleslab.dbo.secret AS SELECT * FROM (VALUES (1, 'only for pat')) v(id, note)")
    check("...and a table in it", d["_ok"], err(d))
    from web.governance import tags as gov_tags
    gov_tags.set_tag(catalog="saleslab", schema_name="dbo", table_name="secret", column_name="note", tag_key="sensitivity",
                     tag_value="confidential", actor="pat")
    from web.governance import store
    def tag_rows(cat):
        c = store.get_db()
        try: return c.execute("SELECT count(*) FROM object_tags WHERE catalog = ?", (cat,)).fetchone()[0]
        finally: c.close()
    check("setup: the tag is stored", tag_rows("saleslab") == 1, tag_rows("saleslab"))
    r = PAT.delete("/api/catalogs/saleslab")
    check("pat deletes it", r.status_code == 200, r.text[:200])
    check("its folder is gone", not os.path.exists(os.path.join(CATS, "saleslab")), os.listdir(CATS) if os.path.isdir(CATS) else "")
    check("no hidden leftover in catalogs/", not [n for n in (os.listdir(CATS) if os.path.isdir(CATS) else []) if "saleslab" in n],
          os.listdir(CATS) if os.path.isdir(CATS) else "")
    check("its tags are gone", tag_rows("saleslab") == 0, tag_rows("saleslab"))
    r = QUINN.post("/api/catalogs", json={"name": "Sales lab", "id": "saleslab"})
    check("quinn creates a catalog with the same id", r.status_code == 200, r.text[:200])
    d = sql(QUINN, "SELECT * FROM saleslab.dbo.secret")
    check("...and does NOT see pat's old table", not d["_ok"] and "only for pat" not in str(d), (err(d)[:200], d.get("rows")))
    tree = QUINN.get("/api/catalogs").json().get("catalogs", [])
    tabs = [t["name"] for c in tree if c["id"] == "saleslab" for s in c.get("schemas", []) for t in s.get("tables", [])]
    check("...nor in the catalog tree", tabs == [], tabs)

    print("2. a folder left by an older deletion")
    os.makedirs(os.path.join(CATS, "oldlab", "dbo", "t"))
    with open(os.path.join(CATS, "oldlab", "dbo", "t", "part.parquet"), "w") as f: f.write("x")
    r = QUINN.post("/api/catalogs", json={"name": "Old lab", "id": "oldlab"})
    check("creating a catalog of that id is refused (409) with the reason", r.status_code == 409 and "still holds" in r.text, (r.status_code, r.text[:200]))
    check("...the folder is untouched and no catalog was made", os.path.exists(os.path.join(CATS, "oldlab", "dbo", "t", "part.parquet"))
          and "oldlab" not in [c["id"] for c in ADMIN.get("/api/catalogs").json().get("catalogs", [])])
    os.makedirs(os.path.join(CATS, "emptylab", "dbo"))
    r = ADMIN.post("/api/catalogs", json={"name": "Old lab", "id": "oldlab"})
    check("an admin may register that folder as a catalog on purpose", r.status_code == 200, r.text[:200])
    r = QUINN.post("/api/catalogs", json={"name": "Empty lab", "id": "emptylab"})
    check("an empty leftover folder (only empty schemas) does not block", r.status_code == 200, r.text[:200])

    print("3. a catalog with its own path")
    own = os.path.join(WH, "elsewhere_lab")
    os.makedirs(os.path.join(own, "dbo"))
    from web import warehouses
    warehouses.create_catalog("Elsewhere", "elsewhere", path=own, owner="admin")
    r = ADMIN.delete("/api/catalogs/elsewhere")
    check("deleting it works", r.status_code == 200, r.text[:200])
    check("...and keeps its own folder", os.path.isdir(os.path.join(own, "dbo")))

    print("4. Ask Data reads every catalog")
    d = sql(QUINN, "CREATE TABLE saleslab.dbo.orders AS SELECT * FROM (VALUES ('EU', 30), ('US', 20)) v(region, amount)")
    check("setup: a table in quinn's catalog", d["_ok"], err(d))
    from web import genie
    res = genie.execute_genie_sql("SELECT region, sum(amount) AS revenue FROM saleslab.dbo.orders GROUP BY ALL ORDER BY 1",
                                  principal=auth.get_user_by_username("quinn"))
    got = [tuple(r.values()) for r in (res.get("rows") or [])]
    check("Ask Data's query on another catalog answers", got == [("EU", 30), ("US", 20)],
          (res.get("error"), got))
    res = genie.execute_genie_sql("SELECT count(*) AS n FROM saleslab.dbo.orders", principal=auth.get_user_by_username("pat"))
    check("...and still refuses someone without access to it", not res.get("rows") and res.get("error"), (res.get("rows"), res.get("error")))
    print("5. self-refreshing views in a deleted catalog")
    r = PAT.post("/api/catalogs", json={"name": "View lab", "id": "viewlab"})
    check("pat creates catalog viewlab", r.status_code == 200, r.text[:200])
    d = sql(PAT, "CREATE TABLE viewlab.dbo.src AS SELECT * FROM (VALUES (1, 'a'), (2, 'b')) v(id, k)")
    check("...a table", d["_ok"], err(d))
    d = sql(PAT, "CREATE MATERIALIZED VIEW viewlab.dbo.v REFRESH EVERY '1 hours' AS SELECT k, count(*) AS n FROM viewlab.dbo.src GROUP BY k")
    check("...and a self-refreshing view on it", d["_ok"], err(d))
    from web import mviews, workflow
    view = mviews.get("viewlab", "dbo", "v")
    check("setup: the view and its refresh job exist", view is not None and workflow.get_job(mviews.job_id_for(view["id"])) is not None)
    mviews._RUNNING.add(view["id"])                         # as if its refresh were running right now
    try:
        r = PAT.delete("/api/catalogs/viewlab")
        check("while it refreshes, deleting the catalog is refused (409)", r.status_code == 409, (r.status_code, r.text[:200]))
        check("...and nothing changed (catalog, folder, view, job)", "viewlab" in [c["id"] for c in ADMIN.get("/api/catalogs").json().get("catalogs", [])]
              and os.path.isdir(os.path.join(CATS, "viewlab", "dbo", "src")) and mviews.get("viewlab", "dbo", "v") is not None
              and workflow.get_job(mviews.job_id_for(view["id"])) is not None)
    finally:
        mviews._RUNNING.discard(view["id"])
    r = PAT.delete("/api/catalogs/viewlab")
    check("afterwards pat deletes the catalog", r.status_code == 200, r.text[:200])
    check("its self-refreshing view is gone", mviews.get("viewlab", "dbo", "v") is None and not [v for v in mviews.list_all() if v["catalog"] == "viewlab"])
    check("...and so is its refresh job", workflow.get_job(mviews.job_id_for(view["id"])) is None)
    check("...and the folder", not os.path.exists(os.path.join(CATS, "viewlab")))
    from web.governance import store as _store
    c = _store.get_db()
    try:
        acts = [a for (a,) in c.execute("SELECT action FROM governance_audit WHERE action = 'MVIEW_DROP' AND object LIKE 'viewlab.%'").fetchall()]
    finally:
        c.close()
    check("the view's removal is audited", acts == ["MVIEW_DROP"], acts)
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
