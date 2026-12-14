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

    print("upgrade of a portal.db from before names could be reused")
    _db, _real = os.path.join(TMP, "old_portal.db"), portal_store.db_path
    with sqlite3.connect(_db) as c:
        c.execute("""CREATE TABLE portal_datasets (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, audience_group_id TEXT NOT NULL, source_sql TEXT NOT NULL, columns TEXT NOT NULL,
                row_cap INTEGER NOT NULL, schedule TEXT NOT NULL, downloadable INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'draft',
                submitted_by TEXT, submitted_at INTEGER, decided_by TEXT, decided_at INTEGER, gdpr_ref TEXT,
                approved_profile TEXT, approved_hash TEXT, pending_profile TEXT, pending_hash TEXT,
                created_by TEXT, created_at INTEGER NOT NULL, updated_at INTEGER, UNIQUE(audience_group_id, name))""")
        c.execute("ALTER TABLE portal_datasets ADD COLUMN reminded_at INTEGER")
        for i, st in (("ds_a", "withdrawn"), ("ds_b", "published")):
            c.execute("INSERT INTO portal_datasets (id, name, audience_group_id, source_sql, columns, row_cap, schedule, state, gdpr_ref, approved_hash, created_at, reminded_at)"
                      " VALUES (?, ?, 'g1', 'SELECT 1', '[\"x\"]', 10, '0 6 * * *', ?, 'G-9', 'h9', 5, 7)", (i, i, st))
        c.row_factory = sqlite3.Row
        before = [dict(r) for r in c.execute("SELECT * FROM portal_datasets ORDER BY id")]
    portal_store.db_path = lambda: _db
    try:
        import threading
        errs = []

        def _init():
            try:
                portal_store.init_portal_db()
            except Exception as e:
                errs.append(repr(e))
        ts = [threading.Thread(target=_init) for _ in range(6)]
        [t.start() for t in ts]; [t.join() for t in ts]
        portal_store.init_portal_db()
        with sqlite3.connect(_db) as c:
            c.row_factory = sqlite3.Row
            after = [dict(r) for r in c.execute("SELECT * FROM portal_datasets ORDER BY id")]
            check("every row and column survives, also when several processes upgrade at once", after == before and not errs, (errs, after))
            ins = "INSERT INTO portal_datasets (id, name, audience_group_id, source_sql, columns, row_cap, schedule, created_at) VALUES (?, ?, 'g1', 'x', '[]', 1, 'x', 1)"
            c.execute(ins, ("ds_c", "ds_a"))
            check("a withdrawn name is free", True)
            try:
                c.execute(ins, ("ds_d", "ds_b")); dup = True
            except sqlite3.IntegrityError:
                dup = False
            check("a live one is still unique, by the database itself", not dup)
    finally:
        portal_store.db_path = _real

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
    check("its directory is the .portal folder, closed to everybody but root and the portal's group (kernels too)",
          cat and cat["path"] == os.path.join(WH, ".portal") and (os.stat(cat["path"]).st_mode & 0o027) == 0, cat and oct(os.stat(cat["path"]).st_mode))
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
    check("harden_permissions keeps .portal so", (os.stat(os.path.join(WH, ".portal")).st_mode & 0o027) == 0 and os.stat(os.path.join(WH, ".portal")).st_gid in (29998, os.getegid()), oct(os.stat(os.path.join(WH, ".portal")).st_mode))

    print("part 2: building a copy as the audience")
    import json as _json
    import duckrun
    import pyarrow as pa
    from deltalake import DeltaTable, write_deltalake
    from web import portal_build, workflow
    from web.governance import gateway, policies, row_filters, tags
    os.makedirs(os.path.join(WH, "dbo"), exist_ok=True)
    write_deltalake(os.path.join(WH, "dbo", "orders"), pa.table({
        "id": [1, 2, 3, 4, 5], "supplier": ["acme", "acme", "acme", "beta", "beta"], "amount": [10.0, 20.0, 30.0, 40.0, 50.0],
        "contact_email": ["a1@acme.test", "a2@acme.test", "a3@acme.test", "b1@beta.test", "b2@beta.test"]}))
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="contact_email", tag_key="pii", tag_value="email")
    policies.create_policy({"name": "Hash PII", "tag_key": "pii", "mask_type": "hash", "except_roles": ["admin"]}, "admin")
    if "supplier_scoped" not in [t["tag_key"] for t in tags.list_definitions()]:
        tags.create_definition("supplier_scoped", "rows per supplier")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", tag_key="supplier_scoped", tag_value="")
    row_filters.create_row_policy({"name": "Per supplier", "tag_key": "supplier_scoped", "filter_column": "supplier", "filter_mode": "attribute",
                                   "attribute_key": "supplier", "except_roles": ["admin"]}, "admin")
    row_filters.set_attribute_values("group", acme["id"], "supplier", ["acme"], "admin")
    SRC = "SELECT id, supplier, amount, contact_email FROM warehouse.dbo.orders"
    d2 = portal_store.create_dataset({"name": "acme_orders", "audience_group_id": acme["id"], "source_sql": SRC,
                                      "columns": ["id", "supplier", "amount", "contact_email"]}, admin)

    def conn():
        c = duckrun.connect(WH, read_only=False)
        return c

    def approve(ds_id):
        """What the release flow (Task 9) does: freeze the dry build's profile as the approved one."""
        r = portal_build.compute(portal_store.get_dataset(ds_id), conn())
        with sqlite3.connect(portal_store.db_path()) as c:
            c.execute("UPDATE portal_datasets SET state = 'approved', approved_hash = ?, approved_profile = ? WHERE id = ?",
                      (r.profile_hash, _json.dumps(r.profile), ds_id))
        return r

    def last_build(ds_id):
        with sqlite3.connect(portal_store.db_path()) as c:
            c.row_factory = sqlite3.Row
            r = c.execute("SELECT * FROM portal_builds WHERE dataset_id = ? ORDER BY id DESC LIMIT 1", (ds_id,)).fetchone()
            return dict(r) if r else {}

    print("audience_without_grant_cannot_read_warehouse")
    r = portal_build.compute(portal_store.get_dataset(d2["id"]), conn())
    check("without a grant the build fails closed", r.error and r.table is None, r.error)
    check("...naming the table", "warehouse.dbo.orders" in (r.error or ""), r.error)
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'approved', approved_hash = 'x' WHERE id = ?", (d2["id"],))
    out = portal_build.run_task(d2["id"], conn())
    check("run_task records a failed build and writes nothing", out["status"] == "failed" and not os.path.exists(portal_store.copy_location(d2)), out)
    check("...and audits build_failed", any(a["event"] == "build_failed" for a in portal_store.audit_rows(dataset=d2["id"])))
    groups.grant("table", "warehouse.dbo.orders", f"group:{acme['id']}", "SELECT", "admin")
    r = portal_build.compute(portal_store.get_dataset(d2["id"]), conn())
    check("with GRANT SELECT ON TABLE for the audience group it computes", r.error is None and r.rows == 3, r.error)

    print("copy_equals_governed_result")
    approve(d2["id"])
    out = portal_build.run_task(d2["id"], conn())
    check("the build succeeds", out["status"] == "ok", out)
    loc = portal_store.copy_location(d2)
    copy = DeltaTable(loc).to_pyarrow_table().sort_by("id").to_pylist()
    gc = conn(); gateway.ensure_masks(gc)
    gov = gateway.govern_sql(SRC, portal_build.audience_principal(acme["id"]), con=gc.con.cursor())
    expected = gc.con.execute(gov.sql).to_arrow_table().sort_by("id").to_pylist()
    check("the copy holds exactly the governed result for the audience", copy == expected, (copy, expected))
    check("...only acme rows", {r["supplier"] for r in copy} == {"acme"} and len(copy) == 3, copy)
    check("...with contact_email masked", all(r["contact_email"] and "@" not in r["contact_email"] for r in copy), copy)
    eff = tags.effective_tags("portal", "supplier_acme", "acme_orders", ["contact_email", "amount"])
    check("the copy's contact_email carries the pii tag", eff["contact_email"].get("pii", {}).get("value") == "email", eff)
    check("...and amount carries none", eff["amount"] == {}, eff)
    b = last_build(d2["id"])
    check("a build row records rows, version, governance version, state and profile hashes",
          b.get("status") == "ok" and b.get("rows") == 3 and b.get("delta_version") is not None and b.get("gov_version") is not None
          and b.get("state_hash") and b.get("profile_hash"), b)
    check("the first successful build publishes", portal_store.get_dataset(d2["id"])["state"] == "published")
    ev = [a["event"] for a in portal_store.audit_rows(dataset=d2["id"])]
    check("build_ok then published are audited", "build_ok" in ev and ev.index("published") > ev.index("build_ok"), ev)
    check("the copy is ok right after its first build (setting its own tags does not make it stale)",
          portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "ok", portal_build.copy_state(portal_store.get_dataset(d2["id"])))
    tags.set_tag(catalog="portal", schema_name="supplier_acme", table_name="another_copy", column_name="c", tag_key="pii",
                 tag_value="email", actor="portal-build", source="propagated")
    check("another copy's tags (portal catalog) leave this copy ok", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "ok")
    tags.drop_object("portal", "supplier_acme", "another_copy", actor="portal-build")
    check("...and so does dropping them", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "ok")
    v_before = __import__("web.governance.store", fromlist=["x"]).get_version()
    portal_build.run_task(d2["id"], conn())
    check("a rebuild with the same tags does not bump the governance version", __import__("web.governance.store", fromlist=["x"]).get_version() == v_before)

    print("old_versions_gone")
    dt = DeltaTable(loc)
    check("the copy has a second version now", dt.version() >= 1, dt.version())
    try:
        DeltaTable(loc, version=0).to_pyarrow_table(); readable = True
    except Exception:
        readable = False
    check("version 0 has no readable data file any more (vacuumed)", not readable)
    on_disk = sorted(os.path.relpath(os.path.join(r, f), loc) for r, _, fs in os.walk(loc) for f in fs if f.endswith(".parquet"))
    check("only the current version's files exist on disk", on_disk == sorted(DeltaTable(loc).file_uris() and [os.path.relpath(u.replace("file://", ""), loc) for u in DeltaTable(loc).file_uris()]), on_disk)

    print("row_cap")
    portal_store.update_dataset(d2["id"], {"row_cap": 2}, admin)
    approve(d2["id"]) if False else None
    r = portal_build.compute(portal_store.get_dataset(d2["id"]), conn())
    check("3 matching rows above row_cap 2: the build fails", r.error and "row cap" in r.error.lower(), r.error)
    ver = DeltaTable(loc).version()
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'published' WHERE id = ?", (d2["id"],))
    out = portal_build.run_task(d2["id"], conn())
    check("...status failed, no new Delta version", out["status"] == "failed" and DeltaTable(loc).version() == ver, (out, DeltaTable(loc).version(), ver))
    portal_store.update_dataset(d2["id"], {"row_cap": 100000}, admin)

    print("admin_rights_not_used / managed_job_locked")
    approve(d2["id"])
    job = portal_build.sync_job(portal_store.get_dataset(d2["id"]))
    jid = f"portal_{d2['id']}"
    j = workflow.get_job(jid)
    check("the dataset's managed job exists with the dataset's schedule", j and j.get("schedule_cron") == "0 6 * * *" and j.get("managed_by") == "portal"
          and j.get("created_by") == "system", j)
    check("...with one materialize task for the dataset", j and [t["type"] for t in j["tasks"]] == ["materialize"] and j["tasks"][0]["parameters"]["dataset_id"] == d2["id"], j and j["tasks"])
    res = workflow.run_pipeline(jid, principal=gateway.principal_for(admin), conn=conn())
    check("the job run succeeds", res.get("status") == "SUCCESS", res)
    copy = DeltaTable(loc).to_pyarrow_table().to_pylist()
    check("run with an admin principal, the copy is still filtered and masked", {r["supplier"] for r in copy} == {"acme"} and all("@" not in r["contact_email"] for r in copy), copy)
    r = A.post("/api/jobs", json={**j, "name": "changed"})
    check("saving the managed job through the jobs API is 409", r.status_code == 409, (r.status_code, r.text[:200]))
    r = A.delete(f"/api/jobs/{jid}")
    check("deleting it through the jobs API is 409", r.status_code == 409, (r.status_code, r.text[:200]))
    check("...and it still exists", workflow.get_job(jid) is not None)
    r = A.post("/api/jobs", json={"name": "sneaky", "tasks": [{"id": "m", "type": "materialize", "parameters": {"dataset_id": d2["id"]}}]})
    check("a hand-made job with a materialize task is refused", r.status_code in (400, 409), (r.status_code, r.text[:200]))
    r = A.post("/api/jobs", json={"name": "sneaky2", "managed_by": "portal", "tasks": [{"id": "s", "type": "sql", "parameters": {"query": "SELECT 1"}}]})
    check("a client cannot mark a job as portal-managed", r.status_code in (400, 409) or not (workflow.get_job(r.json().get("id", "")) or {}).get("managed_by"), (r.status_code, r.text[:200]))
    check("the materialize task names the copy as its write target", workflow._task_write_targets(j["tasks"][0]) == ["portal.supplier_acme.acme_orders"])

    print("part 3: staleness, blocking, withdrawal")
    import time as _time

    def wait_rebuild(ds_id, want, timeout=90):
        end = _time.time() + timeout
        while _time.time() < end:
            if workflow.running_count(portal_build.job_id_for(ds_id)) == 0 and portal_build.copy_state(portal_store.get_dataset(ds_id)) == want:
                return True
            _time.sleep(0.5)
        return False

    def wait_idle(ds_id, timeout=90):
        end = _time.time() + timeout
        _time.sleep(0.5)
        while _time.time() < end and workflow.running_count(portal_build.job_id_for(ds_id)):
            _time.sleep(0.5)

    ds = portal_store.get_dataset(d2["id"])
    check("(the published copy starts ok)", ds["state"] == "published" and portal_build.copy_state(ds) == "ok", (ds["state"], portal_build.copy_state(ds)))
    check("an ok copy queues nothing", d2["id"] not in portal_build.portal_watch_tick())

    print("policy_change_blocks_copy")
    pol = next(p for p in policies.list_policies() if p["name"] == "Hash PII")
    policies.update_policy(pol["id"], {"description": "reviewed"}, "admin")
    check("after a policy edit the copy is stale", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "stale")
    queued = portal_build.portal_watch_tick()
    check("portal_watch_tick queues the dataset's job", d2["id"] in queued, queued)
    check("...once (no second start while it runs or for the same state)", d2["id"] not in portal_build.portal_watch_tick())
    check("after the rebuild the copy is ok again", wait_rebuild(d2["id"], "ok"), portal_build.copy_state(portal_store.get_dataset(d2["id"])))

    print("grant_revoke_blocks_copy")
    v0 = __import__("web.governance.store", fromlist=["x"]).get_version()
    groups.revoke("table", "warehouse.dbo.orders", f"group:{acme['id']}", "admin")
    check("(revoking a grant does not move the governance version)", __import__("web.governance.store", fromlist=["x"]).get_version() == v0)
    check("revoking the audience's table grant makes the copy stale", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "stale")
    check("...the watcher queues a rebuild", d2["id"] in portal_build.portal_watch_tick())
    wait_idle(d2["id"])
    b = last_build(d2["id"])
    check("...which fails closed", b.get("status") == "failed" and "warehouse.dbo.orders" in (b.get("error") or ""), b)
    check("...so the copy stays stale (blocked, never served)", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "stale")
    check("...and the same state is not retried every tick", d2["id"] not in portal_build.portal_watch_tick())
    groups.grant("table", "warehouse.dbo.orders", f"group:{acme['id']}", "SELECT", "admin")
    check("re-granting restores exactly the rules the copy was built under: it is ok again without a rebuild",
          portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "ok" and d2["id"] not in portal_build.portal_watch_tick())

    print("attribute_change_blocks_copy")
    row_filters.set_attribute_values("group", acme["id"], "supplier", ["acme", "beta"], "admin")
    check("changing the group's attribute values makes the copy stale", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "stale")
    row_filters.set_attribute_values("group", acme["id"], "supplier", ["acme"], "admin")
    portal_build.portal_watch_tick(); wait_rebuild(d2["id"], "ok")

    print("source edit")
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET source_sql = ? WHERE id = ?", (SRC + " WHERE amount > 0", d2["id"]))
    check("a changed source SQL makes the copy stale", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "stale")
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET source_sql = ? WHERE id = ?", (SRC, d2["id"]))

    print("path_read_refused (final review)")
    bob = auth.create_user("bob_internal", "bobpassword1", "Bob", role="user")
    BC = client(bob)
    copy_dir = portal_store.copy_location(portal_store.get_dataset(d2["id"]))
    for q in (f"SELECT * FROM delta_scan('{copy_dir}')", f"SELECT * FROM read_parquet('{copy_dir}/*.parquet')",
              f"SELECT * FROM read_parquet('file://{copy_dir}/*.parquet')", f"SELECT * FROM glob('{portal_store.catalog_path()}/*')",
              f"SELECT * FROM read_parquet('{portal_store.catalog_path()}/*/*/*.parquet')"):
        j = BC.post("/api/sql/execute", json={"query": q}).json()
        check(f"a studio user cannot read a copy by its path: {q[14:60]}...", not (j.get("success") and j.get("rows")), str(j)[:200])
    j = A.post("/api/sql/execute", json={"query": f"SELECT count(*) AS n FROM delta_scan('{copy_dir}')"}).json()
    check("an admin still can (admins see every catalog)", j.get("success") is True, str(j)[:200])

    print("withdraw_drops_copy")
    loc = portal_store.copy_location(d2)
    check("(the copy is on disk)", os.path.isdir(loc))
    portal_build.drop_copy(portal_store.get_dataset(d2["id"]), admin, "contract ended")
    check("drop_copy removes the table directory", not os.path.exists(loc))
    check("copy_state is missing", portal_build.copy_state(portal_store.get_dataset(d2["id"])) == "missing")
    w = [a for a in portal_store.audit_rows(dataset=d2["id"]) if a["event"] == "withdrawn"]
    check("an audit row 'withdrawn' carries the reason", w and (w[-1]["detail"] or {}).get("reason") == "contract ended", w)
    check("the copy's tags are gone too", tags.effective_tags("portal", "supplier_acme", "acme_orders", ["contact_email"])["contact_email"] == {})

    print("audience_delete")
    gamma = portal_admin.create_audience("supplier_gamma", "", "admin")
    inv = portal_admin.invite(gamma["id"], "g.user", "G", "admin")
    gtok = auth.create_access_token(auth.get_user_by_id(inv["user"]["id"]))
    groups.grant("table", "warehouse.dbo.orders", f"group:{gamma['id']}", "SELECT", "admin")
    d3 = portal_store.create_dataset({"name": "g_orders", "audience_group_id": gamma["id"], "source_sql": "SELECT id, amount FROM warehouse.dbo.orders",
                                      "columns": ["id", "amount"]}, admin)
    approve(d3["id"]); portal_build.sync_job(portal_store.get_dataset(d3["id"]))
    check("(gamma's copy is built)", portal_build.run_task(d3["id"], conn())["status"] == "ok" and os.path.isdir(portal_store.copy_location(d3)))
    gloc, gschema = portal_store.copy_location(d3), os.path.join(portal_store.catalog_path(), "supplier_gamma")
    r = A.delete(f"/api/groups/{gamma['id']}")
    check("the groups route refuses an audience (it would skip the portal's cleanup) and says where to delete it", r.status_code == 409 and "Supplier portal" in r.text, (r.status_code, r.text[:200]))
    check("...and nothing changed: the audience, its copy, release, grant and the supplier's session are all still there",
          (groups.get_group(gamma["id"]) or {}).get("kind") == "audience" and os.path.isdir(gloc) and portal_store.get_dataset(d3["id"])["state"] == "published"
          and groups.list_grants("schema", "portal.supplier_gamma") != [] and auth.session_user(gtok, surface="portal") is not None)
    try:
        groups.delete_group(gamma["id"], "admin"); refused = False
    except groups.MembershipConflict:
        refused = True
    check("...also for code that calls groups.delete_group directly", refused and groups.get_group(gamma["id"]) is not None)
    plain = groups.create_group("just a group", "", "admin")
    check("an ordinary group is still deleted there", A.delete(f"/api/groups/{plain['id']}").status_code == 200 and groups.get_group(plain["id"]) is None)
    r = A.delete(f"/api/portal/audiences/{gamma['id']}")
    check("an admin deletes the audience", r.status_code == 200, (r.status_code, r.text[:200]))
    check("every copy is dropped", not os.path.exists(gloc) and not os.path.exists(gschema))
    check("the dataset is withdrawn and its managed job removed", portal_store.get_dataset(d3["id"])["state"] == "withdrawn" and workflow.get_job(portal_build.job_id_for(d3["id"])) is None)
    check("the schema grant is gone", groups.list_grants("schema", "portal.supplier_gamma") == [])
    check("the member's session is revoked", auth.session_user(gtok, surface="portal") is None)
    gu = auth.get_user_by_id(inv["user"]["id"])
    check("the member is deactivated but kept for the audit trail", gu and gu["is_active"] == 0 and not gu.get("deleted_at"), gu)
    check("the deletion is audited", any(a["event"] == "audience_deleted" for a in portal_store.audit_rows(audience=gamma["id"])))
    check("deleting it is admin-only", pw.delete(f"/api/portal/audiences/{acme['id']}").status_code == 403)
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
