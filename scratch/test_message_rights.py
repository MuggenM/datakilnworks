#!/usr/bin/env python3
"""Who may make the studio send messages through a job's notifications or a scheduled export's e-mail: admins and power users, checked
when it is saved and again, for the owner, when it is sent. Also the JSON the export dialog sends. Throwaway warehouse, the send
functions recorded, in-process API."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="msgr_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/nums", pa.table({"x": [1]}))

from fastapi.testclient import TestClient
from web import auth, email_reports, scheduled_exports, slack_integration, webhook_alerts, workflow
import web.app as app_module

FAIL, SENT = [], []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def recorder(kind):
    def send(*a, **kw):
        SENT.append((kind, a, kw)); return {"success": True}
    return send
email_reports.send_email = recorder("email")
email_reports.send_dashboard_report = recorder("report")
slack_integration.send_notification = recorder("slack")
webhook_alerts.send_webhook = recorder("webhook")

def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
for name, role in (("alice", "user"), ("paula", "power_user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, PAULA = (client(n) for n in ("admin", "alice", "paula"))
def set_role(name, role):
    with auth.get_db_connection() as c: c.execute("UPDATE users SET role = ? WHERE username = ?", (role, name))

ALL = ["success", "failure", "cancelled"]
RULES = [{"on": ALL, "channel": "email", "target": "ops@example.org"}, {"on": ALL, "channel": "slack", "target": ""},
         {"on": ALL, "channel": "webhook", "target": "wh1"}]
def job(jid, rules=None, **kw):
    return {"id": jid, "name": jid, "enabled": False, "schedule_cron": "", "notifications": rules or [],
            "tasks": [{"id": "t1", "name": "t1", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 1"}}], **kw}
def run(jid):
    SENT.clear()
    return workflow.run_pipeline(jid)
kinds = lambda: sorted(k for k, _, _ in SENT)

print("job notifications")
for rule in RULES:
    r = ALICE.post("/api/jobs", json=job(f"a_{rule['channel']}", [rule]))
    check(f"a plain user cannot set {rule['channel']}: 403, nothing saved", r.status_code == 403 and workflow.get_job(f"a_{rule['channel']}") is None, (r.status_code, r.text))
check("but saves a job without", ALICE.post("/api/jobs", json=job("plain")).status_code == 200)
check("and cannot add them later", ALICE.post("/api/jobs", json=job("plain", RULES)).status_code == 403 and not workflow.get_job("plain")["notifications"])
check("a bad rule is still 400", PAULA.post("/api/jobs", json=job("bad", [{"on": ALL, "channel": "email", "target": "nope"}])).status_code == 400)
check("a power user sets them", PAULA.post("/api/jobs", json=job("pjob", RULES)).status_code == 200)
run("pjob"); check("and they are sent", kinds() == ["email", "slack", "webhook"], SENT)
check("an admin sets them", ADMIN.post("/api/jobs", json=job("adminjob", RULES)).status_code == 200)
run("adminjob"); check("and they are sent too", kinds() == ["email", "slack", "webhook"], SENT)

set_role("paula", "user")
r = run("pjob")
check("after the owner became a plain user nothing is sent", SENT == [], SENT)
check("the run says why, for each rule", len(r["notifications"]) == 3 and all(not n["ok"] and "owner" in (n["error"] or "") for n in r["notifications"]), r["notifications"])
echo = workflow.get_job("pjob")
check("the unchanged rules can be saved along", PAULA.post("/api/jobs", json={**echo, "description": "new"}).status_code == 200)
check("changed ones cannot", PAULA.post("/api/jobs", json={**echo, "notifications": [{**RULES[0], "target": "other@example.org"}]}).status_code == 403)
check("fewer can: removing is always allowed", PAULA.post("/api/jobs", json={**echo, "notifications": RULES[:1]}).status_code == 200)
check("and none", PAULA.post("/api/jobs", json={**echo, "notifications": []}).status_code == 200 and not workflow.get_job("pjob")["notifications"])
workflow.create_or_update_job(job("old", RULES, created_by="alice"))                 # saved before this rule
run("old"); check("a plain user's older job sends nothing", SENT == [], SENT)
workflow.create_or_update_job(job("ownerless", RULES))
run("ownerless"); check("a job without an owner sends nothing", SENT == [], SENT)
workflow.create_or_update_job(job("sys", RULES, created_by="system"))
run("sys"); check("the system's own job does", kinds() == ["email", "slack", "webhook"], SENT)
r = ADMIN.post("/api/jobs", json=job("plain", RULES))
check("an admin cannot set them on a plain user's job: they would never be sent", r.status_code == 400 and not workflow.get_job("plain")["notifications"], (r.status_code, r.text))
set_role("paula", "power_user")

print("scheduled exports")
dash = ADMIN.get("/api/dashboards").json()
did = (dash.get("dashboards") if isinstance(dash, dict) else dash)[0]["id"]
BASE = {"dashboard_id": did, "name": "s", "frequency": "daily", "format": "csv", "hour": 1, "minute": 2, "day_of_week": 0, "day_of_month": 1,
        "widget_ids": [], "enabled": True, "email_enabled": False, "email_recipients": None, "email_cc": None, "email_message": None}
MAIL = {"email_enabled": True, "email_recipients": ["ops@example.org"], "email_cc": ["cc@example.org"], "email_message": "hi"}
def export(sid):
    SENT.clear(); scheduled_exports.execute_scheduled_export(sid)
    return scheduled_exports.get_schedule(sid)
r = ALICE.post("/api/schedules", json=BASE); sid = r.json().get("schedule_id")
check("the dialog's JSON makes an export, for a plain user too", r.status_code == 200 and bool(sid), (r.status_code, r.text))
if not sid:
    print("\nFAILED: the dialog's JSON is refused; the rest needs it"); print(FAIL, flush=True); os._exit(1)
got = scheduled_exports.get_schedule(sid)
check("with what the dialog sent", (got["hour"], got["minute"], got["created_by"]) == (1, 2, "alice"), got)
check("the dialog's pause works", ALICE.put(f"/api/schedules/{sid}", json={"enabled": False}).status_code == 200 and scheduled_exports.get_schedule(sid)["enabled"] is False)
check("and its resume", ALICE.put(f"/api/schedules/{sid}", json={"enabled": True}).status_code == 200 and scheduled_exports.get_schedule(sid)["enabled"] is True)
n = len(scheduled_exports.list_schedules())
check("a plain user cannot make one that sends e-mail", ALICE.post("/api/schedules", json={**BASE, **MAIL}).status_code == 403 and len(scheduled_exports.list_schedules()) == n)
check("nor prepare one with recipients, switched off", ALICE.post("/api/schedules", json={**BASE, "email_recipients": ["x@example.org"]}).status_code == 403)
for field, value in MAIL.items():
    check(f"nor change {field}", ALICE.put(f"/api/schedules/{sid}", json={field: value}).status_code == 403)
check("nothing of it was stored", not any(scheduled_exports.get_schedule(sid)[f] for f in MAIL), scheduled_exports.get_schedule(sid))
check("but can switch e-mail off", ALICE.put(f"/api/schedules/{sid}", json={"email_enabled": False}).status_code == 200)
check("an admin cannot switch it on for a plain user's export", ADMIN.put(f"/api/schedules/{sid}", json=MAIL).status_code == 400)
for bad in (["nope"], ["a@example.org\nBcc: b@example.org"], [f"u{i}@example.org" for i in range(21)], []):
    check(f"bad recipients are refused: {str(bad)[:30]!r}", PAULA.post("/api/schedules", json={**BASE, **MAIL, "email_recipients": bad}).status_code == 400)
check("bad cc too", PAULA.post("/api/schedules", json={**BASE, **MAIL, "email_cc": ["a@example.org\r\nBcc: b@example.org"]}).status_code == 400)
psid = PAULA.post("/api/schedules", json={**BASE, **MAIL}).json().get("schedule_id")
s = export(psid); check("a power user's export sends its e-mail", kinds() == ["report"] and s["last_email_status"] == "sent", (SENT, s))
set_role("paula", "user")
s = export(psid)
check("not after they became a plain user; the export itself still runs", SENT == [] and s["last_run_status"] == "success" and s["last_email_status"] == "refused", (SENT, s))
old = scheduled_exports.create_schedule(dashboard_id=did, name="old", frequency="daily", created_by="alice", **MAIL)      # saved before this rule
s = export(old); check("a plain user's older export sends nothing", SENT == [] and s["last_run_status"] == "success", (SENT, s))

bad_old = scheduled_exports.create_schedule(dashboard_id=did, name="bad", frequency="daily", created_by="alice", **{**MAIL, "email_recipients": ["not-an-address"]})
check("a bad stored address does not stop switching e-mail off", ALICE.put(f"/api/schedules/{bad_old}", json={"email_enabled": False}).status_code == 200
      and scheduled_exports.get_schedule(bad_old)["email_enabled"] is False)

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
