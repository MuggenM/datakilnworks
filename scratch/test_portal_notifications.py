#!/usr/bin/env python3
"""Signpost notifications of the supplier portal (web/portal_notify.py), against a throwaway WAREHOUSE_DIR, with the three delivery
functions (email_reports.send_email, slack_integration.send_notification, webhook_alerts.send_webhook) replaced by recorders:
every message carries only event, release, audience, preparer and a link (never a column name, the GDPR reference, the profile
hash or a cell value: email, Slack and Teams are third-party services); a failed delivery is audited by its error class and changes
no state; a reminder after 3 days pending, once a day; decisions go to the preparer.
    ci/run_test.sh portal_notifications"""
import json, os, sqlite3, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="pnot_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR", "PORTAL",
          "PORTAL_REMINDER_DAYS"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
os.environ["STUDIO_PUBLIC_URL"] = "https://studio.example.test"
os.environ["WH_STARTER_ENDPOINT"] = os.environ["WH_ANALYTICS_ENDPOINT"] = os.environ["WH_ETL_ENDPOINT"] = "http://127.0.0.1:9"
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
    from deltalake import write_deltalake
    from fastapi.testclient import TestClient
    from web import app as app_module, auth, email_reports, groups, portal_admin, portal_build, portal_notify, portal_store, slack_integration, webhook_alerts
    from web.governance import policies, tags

    SENT = []
    MODE = {"fail": False}

    def rec(kind):
        def f(*a, **k):
            SENT.append({"kind": kind, "args": a, "kwargs": k})
            if MODE["fail"]:
                raise ConnectionRefusedError("smtp.internal.example: connection refused for user GDPR-2026-777")
            return {"success": True}
        return f
    email_reports.send_email = rec("email")
    slack_integration.send_notification = rec("slack")
    webhook_alerts.send_webhook = rec("webhook")

    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    prep = auth.create_user("maria@corp.example", "mariapass12", "Maria", role="admin")
    team = groups.create_group("approvers", "", "admin"); portal_admin.set_approver_team(team["id"], "admin")
    acme = portal_admin.create_audience("supplier_acme", "", "admin")
    os.makedirs(os.path.join(WH, "dbo"), exist_ok=True)
    write_deltalake(os.path.join(WH, "dbo", "orders"), pa.table({"id": [1, 2], "secret_margin": [0.4123, 0.5555], "contact_email": ["x@acme.test", "y@acme.test"]}))
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="contact_email", tag_key="pii", tag_value="email")
    policies.create_policy({"name": "Hash PII", "tag_key": "pii", "mask_type": "hash", "except_roles": ["admin"]}, "admin")
    groups.grant("table", "warehouse.dbo.orders", f"group:{acme['id']}", "SELECT", "admin")
    ds = portal_store.create_dataset({"name": "acme_margins", "audience_group_id": acme["id"], "source_sql": "SELECT id, secret_margin, contact_email FROM warehouse.dbo.orders",
                                      "columns": ["id", "secret_margin", "contact_email"]}, prep)
    r = portal_build.compute(portal_store.get_dataset(ds["id"]), duckrun.connect(WH, read_only=False))
    GDPR = "GDPR-2026-777"
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET state = 'pending_review', submitted_by = ?, submitted_at = ?, pending_profile = ?, pending_hash = ?, gdpr_ref = ? WHERE id = ?",
                  (prep["username"], int(time.time()), json.dumps(r.profile), r.profile_hash, GDPR, ds["id"]))
    D = portal_store.get_dataset(ds["id"])
    FORBIDDEN = ["secret_margin", "contact_email", GDPR, r.profile_hash, "0.4123", "x@acme.test", "SELECT", "warehouse.dbo.orders"]
    A = TestClient(app_module.app, client=("203.0.113.60", 4000)); A.cookies.set(auth.COOKIE_NAME, auth.create_access_token(admin))

    print("signpost")
    sp = portal_notify.signpost("submitted", D, "maria@corp.example")
    check("a signpost has exactly event, release, audience, preparer, link", sorted(sp) == ["audience", "event", "link", "preparer", "release"], sp)
    check("...with the release and audience names and the review link", sp["release"] == "acme_margins" and sp["audience"] == "supplier_acme"
          and sp["link"] == f"https://studio.example.test/?portal_review={D['id']}", sp)

    print("channel configuration")
    for body, ok in (({"kind": "email", "target": "approvers@corp.example"}, True), ({"kind": "email", "target": "not an address"}, False),
                     ({"kind": "pager", "target": "x"}, False), ({"kind": "slack", "target": ""}, False)):
        st = A.put("/api/portal/channel", json={**body, "enabled": True}).status_code
        check(f"PUT channel {body}: {'200' if ok else '400'}", st == (200 if ok else 400), st)
    check("GET channel shows it", A.get("/api/portal/channel").json().get("channel", {}).get("target") == "approvers@corp.example")
    plain = TestClient(app_module.app); plain.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.create_user("u1", "userpass12", "U")))
    check("the channel is admin-only", plain.get("/api/portal/channel").status_code == 403 and plain.put("/api/portal/channel", json={"kind": "email", "target": "a@b.c"}).status_code == 403)

    print("payload_allow_list")
    EVENTS = ("submitted", "reminder", "approved", "rejected", "needs_reapproval", "withdrawn")
    for kind, target in (("email", "approvers@corp.example"), ("slack", "wh_slack1"), ("teams", "wh_teams1"), ("webhook", "wh_gen1")):
        portal_notify.set_channel(kind, target, True, "admin")
        for ev in EVENTS:
            SENT.clear()
            out = portal_notify.notify(ev, D, admin)
            blob = json.dumps([s["args"] for s in SENT] + [s["kwargs"] for s in SENT], default=str)
            check(f"{kind}/{ev}: delivered", out.get("sent", 0) >= 1 and SENT, out)
            check(f"{kind}/{ev}: names the release, the audience and the link", "acme_margins" in blob and "supplier_acme" in blob
                  and f"portal_review={D['id']}" in blob, blob[:300])
            leaked = [f for f in FORBIDDEN if f in blob]
            check(f"{kind}/{ev}: no column name, GDPR reference, profile hash, cell value or SQL", not leaked, leaked)

    print("decision_to_preparer")
    portal_notify.set_channel("email", "approvers@corp.example", True, "admin")
    for ev in ("approved", "rejected"):
        SENT.clear(); portal_notify.notify(ev, D, admin)
        rcpts = [s["args"][0] if s["args"] else s["kwargs"].get("recipients") for s in SENT]
        check(f"{ev} goes to the preparer's own email when the channel is email", rcpts == [["maria@corp.example"]], rcpts)
    portal_notify.set_channel("slack", "wh_slack1", True, "admin")
    SENT.clear(); portal_notify.notify("approved", D, admin)
    check("...and to the team channel otherwise", [s["kind"] for s in SENT] == ["slack"], SENT)
    SENT.clear(); portal_notify.notify("withdrawn", D, admin)
    check("withdrawn goes to the team (and the preparer when the channel is email)", [s["kind"] for s in SENT] == ["slack"], SENT)
    portal_notify.set_channel("email", "approvers@corp.example", True, "admin")
    SENT.clear(); portal_notify.notify("withdrawn", D, admin)
    rc = sorted(tuple(s["args"][0]) for s in SENT)
    check("...with an email channel: the team mailbox and the preparer", rc == [("approvers@corp.example",), ("maria@corp.example",)], rc)

    print("failure_audited")
    MODE["fail"] = True
    before_state = portal_store.get_dataset(D["id"])["state"]
    out = portal_notify.notify("submitted", D, admin)
    MODE["fail"] = False
    rows = [a for a in portal_store.audit_rows(dataset=D["id"]) if a["event"] == "notification_failed"]
    check("a failed delivery gives one notification_failed audit row", len(rows) == 1 and out.get("failed") == 1, (rows, out))
    check("...with the error class only, not the message", rows and rows[-1]["detail"] == {"event": "submitted", "channel": "email", "error": "ConnectionRefusedError"}, rows and rows[-1]["detail"])
    check("...and the release state is unchanged", portal_store.get_dataset(D["id"])["state"] == before_state)
    check("a successful delivery is audited as notification_sent", any(a["event"] == "notification_sent" for a in portal_store.audit_rows(dataset=D["id"])))
    portal_notify.set_channel("email", "approvers@corp.example", False, "admin")
    SENT.clear(); out = portal_notify.notify("submitted", D, admin)
    check("a disabled channel sends nothing", not SENT and out.get("sent", 0) == 0, out)
    portal_notify.set_channel("email", "approvers@corp.example", True, "admin")

    print("reminder_after_3_days")
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET submitted_at = ?, reminded_at = NULL WHERE id = ?", (int(time.time()) - 2 * 86400, D["id"]))
    SENT.clear(); portal_build.portal_watch_tick()
    check("2 days pending: no reminder", not SENT, SENT)
    with sqlite3.connect(portal_store.db_path()) as c:
        c.execute("UPDATE portal_datasets SET submitted_at = ? WHERE id = ?", (int(time.time()) - 3 * 86400 - 60, D["id"]))
    SENT.clear(); portal_build.portal_watch_tick()
    check("3 days + 1 minute pending: one reminder to the team", len(SENT) == 1 and "reminder" in json.dumps(SENT[0]["args"], default=str).lower(), SENT)
    SENT.clear(); portal_build.portal_watch_tick()
    check("a second tick the same day sends none", not SENT, SENT)
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
