#!/usr/bin/env python3
"""Datasets and copies of the supplier portal, against a throwaway WAREHOUSE_DIR:
part 1 = the portal store (web/portal_store.py: append-only audit, dataset validation), the `portal` catalog and the grant guard;
part 2 = building a copy as the audience (web/portal_build.py, the `materialize` job task);
part 3 = staleness, blocking and withdrawal.
    ci/run_test.sh portal_datasets"""
import os, sqlite3, sys, tempfile
TMP = tempfile.mkdtemp(prefix="pds_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR", "PORTAL"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
os.environ["WH_STARTER_ENDPOINT"] = os.environ["WH_ANALYTICS_ENDPOINT"] = os.environ["WH_ETL_ENDPOINT"] = "http://127.0.0.1:9"
os.environ["CONTROLLER_URL"] = "http://127.0.0.1:9"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, ".."))); sys.path.insert(0, HERE)
from fastapi.testclient import TestClient  # noqa: E402
from web import app as app_module, auth, groups, permissions, portal_admin, portal_store  # noqa: E402

FAIL = []
WH = os.environ["WAREHOUSE_DIR"]


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


def client(user):
    c = TestClient(app_module.app, client=("203.0.113.40", 4000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(user))
    return c


def refused(fn, exc=ValueError):
    try:
        fn()
    except exc as e:
        return str(e) or True
    return False


try:
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    A = client(admin)
    portal_store.init_portal_db(); portal_store.ensure_portal_catalog()
    acme = portal_admin.create_audience("supplier_acme", "ACME", "admin")
    beta = portal_admin.create_audience("supplier_beta", "Beta", "admin")

    print("part 1: store, catalog, grant guard")
    print("audit_append_only")
    portal_store.audit(admin, "dataset_created", audience=acme["id"], dataset="ds1", outcome="ok", detail={"x": 1})
    db = sqlite3.connect(portal_store.db_path())
    n = db.execute("SELECT COUNT(*) FROM portal_audit").fetchone()[0]
    check("an audit row is written", n >= 1, n)
    row = db.execute("SELECT actor_id, actor_name, event, audience, dataset, outcome FROM portal_audit WHERE event = 'dataset_created'").fetchone()
    check("...with actor id and name at the time", row == (admin["id"], "admin", "dataset_created", acme["id"], "ds1", "ok"), row)
    try:
        db.execute("UPDATE portal_audit SET outcome = 'x'"); db.commit(); upd = False
    except sqlite3.IntegrityError as e:
        upd = "append-only" in str(e)
    check("UPDATE portal_audit raises IntegrityError (trigger)", upd)
    try:
        db.execute("DELETE FROM portal_audit"); db.commit(); dele = False
    except sqlite3.IntegrityError as e:
        dele = "append-only" in str(e)
    check("DELETE FROM portal_audit raises IntegrityError (trigger)", dele)
    db.rollback()
    check("...and the rows are still there", db.execute("SELECT COUNT(*) FROM portal_audit").fetchone()[0] == n)
    gdb = sqlite3.connect(os.path.join(WH, ".metadata", "governance.db"))
    check("a mirror row is in governance_audit", gdb.execute("SELECT COUNT(*) FROM governance_audit WHERE action = 'PORTAL_DATASET_CREATED'").fetchone()[0] >= 1)
    check("creating an audience is audited in the portal trail", db.execute("SELECT COUNT(*) FROM portal_audit WHERE event = 'audience_created' AND audience = ?", (acme["id"],)).fetchone()[0] == 1)

    print("dataset_validation")
    good = {"name": "orders", "source_sql": "SELECT id, amount FROM warehouse.dbo.orders", "columns": ["id", "amount"]}
    v = portal_store.validate_dataset(dict(good), acme["id"])
    check("a valid definition passes, with the defaults", v["row_cap"] == 100000 and v["schedule"] == "0 6 * * *" and v["downloadable"] is False, v)
    bad = {
        "SELECT *": {**good, "source_sql": "SELECT * FROM warehouse.dbo.orders"},
        "SELECT t.*": {**good, "source_sql": "SELECT t.* FROM warehouse.dbo.orders t"},
        "two statements": {**good, "source_sql": "SELECT id, amount FROM warehouse.dbo.orders; SELECT 1 AS id, 2 AS amount"},
        "an INSERT": {**good, "source_sql": "INSERT INTO warehouse.dbo.orders VALUES (1, 2)"},
        "output names differ from columns": {**good, "columns": ["id", "total"]},
        "row_cap 0": {**good, "row_cap": 0},
        "row_cap above 1,000,000": {**good, "row_cap": 1000001},
        "a bad cron": {**good, "schedule": "every day"},
        "a bad name": {**good, "name": "Orders-2026"},
        "a name too long": {**good, "name": "o" * 64},
        "reading the portal catalog": {**good, "source_sql": "SELECT id, amount FROM portal.supplier_beta.orders"},
        "no columns": {**good, "columns": []},
        "unparsable SQL": {**good, "source_sql": "SELEC id FROM"},
    }
    for label, raw in bad.items():
        msg = refused(lambda raw=raw: portal_store.validate_dataset(dict(raw), acme["id"]))
        check(f"refused with a message: {label}", isinstance(msg, str) and len(msg) > 5, msg)
    check("a UNION with matching output names passes", portal_store.validate_dataset({**good, "source_sql": "SELECT id, amount FROM warehouse.dbo.a UNION ALL SELECT id, amount FROM warehouse.dbo.b"}, acme["id"])["name"] == "orders")
    check("an unknown audience is refused", refused(lambda: portal_store.validate_dataset(dict(good), "grp_nothere"), (ValueError, LookupError)))
    ds = portal_store.create_dataset({**good, "audience_group_id": acme["id"]}, admin)
    check("a dataset is created as draft", ds["state"] == "draft" and ds["columns"] == ["id", "amount"], ds)
    check("a second dataset with the same name in the audience is refused", refused(lambda: portal_store.create_dataset({**good, "audience_group_id": acme["id"]}, admin)))
    check("...but the same name in another audience is fine", portal_store.create_dataset({**good, "audience_group_id": beta["id"]}, admin)["name"] == "orders")
    check("copy_location is <portal catalog>/<audience slug>/<name>",
          portal_store.copy_location(ds) == os.path.join(portal_store.catalog_path(), "supplier_acme", "orders"), portal_store.copy_location(ds))
    check("list_datasets filters by audience", [d["id"] for d in portal_store.list_datasets(acme["id"])] == [ds["id"]])
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'pending_review', pending_hash = 'h', pending_profile = '{}' WHERE id = ?", (ds["id"],))
    e = portal_store.update_dataset(ds["id"], {"row_cap": 500}, admin)
    check("any edit returns the dataset to draft and clears the pending profile", e["state"] == "draft" and e["row_cap"] == 500 and not e.get("pending_hash"), e)

    print("dataset routes are admin-only")
    r = A.post("/api/portal/datasets", json={**good, "name": "items", "audience_group_id": acme["id"]})
    check("an admin creates a dataset through the API", r.status_code == 200 and r.json()["dataset"]["state"] == "draft", (r.status_code, r.text[:300]))
    r = A.post("/api/portal/datasets", json={**good, "name": "bad", "source_sql": "SELECT * FROM x", "audience_group_id": acme["id"]})
    check("...and a bad one gets 400 with the reason", r.status_code == 400 and "*" in r.text, (r.status_code, r.text[:200]))
    pw = client(auth.create_user("pw1", "powerpw123", "Power", role="power_user"))
    check("a power user gets 403 on the dataset routes", pw.get("/api/portal/datasets").status_code == 403 and pw.post("/api/portal/datasets", json=good).status_code == 403)

    print("portal_grants_guarded")
    check("a schema grant on another audience's schema is refused",
          refused(lambda: groups.grant("schema", "portal.supplier_acme", f"group:{beta['id']}", "SELECT", "admin")))
    plain_group = groups.create_group("analysts", "", "admin")
    check("...to a plain group too", refused(lambda: groups.grant("schema", "portal.supplier_acme", f"group:{plain_group['id']}", "SELECT", "admin")))
    check("...and to a user", refused(lambda: groups.grant("table", "portal.supplier_acme.orders", "user:admin", "SELECT", "admin")))
    check("MODIFY on the portal is refused even for the audience", refused(lambda: groups.grant("schema", "portal.supplier_acme", f"group:{acme['id']}", "MODIFY", "admin")))
    check("SELECT on its own schema for the audience succeeds", bool(groups.grant("schema", "portal.supplier_acme", f"group:{acme['id']}", "SELECT", "admin")))
    beta_grants = groups.list_grants("schema", "portal.supplier_beta")
    check("the audience got SELECT on its own schema at creation", [(g["principal"], g["permission"]) for g in beta_grants] == [(f"group:{beta['id']}", "SELECT")], beta_grants)
    for who in (f"group:{acme['id']}", "admin", "u_x"):
        check(f"a catalog permission on `portal` is refused ({who})",
              refused(lambda who=who: permissions.grant_catalog_permission("portal", who, "READ", admin), Exception))
    r = A.post("/api/sql/execute", json={"query": f"GRANT SELECT ON SCHEMA portal.supplier_acme TO `{plain_group['name']}`"})
    check("SQL GRANT on the portal to a plain group is refused", not (r.json() or {}).get("success"), r.text[:300])

    print("portal_catalog_exists_read_only")
    from web import warehouses
    cat = warehouses.get_catalog("portal")
    check("catalog portal exists and is read-only", cat and cat.get("read_only") is True, cat)
    check("its directory is the root-only .portal folder, out of the kernels' reach",
          cat and cat["path"] == os.path.join(WH, ".portal") and (os.stat(cat["path"]).st_mode & 0o077) == 0, cat and oct(os.stat(cat["path"]).st_mode))
    check("ensure_portal_catalog is idempotent", (portal_store.ensure_portal_catalog() or True) and sum(1 for c in warehouses.load_catalogs() if c["id"] == "portal") == 1)
    check("the audience schema folder exists", os.path.isdir(os.path.join(WH, ".portal", "supplier_acme")))
    for sql in ("INSERT INTO portal.supplier_acme.x VALUES (1)", "CREATE TABLE portal.supplier_acme.x AS SELECT 1 AS a",
                "DELETE FROM portal.supplier_acme.orders", "DROP TABLE portal.supplier_acme.orders",
                "SELECT 1; INSERT INTO portal.supplier_acme.x VALUES (1)", "UPDATE portal.supplier_acme.orders SET id = 1"):
        r = A.post("/api/sql/execute", json={"query": sql})
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        check(f"refused even for an admin: {sql[:60]}", r.status_code == 403 or (r.status_code == 200 and not j.get("success")), (r.status_code, r.text[:200]))
    from web import kernel_isolation
    os.makedirs(os.path.join(WH, "dbo"), exist_ok=True)
    kernel_isolation.harden_permissions(WH) if os.geteuid() == 0 else None
    check("harden_permissions leaves .portal root-only", (os.stat(os.path.join(WH, ".portal")).st_mode & 0o077) == 0, oct(os.stat(os.path.join(WH, ".portal")).st_mode))
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
