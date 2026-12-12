#!/usr/bin/env python3
"""Emailing a dashboard (the dashboard's Email dialog, POST /api/dashboards/{id}/email): the dialog's JSON is read whole (message,
format, attachments: they used to be read from the URL and silently dropped), the widgets are attached as the SENDER's governed
results in the chosen format (nothing was ever attached), the message and the dashboard's name are escaped in the mail's HTML, a
recipient must be a plain address. Throwaway warehouse, in-process API; the SMTP connection is a recorder, the message is the real one.
    ci/run_test.sh dashboard_email"""
import email, io, json, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="dashmail_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/catalogs/private/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
import pyarrow.parquet as pq
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/orders", pa.table({"n": [1, 2, 3], "label": ["OPENROW", "OPENROW", "OPENROW"]}))
write_deltalake(f"{WH}/catalogs/private/dbo/secret", pa.table({"v": ["HIDDENROW"]}))

from unittest import mock
from fastapi.testclient import TestClient
from web import auth, dashboards, email_reports, experiments
import web.app as app_module
experiments.init_experiments_db()

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
auth.create_user("paula", "userpass1234", "Paula", role="power_user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, PAULA = client("admin"), client("paula")
assert ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"}).status_code == 200
r = ADMIN.post("/api/email/config", json={"enabled": True, "smtp_server": "127.0.0.1", "smtp_port": 25, "security": "none", "smtp_login": False,
                                          "sender_email": "dkw@example.com", "sender_name": "Databricks Local Studio"})
assert r.status_code == 200, r.text

NAME = "Sales <b>board</b>"
dashboards.save_dashboards_store(dashboards.load_dashboards_store() + [{
    "id": "dash_mail", "name": NAME, "widgets": [
        {"id": "w1", "title": "Orders / all", "type": "table", "query": "SELECT n, label FROM warehouse.dbo.orders ORDER BY n"},
        {"id": "w2", "title": "Secret", "type": "table", "query": "SELECT v FROM private.dbo.secret"},
        {"id": "w3", "title": "Note", "type": "text", "markdown": "hello"}]}])

SENT = []
class Recorder:
    def sendmail(self, sender, to, text): SENT.append({"from": sender, "to": to, "msg": email.message_from_string(text)})
    def quit(self): pass
    def close(self): pass

def send(c, **body):
    SENT.clear()
    with mock.patch.object(email_reports, "_connect", lambda cfg: Recorder()):
        r = c.post("/api/dashboards/dash_mail/email", json={"recipients": ["me@example.com"], **body})
    return r, (SENT[0] if SENT else None)
def html_of(m):
    return next(p.get_payload(decode=True).decode() for p in m["msg"].walk() if p.get_content_type() == "text/html")
def files_of(m):
    return {p.get_filename(): p.get_payload(decode=True) for p in m["msg"].walk() if p.get_filename()}

print("the dialog's JSON, as the page sends it")
dialog = {"include_attachments": True, "attachment_format": "parquet", "custom_message": "See <script>x</script> & the numbers", "cc": ["cc@example.com"]}
r, m = send(ADMIN, **dialog)
check("it is sent", r.status_code == 200 and r.json().get("success") and m is not None, (r.status_code, r.text))
if m:
    html = html_of(m)
    check("the personal message is in the mail", "See" in html and "the numbers" in html, html[:400])
    check("...escaped: no tag of it in the HTML", "<script>" not in html and "&lt;script&gt;" in html, html[:600])
    check("the dashboard's name is escaped too", "<b>board</b>" not in html and "&lt;b&gt;board&lt;/b&gt;" in html, html[:600])
    check("the copy goes to cc", "cc@example.com" in m["to"] and "cc@example.com" in (m["msg"]["Cc"] or ""), m["to"])
    files = files_of(m)
    check("each widget with data is attached in the chosen format (no text widget)", set(files) == {"Orders_all.parquet", "Secret.parquet"}, list(files))
    if "Orders_all.parquet" in files:
        t = pq.read_table(io.BytesIO(files["Orders_all.parquet"]))
        check("...with the widget's rows", t.column("n").to_pylist() == [1, 2, 3], t)
    check("no old product name", "Databricks" not in html and "Databricks" not in (m["msg"]["From"] or ""), (m["msg"]["From"], html[-400:]))
    check("the attachment count is in the answer", r.json().get("attachments") == 2, r.json())

print("CSV and the sender's own rights")
r, m = send(PAULA, attachment_format="csv")
check("a power user sends it", r.status_code == 200 and r.json().get("success") and m is not None, (r.status_code, r.text))
if m:
    files = files_of(m)
    check("CSV: only what the sender may read is attached", set(files) == {"Orders_all.csv"}, list(files))
    check("...with its rows", b"OPENROW" in files.get("Orders_all.csv", b"") and not any(b"HIDDENROW" in v for v in files.values()), files)
    check("the hidden table's row is nowhere in the mail", "HIDDENROW" not in m["msg"].as_string())

print("without attachments")
r, m = send(ADMIN, include_attachments=False, custom_message="plain")
check("nothing is attached", m is not None and not files_of(m), files_of(m) if m else r.text)
check("...and the mail does not claim it is", m is not None and "attach" not in html_of(m).lower(), html_of(m)[-800:] if m else "")

print("what is refused")
for label, body in {"an unknown format": {"attachment_format": "exe"}, "a recipient with a line break": {"recipients": ["a@example.com\r\nBcc: x@evil.test"]},
                    "a recipient that is no address": {"recipients": ["not an address"]}, "no recipient": {"recipients": []},
                    "a cc with a line break": {"cc": ["b@example.com\nX: y"]}, "a message of 10,001 characters": {"custom_message": "x" * 10001}}.items():
    r, m = send(ADMIN, **body)
    check(f"{label}: 422, nothing sent", r.status_code == 422 and m is None, (r.status_code, r.text[:200]))

print("POST /api/email/send: a JSON body, like every other dialog (subject and body used to be URL parameters)")
def send_plain(c, **body):
    SENT.clear()
    with mock.patch.object(email_reports, "_connect", lambda cfg: Recorder()):
        r = c.post("/api/email/send", json={"recipients": ["me@example.com"], "subject": "Hello", "body": "<p>Hi</p>", **body})
    return r, (SENT[0] if SENT else None)
r, m = send_plain(PAULA, cc=["cc@example.com"], bcc=["bcc@example.com"])
check("a power user sends it from the JSON body", r.status_code == 200 and r.json().get("success") and m is not None, (r.status_code, r.text[:300]))
if m:
    check("subject and body arrive", m["msg"]["Subject"] == "Hello" and "<p>Hi</p>" in html_of(m), (m["msg"]["Subject"], html_of(m)[:200]))
    check("cc and bcc get it, bcc is no header", {"cc@example.com", "bcc@example.com"} <= set(m["to"]) and "bcc@example.com" not in m["msg"].as_string(), m["to"])
r = PAULA.post("/api/email/send?subject=Hello&body=Hi", json=["me@example.com"])
check("the old URL form is refused (422)", r.status_code == 422, (r.status_code, r.text[:200]))
for label, body in {"a recipient with a line break": {"recipients": ["a@example.com\r\nBcc: x@evil.test"]},
                    "a bcc that is no address": {"bcc": ["nope"]}, "no recipient": {"recipients": []},
                    "a subject with a line break": {"subject": "Hi\r\nBcc: x@evil.test"}, "an empty subject": {"subject": ""},
                    "51 recipients": {"recipients": [f"r{i}@example.com" for i in range(51)]},
                    "a body over 200,000 characters": {"body": "x" * 200001}}.items():
    r, m = send_plain(PAULA, **body)
    check(f"/api/email/send, {label}: 422, nothing sent", r.status_code == 422 and m is None, (r.status_code, r.text[:200]))
auth.create_user("ulla", "userpass1234", "Ulla", role="user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
r, m = send_plain(client("ulla"))
check("a plain user may not send (403)", r.status_code == 403 and m is None, r.status_code)

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
