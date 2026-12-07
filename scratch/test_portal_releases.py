#!/usr/bin/env python3
"""The release flow of the supplier portal (web/portal_release.py), against a throwaway WAREHOUSE_DIR: draft -> submit (frozen dry-build
profile) -> four-eyes approval by the approver team (never the preparer, membership checked at decision time, first decision wins)
-> first build -> published; profile drift on a rebuild -> needs_reapproval with a diff, nothing published; withdrawal; audit rows.
    ci/run_test.sh portal_releases"""
import os, re, sqlite3, sys, tempfile, threading, time
TMP = tempfile.mkdtemp(prefix="prel_")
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
FAIL = []
WH = os.environ["WAREHOUSE_DIR"]


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


try:
    import duckrun
    import pyarrow as pa
    from deltalake import DeltaTable, write_deltalake
    from fastapi.testclient import TestClient
    from web import app as app_module, auth, groups, portal_admin, portal_build, portal_store, workflow
    from web import portal_release as rel
    from web.governance import policies, row_filters, tags

    def client(user):
        c = TestClient(app_module.app, client=("203.0.113.50", 4000))
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(user))
        return c

    def conn():
        return duckrun.connect(WH, read_only=False)

    def events(ds_id):
        return [a["event"] for a in portal_store.audit_rows(dataset=ds_id)]

    def wait_state(ds_id, want, timeout=90):
        end = time.time() + timeout
        while time.time() < end:
            if portal_store.get_dataset(ds_id)["state"] == want and workflow.running_count(portal_build.job_id_for(ds_id)) == 0:
                return True
            time.sleep(0.5)
        return False

    def raises(fn, exc):
        try:
            fn()
        except exc:
            return True
        except Exception as e:
            print("    (raised", type(e).__name__, str(e)[:200], ")")
            return False
        return False

    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    admin2 = auth.create_user("admin2", "admin2pass1", "Second admin", role="admin")
    appr1 = auth.create_user("appr1", "approverpw1", "Approver One", role="release_approver")
    appr2 = auth.create_user("appr2", "approverpw2", "Approver Two", role="release_approver")
    team = groups.create_group("release approvers", "", "admin")
    portal_admin.set_approver_team(team["id"], "admin")
    groups.add_members(team["id"], [admin["id"], appr1["id"], appr2["id"]], "admin")
    A, A2, P1, P2 = client(admin), client(admin2), client(appr1), client(appr2)

    os.makedirs(os.path.join(WH, "dbo"), exist_ok=True)
    SRC_PATH = os.path.join(WH, "dbo", "orders")
    write_deltalake(SRC_PATH, pa.table({"id": [1, 2, 3, 4], "supplier": ["acme", "acme", "beta", "acme"], "amount": [10.0, 20.0, 30.0, 40.0],
                                        "contact_email": ["a@acme.test", "b@acme.test", "c@beta.test", "d@acme.test"]}))
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="contact_email", tag_key="pii", tag_value="email")
    mask = policies.create_policy({"name": "Hash PII", "tag_key": "pii", "mask_type": "hash", "except_roles": ["admin"]}, "admin")
    tags.create_definition("supplier_scoped", "rows per supplier")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", tag_key="supplier_scoped", tag_value="")
    row_filters.create_row_policy({"name": "Per supplier", "tag_key": "supplier_scoped", "filter_column": "supplier", "filter_mode": "attribute",
                                   "attribute_key": "supplier", "except_roles": ["admin"]}, "admin")
    acme = portal_admin.create_audience("supplier_acme", "", "admin")
    row_filters.set_attribute_values("group", acme["id"], "supplier", ["acme"], "admin")
    groups.grant("table", "warehouse.dbo.orders", f"group:{acme['id']}", "SELECT", "admin")
    SRC = "SELECT id, supplier, amount, contact_email FROM warehouse.dbo.orders"
    ds = portal_store.create_dataset({"name": "orders", "audience_group_id": acme["id"], "source_sql": SRC,
                                      "columns": ["id", "supplier", "amount", "contact_email"]}, admin)
    DID = ds["id"]

    print("happy_path")
    r = A.post(f"/api/portal/datasets/{DID}/submit")
    d = portal_store.get_dataset(DID)
    check("submit answers 200 and the release is pending_review", r.status_code == 200 and d["state"] == "pending_review", (r.status_code, r.text[:300]))
    check("...with a frozen profile and its hash", d["pending_hash"] and d["pending_profile"] and d["pending_profile"]["rows"] == 3, d.get("pending_profile"))
    check("...and the preparer recorded", d["submitted_by"] == "admin")
    check("submitting again is 409", A.post(f"/api/portal/datasets/{DID}/submit").status_code == 409)
    r = P1.get("/api/portal/review")
    check("the approver team sees it in the review list", r.status_code == 200 and [x["id"] for x in r.json()["releases"]] == [DID], r.text[:300])
    r = P1.get(f"/api/portal/review/{DID}")
    j = r.json() if r.status_code == 200 else {}
    check("the review page shows the profile (columns, tags, masks, row filters)", r.status_code == 200 and j.get("profile", {}).get("columns")
          and j["profile"]["tags"]["contact_email"] == {"pii": "email"} and j["profile"]["masks"] and j["profile"]["row_filters"], j)
    r = P1.post(f"/api/portal/review/{DID}/approve", json={"gdpr_ref": "GDPR-2026-014"})
    check("a team member approves with a GDPR reference", r.status_code == 200, (r.status_code, r.text[:300]))
    check("...the first build publishes it", wait_state(DID, "published"), portal_store.get_dataset(DID)["state"])
    d = portal_store.get_dataset(DID)
    check("the approval is recorded (who, GDPR reference, approved profile)", d["decided_by"] == "appr1" and d["gdpr_ref"] == "GDPR-2026-014"
          and d["approved_hash"] and not d["pending_hash"], d)
    ev = events(DID)
    order = [e for e in ev if e in ("submitted", "approved", "build_ok", "published")]
    check("audit rows submitted, approved, build_ok, published in that order", order[:4] == ["submitted", "approved", "build_ok", "published"], ev)
    ap = [a for a in portal_store.audit_rows(dataset=DID) if a["event"] == "approved"][0]
    check("the approval row carries the GDPR reference and the profile hash", ap["gdpr_ref"] == "GDPR-2026-014" and ap["profile_hash"] == d["approved_hash"]
          and ap["actor_name"] == "appr1", ap)
    v_pub = DeltaTable(portal_store.copy_location(d)).version()

    print("preparer_cannot_approve / non_member_cannot_approve")
    ds2 = portal_store.create_dataset({"name": "orders2", "audience_group_id": acme["id"], "source_sql": "SELECT id, amount FROM warehouse.dbo.orders",
                                       "columns": ["id", "amount"]}, admin)
    D2 = ds2["id"]
    A.post(f"/api/portal/datasets/{D2}/submit")
    r = A.post(f"/api/portal/review/{D2}/approve", json={"gdpr_ref": "G-1"})
    check("the preparer (an admin in the team) gets 403", r.status_code == 403, (r.status_code, r.text[:200]))
    check("...and the state is unchanged", portal_store.get_dataset(D2)["state"] == "pending_review")
    check("the preparer cannot approve through the module either", raises(lambda: rel.approve(D2, admin, "G-1"), rel.ReleaseForbidden))
    r = A2.post(f"/api/portal/review/{D2}/approve", json={"gdpr_ref": "G-1"})
    check("an admin outside the team gets 403", r.status_code == 403, (r.status_code, r.text[:200]))
    groups.remove_member(team["id"], appr2["id"], "admin")
    r = P2.post(f"/api/portal/review/{D2}/approve", json={"gdpr_ref": "G-1"})
    check("a member removed from the team since the submission gets 403", r.status_code == 403, (r.status_code, r.text[:200]))
    check("...and an approver outside the team sees no review list", P2.get("/api/portal/review").status_code == 403)
    groups.add_members(team["id"], [appr2["id"]], "admin")
    check("a plain user gets 403 on the review", client(auth.create_user("u1", "userpass12", "U")).get("/api/portal/review").status_code == 403)

    print("gdpr_ref_rules")
    for ref in ("", "   ", "x" * 201):
        r = P1.post(f"/api/portal/review/{D2}/approve", json={"gdpr_ref": ref})
        check(f"GDPR reference of length {len(ref)} is refused with 400", r.status_code == 400, (r.status_code, r.text[:200]))
    check("...state still pending_review", portal_store.get_dataset(D2)["state"] == "pending_review")
    r = P1.post(f"/api/portal/review/{D2}/reject", json={"reason": ""})
    check("a rejection needs a reason", r.status_code == 400, r.status_code)
    r = P1.post(f"/api/portal/review/{D2}/reject", json={"reason": "column amount is not in the contract"})
    check("a rejection with a reason returns the release to draft", r.status_code == 200 and portal_store.get_dataset(D2)["state"] == "draft", (r.status_code, r.text[:200]))
    rj = [a for a in portal_store.audit_rows(dataset=D2) if a["event"] == "rejected"]
    check("...audited with the reason", rj and rj[-1]["detail"]["reason"] == "column amount is not in the contract", rj)

    print("concurrent_decisions_one_409")
    A.post(f"/api/portal/datasets/{D2}/submit")
    outcomes, barrier = [], threading.Barrier(2)

    def decide(who):
        barrier.wait()
        try:
            rel.approve(D2, who, "GDPR-2026-099"); outcomes.append("ok")
        except rel.ReleaseConflict:
            outcomes.append("409")
        except Exception as e:
            outcomes.append(f"{type(e).__name__}: {e}")
    ts = [threading.Thread(target=decide, args=(u,)) for u in (appr1, appr2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    check("two approvals at once: exactly one success and one conflict", sorted(outcomes) == ["409", "ok"], outcomes)
    check("...one approval audit row", sum(1 for a in portal_store.audit_rows(dataset=D2) if a["event"] == "approved") == 1)
    wait_state(D2, "published")
    r = P1.post(f"/api/portal/review/{D2}/approve", json={"gdpr_ref": "late"})
    check("a decision on a release that is no longer pending is 409", r.status_code == 409, r.status_code)

    print("edit_returns_to_draft")
    ds3 = portal_store.create_dataset({"name": "orders3", "audience_group_id": acme["id"], "source_sql": "SELECT id FROM warehouse.dbo.orders",
                                       "columns": ["id"]}, admin)
    A.post(f"/api/portal/datasets/{ds3['id']}/submit")
    r = A.put(f"/api/portal/datasets/{ds3['id']}", json={"row_cap": 50})
    d3 = portal_store.get_dataset(ds3["id"])
    check("editing a pending release sets draft and clears the frozen profile", r.status_code == 200 and d3["state"] == "draft" and not d3["pending_hash"]
          and not d3["pending_profile"], d3)

    print("drift_needs_reapproval")

    def rebuild_and_check(label, kind, column):
        before_v = DeltaTable(portal_store.copy_location(portal_store.get_dataset(DID))).version()
        out = portal_build.run_task(DID, conn())
        d = portal_store.get_dataset(DID)
        check(f"{label}: the rebuild writes nothing new", DeltaTable(portal_store.copy_location(d)).version() == before_v and out["status"] == "blocked", out)
        check(f"{label}: the release is needs_reapproval (the copy is not served)", d["state"] == "needs_reapproval", d["state"])
        r = P1.get(f"/api/portal/review/{DID}")
        diff = r.json().get("diff", []) if r.status_code == 200 else []
        check(f"{label}: the review shows a {kind} entry for {column}", any(e["kind"] == kind and e.get("column") == column for e in diff), diff)
        check(f"{label}: it is in the review list", DID in [x["id"] for x in P1.get("/api/portal/review").json()["releases"]])
        check(f"{label}: needs_reapproval is audited", events(DID)[-1] == "needs_reapproval", events(DID)[-3:])
        r = P2.post(f"/api/portal/review/{DID}/approve", json={"gdpr_ref": f"GDPR-{kind}"})
        check(f"{label}: approving publishes the new profile", r.status_code == 200 and wait_state(DID, "published")
              and DeltaTable(portal_store.copy_location(portal_store.get_dataset(DID))).version() > before_v, (r.status_code, r.text[:200]))

    t = DeltaTable(SRC_PATH).to_pyarrow_table()
    write_deltalake(SRC_PATH, t.set_column(t.schema.get_field_index("amount"), "amount", pa.array([str(x) for x in t["amount"].to_pylist()])),
                    mode="overwrite", schema_mode="overwrite")
    rebuild_and_check("a column type change", "type_changed", "amount")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="supplier", tag_key="pii", tag_value="name")
    rebuild_and_check("a column tagged pii", "tag_added", "supplier")
    policies.delete_policy(mask["id"], "admin")
    rebuild_and_check("the mask deleted", "mask_removed", "contact_email")

    print("row_count_not_drift")
    t = DeltaTable(SRC_PATH).to_pyarrow_table()
    write_deltalake(SRC_PATH, pa.table({"id": [9], "supplier": ["acme"], "amount": ["99.0"], "contact_email": ["z@acme.test"]}).cast(t.schema), mode="append")
    before = DeltaTable(portal_store.copy_location(portal_store.get_dataset(DID))).version()
    out = portal_build.run_task(DID, conn())
    check("more source rows: the rebuild publishes (rows are not drift)", out["status"] == "ok" and out["rows"] == 4 and portal_store.get_dataset(DID)["state"] == "published", out)
    check("...as a new version", DeltaTable(portal_store.copy_location(portal_store.get_dataset(DID))).version() > before)

    print("profile_diff")
    base = portal_store.get_dataset(DID)["approved_profile"]
    changed = {**base, "downloadable": not base["downloadable"], "row_filters": []}
    kinds = {e["kind"] for e in rel.profile_diff(base, changed)}
    check("a setting change and a row filter change are listed", {"setting_changed", "filter_changed"} <= kinds, kinds)
    check("an identical profile has no diff", rel.profile_diff(base, dict(base)) == [])

    print("reports")
    for i, (fmt, n) in enumerate((("csv", 4), ("xlsx", 4), ("csv", 2))):
        portal_store.audit(auth.get_user_by_username("admin"), "export", audience=acme["id"], dataset=DID,
                           detail={"app": "dash_x", "widget": "w1", "format": fmt, "rows": n})
    r = A.get("/api/portal/reports/audiences")
    j = r.json() if r.status_code == 200 else {}
    aud = next((a for a in j.get("audiences", []) if a["id"] == acme["id"]), {})
    cur = next((d for d in aud.get("datasets", []) if d["id"] == DID), {})
    check("the audience report lists what acme receives now", r.status_code == 200 and cur.get("name") == "orders" and cur.get("state") == "published", (r.status_code, r.text[:400]))
    check("...approved by the second approver under the last GDPR reference", cur.get("approved_by") == "appr2" and cur.get("gdpr_ref") == "GDPR-mask_removed", cur)
    check("...since when (the last publication)", cur.get("since") and cur["since"] <= time.time(), cur)
    check("...and not the withdrawn or draft ones", all(d["state"] == "published" for d in aud.get("datasets", [])), aud.get("datasets"))
    r = P1.get(f"/api/portal/reports/datasets/{DID}")
    j = r.json() if r.status_code == 200 else {}
    apps_ = j.get("approvals", [])
    check("the dataset report lists every approval (the first and three re-approvals)", r.status_code == 200 and len(apps_) == 4
          and [a["approved_by"] for a in apps_] == ["appr1", "appr2", "appr2", "appr2"], (r.status_code, [a.get("approved_by") for a in apps_]))
    check("...with the profile diff between consecutive approvals", len(apps_) == 4 and apps_[0]["diff"] == []
          and any(e["kind"] == "type_changed" for e in apps_[1]["diff"]) and any(e["kind"] == "tag_added" for e in apps_[2]["diff"])
          and any(e["kind"] == "mask_removed" for e in apps_[3]["diff"]), [a.get("diff") for a in apps_])
    check("...and the full history of events", [e for e in [h["event"] for h in j.get("history", [])] if e in ("submitted", "approved", "needs_reapproval")][:2] == ["submitted", "approved"], j.get("history", [])[:3])
    r = A.get("/api/portal/reports/downloads", params={"audience": acme["id"]})
    j = r.json() if r.status_code == 200 else {}
    tot = {(t["dataset"], t["format"]): (t["downloads"], t["rows"]) for t in j.get("totals", [])}
    check("the downloads report counts the exports per dataset and format", tot.get((DID, "csv")) == (2, 6) and tot.get((DID, "xlsx")) == (1, 4), (r.status_code, j))
    r = A.get("/api/portal/reports/downloads", params={"audience": acme["id"], "from": int(time.time()) + 3600})
    check("...within the period asked for", r.status_code == 200 and r.json().get("totals") == [], r.text[:200])
    plain_c = client(auth.get_user_by_username("u1"))
    check("a plain user gets 403 on the reports", all(plain_c.get(u).status_code == 403 for u in ("/api/portal/reports/audiences", f"/api/portal/reports/datasets/{DID}", "/api/portal/reports/downloads")))
    check("an approver gets 200 on all three", all(P1.get(u).status_code == 200 for u in ("/api/portal/reports/audiences", f"/api/portal/reports/datasets/{DID}", "/api/portal/reports/downloads")))
    ds_x = portal_store.create_dataset({"name": "orders_x", "audience_group_id": acme["id"], "source_sql": "SELECT id FROM warehouse.dbo.orders", "columns": ["id"]}, admin)
    A.post(f"/api/portal/datasets/{ds_x['id']}/submit")
    P1.post(f"/api/portal/review/{ds_x['id']}/approve", json={"gdpr_ref": '=HYPERLINK("http://evil.example","x")'})
    wait_state(ds_x["id"], "published")
    r = A.get("/api/portal/reports/audiences", params={"format": "csv"})
    check("the CSV export of a report is a download", r.status_code == 200 and r.headers.get("content-type", "").startswith("text/csv"), (r.status_code, r.headers.get("content-type")))
    check("...whose formula-like cells are escaped", "'=HYPERLINK" in r.text and ',=HYPERLINK' not in r.text and '"=HYPERLINK' not in r.text, r.text[:400])
    iso = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    import csv as _csv, io as _io
    since = [row["since"] for row in _csv.DictReader(_io.StringIO(r.text)) if row["since"]]
    check("the audiences CSV gives 'since' as ISO 8601 UTC", since and all(iso.match(v) for v in since), since)
    hist = [row["ts"] for row in _csv.DictReader(_io.StringIO(A.get(f"/api/portal/reports/datasets/{DID}", params={"format": "csv"}).text))]
    check("the dataset history CSV gives 'ts' as ISO 8601 UTC", hist and all(iso.match(v) for v in hist), hist[:3])
    check("the other reports export as CSV too", A.get(f"/api/portal/reports/datasets/{DID}", params={"format": "csv"}).headers.get("content-type", "").startswith("text/csv")
          and A.get("/api/portal/reports/downloads", params={"format": "csv"}).headers.get("content-type", "").startswith("text/csv"))

    print("withdraw")
    r = P1.post(f"/api/portal/datasets/{DID}/withdraw", json={"reason": ""})
    check("withdrawal needs a reason", r.status_code == 400, r.status_code)
    r = P1.post(f"/api/portal/datasets/{DID}/withdraw", json={"reason": "supplier contract ended"})
    d = portal_store.get_dataset(DID)
    check("a team member (release_approver) withdraws a published release", r.status_code == 200 and d["state"] == "withdrawn", (r.status_code, r.text[:200]))
    check("...the copy is gone at once", not os.path.exists(portal_store.copy_location(d)) and portal_build.copy_state(d) == "missing")
    check("...the managed job is removed", workflow.get_job(portal_build.job_id_for(DID)) is None)
    check("...audited with the reason", [a for a in portal_store.audit_rows(dataset=DID) if a["event"] == "withdrawn"][-1]["detail"]["reason"] == "supplier contract ended")
    check("withdrawing again is 409", P1.post(f"/api/portal/datasets/{DID}/withdraw", json={"reason": "again"}).status_code == 409)
    r = A.post(f"/api/portal/datasets/{D2}/withdraw", json={"reason": "admin decision"})
    check("an admin withdraws too", r.status_code == 200 and portal_store.get_dataset(D2)["state"] == "withdrawn", (r.status_code, r.text[:200]))
    check("a plain user cannot", client(auth.get_user_by_username("u1")).post(f"/api/portal/datasets/{ds3['id']}/withdraw", json={"reason": "x"}).status_code == 403)
    check("a release_approver cannot submit (admin only)", P1.post(f"/api/portal/datasets/{ds3['id']}/submit").status_code == 403)

    print("withdrawn_name_reused")
    import sqlite3, threading
    from web import portal_apps
    LOC = portal_store.copy_location({"audience_group_id": acme["id"], "name": "again"})
    again = {"name": "again", "audience_group_id": acme["id"], "source_sql": "SELECT id, amount FROM warehouse.dbo.orders", "columns": ["id", "amount"]}

    def release(did):
        ok = A.post(f"/api/portal/datasets/{did}/submit").status_code == 200 and P1.post(f"/api/portal/review/{did}/approve", json={"gdpr_ref": "G-1"}).status_code == 200
        return ok and wait_state(did, "published")
    old = portal_store.create_dataset(again, admin)
    check("a name in use is refused", A.post("/api/portal/datasets", json=again).status_code == 400)
    check("(the first dataset is published)", release(old["id"]) and os.path.isdir(LOC))

    def build_and_meanwhile(did, act):
        """A build of `did` that has computed its result when `act` happens, and only then goes on to write."""
        real, computed, go, out = portal_build.compute, threading.Event(), threading.Event(), {}

        def held(d, cn):
            res = real(d, cn)
            if d["id"] == did and threading.current_thread().name == "held-build":
                computed.set(); go.wait(60)
            return res
        portal_build.compute = held
        t = threading.Thread(target=lambda: out.update(portal_build.run_task(did, conn())), name="held-build")
        try:
            t.start(); assert computed.wait(60), "the build never computed"
            act(); go.set(); t.join(60)
        finally:
            go.set(); portal_build.compute = real
        return out

    out = build_and_meanwhile(old["id"], lambda: rel.withdraw(old["id"], admin, "ended"))
    check("a build that was running when its dataset was withdrawn writes nothing back", out.get("status") == "blocked" and not os.path.exists(LOC), (out, os.path.exists(LOC)))
    n_builds = portal_build._builds(old["id"], ok_only=True)["id"]
    r = A.post("/api/portal/datasets", json=again)
    new = (r.json().get("dataset") or r.json()) if r.status_code == 200 else {}
    check("after the withdrawal the name can be used again, by a new dataset in draft", r.status_code == 200 and new.get("id") not in (None, old["id"])
          and portal_store.get_dataset(new["id"])["state"] == "draft", (r.status_code, r.text[:200]))
    check("...but not twice", A.post("/api/portal/datasets", json=again).status_code == 400)
    check("the withdrawn one stays, withdrawn, with its approval", portal_store.get_dataset(old["id"])["state"] == "withdrawn" and portal_store.get_dataset(old["id"])["gdpr_ref"] == "G-1")
    dash = {"id": "dash_again", "pages": [{"id": "p"}], "portal": {"audiences": [acme["id"]]},
            "widgets": [{"id": "w", "type": "table", "title": "t", "query": "SELECT id FROM ds.again"}]}
    check("a released app is not visible while the new one is a draft", not portal_apps._visible(dash, acme["id"]))
    check("the new one needs its own approval and build", release(new["id"]))
    check("then the app shows the new dataset, not the withdrawn one", portal_apps._visible(dash, acme["id"])
          and portal_apps._datasets_of(dash, acme["id"])["again"]["id"] == new["id"])
    check("...whichever comes first in the list", (lambda real: (setattr(portal_store, "list_datasets", lambda a=None: list(reversed(real(a)))),
          portal_apps._datasets_of(dash, acme["id"])["again"]["id"] == new["id"], setattr(portal_store, "list_datasets", real))[1])(portal_store.list_datasets))
    check("the withdrawn one never counts as having a copy (the folder is the new one's)", portal_build.copy_state(portal_store.get_dataset(old["id"])) == "missing"
          and portal_build.copy_state(portal_store.get_dataset(new["id"])) == "ok")
    v = DeltaTable(LOC).version()
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'withdrawn' WHERE id = ?", (new["id"],)); c.execute("UPDATE portal_datasets SET state = 'published' WHERE id = ?", (old["id"],))

    def swap_back():
        with sqlite3.connect(portal_store.db_path()) as c:
            c.execute("UPDATE portal_datasets SET state = 'withdrawn' WHERE id = ?", (old["id"],)); c.execute("UPDATE portal_datasets SET state = 'published' WHERE id = ?", (new["id"],))
    out = build_and_meanwhile(old["id"], swap_back)
    check("a late build of the withdrawn one never overwrites the new one's copy", out.get("status") == "blocked" and DeltaTable(LOC).version() == v
          and portal_build._builds(old["id"], ok_only=True)["id"] == n_builds, (out, DeltaTable(LOC).version(), v))
    out = build_and_meanwhile(new["id"], lambda: portal_store.update_dataset(new["id"], {"row_cap": 50}, admin))
    check("a build whose dataset was edited meanwhile writes nothing either", out.get("status") == "blocked" and DeltaTable(LOC).version() == v, out)
    check("renaming onto a live name is refused", raises(lambda: portal_store.update_dataset(ds3["id"], {"name": "again"}, admin), ValueError))
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
