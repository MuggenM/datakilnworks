#!/usr/bin/env python3
"""E-mail settings are saved (the password is kept when left empty), branding reaches the page (escaped), and SQL alerts send
notifications: on a change of state, never with values, only for owners who may send. Throwaway WAREHOUSE_DIR, in-process."""
import asyncio, json, os, stat, sys, tempfile
TMP = tempfile.mkdtemp(prefix="setalert_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/nums", pa.table({"a": [424242], "b": [7]}))
from fastapi.testclient import TestClient
from web import alerts, auth, email_reports, slack_integration, webhook_alerts
import web.app as app_module
alerts.init_alerts_db()
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
auth.create_user("alice", "userpass1234", "Alice", role="user"); auth.create_user("paula", "userpass1234", "Paula", role="power_user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, PAULA = (client(n) for n in ("admin", "alice", "paula"))

print("e-mail settings")
CFG = {"smtp_server": "mail.example.org", "smtp_port": 2525, "security": "starttls", "smtp_login": True, "sender_email": "s@example.org", "sender_password": "pw'1", "sender_name": "Kiln", "enabled": True}
r = ADMIN.post("/api/email/config", json=CFG)
stored = email_reports.load_email_config()
check("what the page sends is saved", r.status_code == 200 and all(stored.get(k) == v for k, v in CFG.items()), stored)
got = ADMIN.get("/api/email/config").json()["config"]
check("the password is never sent back", "pw'1" not in json.dumps(got), got)
for label, body in (("the page's own answer", {**got, "smtp_port": 26}), ("an empty password", {**CFG, "sender_password": "", "smtp_port": 26})):
    ADMIN.post("/api/email/config", json=body)
    check(f"saving {label} keeps the password", email_reports.load_email_config()["sender_password"] == "pw'1" and email_reports.load_email_config()["smtp_port"] == 26, email_reports.load_email_config())
check("an impossible port is refused", ADMIN.post("/api/email/config", json={"smtp_port": 99999}).status_code in (400, 422))
check("only admins", ALICE.post("/api/email/config", json=CFG).status_code == 403)
check("the file is private", stat.S_IMODE(os.stat(email_reports.EMAIL_CONFIG_FILE).st_mode) == 0o600)

print("branding")
plain = TestClient(app_module.app)
page = plain.get("/").text
check("the default page is unchanged", "<title>Data Kiln Works" in page and "Databricks Local Studio" not in page.split("</title>")[0])
X = "<script>alert(1)</script>"
ADMIN.post("/api/brand/config", json={"app_title": f"Acme {X}", "login_message": f"Hello {X}", "footer_text": f"By Acme {X}", "show_footer": True})
png = "data:image/png;base64,iVBORw0KGgo="
for kind in ("light", "favicon"): ADMIN.post("/api/brand/logo/upload", json={"logo_type": kind, "image_data": png})
page = plain.get("/").text
check("title, sign-in message and footer are on the page", all(t in page for t in ("<title>Acme", "Hello &lt;script", "By Acme &lt;script")), page[:300])
check("escaped", X not in page)
check("and the logo and the icon", "/api/brand/assets/logo_light_" in page and "/api/brand/assets/logo_favicon_" in page)
ADMIN.post("/api/brand/config", json={"show_footer": False})
check("the footer can be off", "By Acme" not in plain.get("/").text)
ADMIN.post("/api/brand/reset")
check("reset brings the default back", "<title>Data Kiln Works" in plain.get("/").text)

print("alert notifications")
sent = []
email_reports.send_email = lambda recipients, subject, body, *a, **k: sent.append(("email", recipients, subject, body, a, k)) or {"success": True}
slack_integration.send_notification = lambda *a, **k: sent.append(("slack", a, k)) or {"success": True}
webhook_alerts.send_webhook = lambda *a, **k: sent.append(("webhook", a, k)) or {"success": True}
RULES = [{"channel": "email", "target": "a@example.org, b@example.org"}, {"channel": "slack", "target": ""}, {"channel": "webhook", "target": "wh1"}]
BODY = {"name": "Big <b>", "custom_query": "SELECT a FROM warehouse.dbo.nums", "target_column": "a", "operator": ">", "threshold_value": "1", "notifications": RULES}
r = PAULA.post("/api/alerts", json=BODY); aid = r.json().get("id")
check("a power user sets them", r.status_code == 200 and r.json().get("notifications") == RULES, r.text)
def run():
    sent.clear(); return alerts.execute_alert_check(aid)
def setq(**k): return PAULA.put(f"/api/alerts/{aid}", json=k)
with alerts.get_db_connection() as c: c.execute("UPDATE sql_alerts SET state = 'OK' WHERE id = ?", (aid,))
res = run()
check("a trigger goes to every channel", res["state"] == "TRIGGERED" and sorted(x[0] for x in sent) == ["email", "slack", "webhook"], (res, sent))
check("to each address, escaped, without the value", sent and sent[0][1] == ["a@example.org", "b@example.org"] and "<b>" not in sent[0][3] and "424242" not in repr(sent), sent)
run(); check("not again while it stays triggered", sent == [], sent)
setq(notify_on_state_change_only=False); run(); check("unless every check is asked for", len(sent) == 3, sent)
setq(notify_on_state_change_only=True, threshold_value="999999999"); res = run()
check("back to normal is a message too", res["state"] == "OK" and len(sent) == 3, (res, sent))
setq(threshold_value="1"); PAULA.post(f"/api/alerts/{aid}/mute"); run(); check("a muted alert sends nothing", sent == [], sent)
PAULA.post(f"/api/alerts/{aid}/mute")
with alerts.get_db_connection() as c: c.execute("UPDATE sql_alerts SET state = 'OK' WHERE id = ?", (aid,))
def broken(*a, **k): raise RuntimeError("down")
keep, email_reports.send_email = email_reports.send_email, broken
res = run(); check("a failing channel stops neither the check nor the others", res["state"] == "TRIGGERED" and [x[0] for x in sent] == ["slack", "webhook"], (res, sent))
email_reports.send_email = keep
view = next((a for a in ALICE.get("/api/alerts").json() if a["id"] == aid), {})
check("a viewer does not see where they go", view and "example.org" not in json.dumps(view), view)
check("a user cannot set them", ALICE.post("/api/alerts", json=BODY).status_code == 403)
r = ALICE.post("/api/alerts", json={**BODY, "notifications": []}); mine = r.json().get("id")
check("but can make an alert without, and edit it", r.status_code == 200 and ALICE.put(f"/api/alerts/{mine}", json={"name": "x", "notifications": []}).status_code == 200, r.text)
check("nor add them later", ALICE.put(f"/api/alerts/{mine}", json={"notifications": RULES}).status_code == 403)
for bad in ([{"channel": "fax", "target": "1"}], [{"channel": "email", "target": ""}], [{"channel": "email", "target": "x\r\nBcc: y@z.org"}], [{"channel": "webhook", "target": ""}], RULES * 4):
    check(f"refused: {str(bad)[:50]}", PAULA.post("/api/alerts", json={**BODY, "notifications": bad}).status_code == 400)
with auth.get_db_connection() as c: c.execute("UPDATE users SET role = 'user' WHERE username = 'paula'")
with alerts.get_db_connection() as c: c.execute("UPDATE sql_alerts SET state = 'OK' WHERE id = ?", (aid,))
run(); check("an owner who may no longer send sends nothing", sent == [], sent)

print("the watched column")
def state(query, col):
    r = ADMIN.post("/api/alerts", json={"name": "c", "custom_query": query, "target_column": col, "operator": ">", "threshold_value": "1"})
    return alerts.execute_alert_check(r.json()["id"])
check("a missing column of several is an error, not the first one", state("SELECT a, b FROM warehouse.dbo.nums", "nope")["state"] == "ERROR")
check("the only column needs no name", state("SELECT a FROM warehouse.dbo.nums", "count")["state"] == "TRIGGERED")
check("a named one is used", state("SELECT a, b FROM warehouse.dbo.nums", "B")["observed_value"] == "7")
print(f"\n{'ALL PASS' if not FAIL else 'FAILED: ' + str(len(FAIL))}")
os._exit(1 if FAIL else 0)
