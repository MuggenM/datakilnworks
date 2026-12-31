#!/usr/bin/env python3
"""One delivery history for all channels (docs/superpowers/specs/2026-12-31-delivery-history-design.md): every send attempt on e-mail,
Slack, Teams and generic webhooks is one row in .metadata/deliveries.db with channel, target (addresses or the webhook's NAME, never its
URL), source, source id, owner, outcome and a reason from a fixed list; never the message, the subject or the other server's answer.
Owners see their own entries, admins all, on /api/deliveries and the two older history routes. Alerts and jobs record their owner.
A scan of web/*.py finds no call of a send function without `delivery=`. Throwaway warehouse, in-process SMTP / HTTP receivers."""
import http.server, json, os, re, socketserver, sqlite3, sys, tempfile, threading, time
TMP = tempfile.mkdtemp(prefix="deliv_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9", RESULT_CACHE="off",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "DELIVERY_HISTORY_DAYS"):
    os.environ.pop(v, None)
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient
from web import auth
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app)
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c

# ---------------------------------------------------------------- receivers
MAILS = []
class Smtp(socketserver.StreamRequestHandler):
    def say(self, s): self.wfile.write((s + "\r\n").encode()); self.wfile.flush()
    def handle(self):
        self.say("220 test")
        while True:
            raw = self.rfile.readline()
            if not raw: return
            verb = raw.decode(errors="replace").split(" ", 1)[0].strip().upper()
            if verb in ("EHLO", "HELO"): self.say("250 localhost")
            elif verb in ("MAIL", "RCPT", "NOOP", "RSET"): self.say("250 ok")
            elif verb == "DATA":
                self.say("354 go"); buf = []
                while True:
                    d = self.rfile.readline().decode(errors="replace")
                    if d in (".\r\n", ""): break
                    buf.append(d)
                MAILS.append("".join(buf)); self.say("250 queued")
            elif verb == "QUIT": self.say("221 bye"); return
            else: self.say("502 no")
class TS(socketserver.ThreadingTCPServer):
    daemon_threads = True; allow_reuse_address = True
smtp = TS(("127.0.0.1", 0), Smtp); threading.Thread(target=smtp.serve_forever, daemon=True).start()
SECRET_ANSWER = "the-receiver-said-ACCOUNT-4711"
class Hook(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        code = 500 if self.path.startswith("/broken") else 200
        body = (SECRET_ANSWER if code == 500 else "ok").encode()
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
hook = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hook); threading.Thread(target=hook.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{hook.server_address[1]}"

def rows():
    c = sqlite3.connect(os.path.join(WH, ".metadata", "deliveries.db")); c.row_factory = sqlite3.Row
    try: return [dict(r) for r in c.execute("SELECT * FROM deliveries ORDER BY rowid")]
    finally: c.close()

try:
    for name, role in (("pat", "power_user"), ("pam", "power_user"), ("una", "user")):
        auth.create_user(name, "userpass1234", name.title(), role=role)
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    from web import email_reports, slack_integration, webhook_alerts, deliveries

    print("1. the three channels record each attempt")
    email_reports.update_email_config(smtp_server="127.0.0.1", smtp_port=smtp.server_address[1], security="none", smtp_login=False,
                                      sender_email="studio@example.org", enabled=True)
    r = email_reports.send_email(["a@example.org", "b@example.org"], "Secret subject 991", "<p>body text 552</p>", "body text 552",
                                 delivery={"source": "alert", "source_id": "al_1", "owner": "pat"})
    check("an e-mail is sent", r.get("success") and len(MAILS) == 1, r)
    sc = slack_integration.load_config(); sc["enabled"] = True; slack_integration.save_config(sc)
    sw = slack_integration.add_webhook("team-slack", f"{BASE}/slack", channel="#x")["webhook"]
    r = slack_integration.send_notification("slack text 663", webhook_id=sw["id"], title="Slack title 664",
                                            delivery={"source": "job", "source_id": "job_a", "owner": "pam"})
    check("a Slack message is sent", r.get("success"), r)
    wc = webhook_alerts.load_config(); wc.update({"enabled": True, "max_retries": 2, "retry_delay": 0, "timeout": 5}); webhook_alerts.save_config(wc)
    teams = webhook_alerts.add_webhook("ops-teams", f"{BASE}/teams", webhook_type="teams")["webhook"]
    broken = webhook_alerts.add_webhook("broken-hook", f"{BASE}/broken", webhook_type="generic")["webhook"]
    r = webhook_alerts.send_webhook(teams["id"], "Teams title 775", "teams text 776", delivery={"source": "quality", "source_id": "warehouse.dbo.t", "owner": "pat"})
    check("a Teams card is sent", r.get("success"), r)
    r = webhook_alerts.send_webhook(broken["id"], "Broken title 887", "broken text 888", delivery={"source": "export", "source_id": "sched_1", "owner": "pat"})
    check("a webhook that answers 500 fails", not r.get("success"), r)
    got = rows()
    check("four entries, one per send (retries are not separate entries)", len(got) == 4, [(x["channel"], x["outcome"]) for x in got])
    e, s, t, b = (got + [{}] * 4)[:4]
    check("e-mail: channel, both addresses, source, owner, sent", e.get("channel") == "email" and "a@example.org" in e.get("target", "")
          and "b@example.org" in e.get("target", "") and (e.get("source"), e.get("source_id"), e.get("owner"), e.get("outcome")) == ("alert", "al_1", "pat", "sent"), e)
    check("Slack: target is the webhook's name, never its URL", s.get("channel") == "slack" and s.get("target") == "team-slack"
          and BASE not in json.dumps(got) and (s.get("owner"), s.get("outcome")) == ("pam", "sent"), s)
    check("Teams: channel teams (from the webhook's type)", t.get("channel") == "teams" and t.get("target") == "ops-teams", t)
    check("the failing webhook: channel webhook, failed, reason HTTP 500", b.get("channel") == "webhook" and b.get("outcome") == "failed"
          and b.get("reason") == "HTTP 500", b)
    blob = json.dumps(got)
    check("no subject, title, message text or the receiver's answer is stored",
          not any(x in blob for x in ("Secret subject", "991", "552", "663", "664", "775", "776", "887", "888", SECRET_ANSWER, "4711")), blob[:300])
    check("every entry has a UTC time", all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", x.get("at") or "") for x in got), [x.get("at") for x in got])

    print("2. failures get a reason from the fixed list")
    email_reports.update_email_config(enabled=False)
    r = email_reports.send_email(["c@example.org"], "s", "<p>b</p>", "b", delivery={"source": "job", "source_id": "job_b", "owner": "pat"})
    check("e-mail switched off = not configured", rows()[-1]["reason"] == "not configured" and not r.get("success"), rows()[-1])
    email_reports.update_email_config(enabled=True, smtp_port=1)
    email_reports.send_email(["c@example.org"], "s", "<p>b</p>", "b", delivery={"source": "job", "source_id": "job_b", "owner": "pat"})
    check("nothing listening = connection failed", rows()[-1]["reason"] == "connection failed", rows()[-1])
    webhook_alerts.send_webhook("wh_does_not_exist", "t", "m", delivery={"source": "job", "source_id": "job_b", "owner": "pat"})
    check("an unknown webhook = not configured", rows()[-1]["reason"] == "not configured" and rows()[-1]["target"] == "wh_does_not_exist", rows()[-1])
    check("deliveries.reason_of maps timeouts and sign-in refusals", deliveries.reason_of(TimeoutError()) == "timed out"
          and deliveries.reason_of(__import__("smtplib").SMTPAuthenticationError(535, b"no")) == "sign-in refused"
          and deliveries.reason_of(KeyError("x")) == "failed (KeyError)")
    r = email_reports.send_email(["d@example.org"], "s", "<p>b</p>", "b")
    check("a call without delivery= is recorded as source unknown, no owner", rows()[-1]["source"] == "unknown" and not rows()[-1]["owner"], rows()[-1])
    email_reports.update_email_config(smtp_port=smtp.server_address[1])

    print("3. alerts and jobs record their owner")
    from web import alerts, workflow
    alert = {"id": "al_77", "name": "Orders low", "user_id": "pat", "is_muted": 0, "notify_on_state_change_only": 1,
             "target_column": "n", "operator": "<", "threshold_value": 5,
             "notifications": json.dumps([{"channel": "webhook", "target": teams["id"]}])}
    alerts._send_notifications(alert, "OK", "TRIGGERED")
    last = rows()[-1]
    check("an alert's message: source alert, its id, owner pat", (last["source"], last["source_id"], last["owner"], last["channel"]) == ("alert", "al_77", "pat", "teams"), last)
    job = {"id": "job_77", "name": "Nightly", "owner": "pam", "notifications": [{"channel": "slack", "target": sw["id"], "on": ["failure"]}]}
    run = {"run_id": "run_1", "status": "FAILED", "duration_sec": 3, "trigger": "manual", "task_runs": []}
    workflow._notify(job, run)
    last = rows()[-1]
    check("a job's message: source job, its id, owner pam", (last["source"], last["source_id"], last["owner"], last["channel"]) == ("job", "job_77", "pam", "slack"), last)

    alerts._send_notifications(dict(alert, id="al_78", user_id="una"), "OK", "TRIGGERED")
    last = rows()[-1]
    check("a plain user's alert sends nothing: one entry 'refused by policy', target the webhook's name",
          (last["source_id"], last["owner"], last["outcome"], last["reason"], last["target"]) == ("al_78", "una", "failed", "refused by policy", "ops-teams"), last)
    n_before = len(rows())

    print("4. who sees what")
    ADMIN, PAT, PAM, UNA = client("admin"), client("pat"), client("pam"), client("una")
    a = ADMIN.get("/api/deliveries").json()["deliveries"]
    p = PAT.get("/api/deliveries").json()["deliveries"]
    m = PAM.get("/api/deliveries").json()["deliveries"]
    check("an admin sees every entry", len(a) == len(rows()), (len(a), len(rows())))
    check("pat sees only pat's", p and all(x["owner"] == "pat" for x in p) and len(p) == sum(1 for x in rows() if x["owner"] == "pat"), len(p))
    check("pam sees only pam's", m and all(x["owner"] == "pam" for x in m), [x["owner"] for x in m])
    u = UNA.get("/api/deliveries").json()["deliveries"]
    check("una sees only her refused alert message", len(u) == 1 and u[0]["source_id"] == "al_78", u)
    check("no session = 401", TestClient(app_module.app).get("/api/deliveries").status_code == 401)
    f = PAT.get("/api/deliveries", params={"outcome": "failed", "channel": "webhook"}).json()["deliveries"]
    check("filters by outcome and channel", f and all(x["outcome"] == "failed" and x["channel"] == "webhook" for x in f), f)
    f = ADMIN.get("/api/deliveries", params={"source": "job", "source_id": "job_77"}).json()["deliveries"]
    check("filters by source and item", len(f) == 1 and f[0]["source_id"] == "job_77", f)
    eh = PAM.get("/api/email/history").json()
    hist = eh.get("history", eh) if isinstance(eh, dict) else eh
    check("the old e-mail history: pam sees none of pat's mails", isinstance(hist, list) and not any("a@example.org" in json.dumps(x) for x in hist), str(eh)[:300])
    wh = PAM.get("/api/webhooks/history").json()
    whist = wh.get("history", wh) if isinstance(wh, dict) else wh
    check("the old webhook history: pam sees none of pat's", isinstance(whist, list) and not any("ops-teams" in json.dumps(x) for x in whist), str(wh)[:300])
    check("...an admin still sees them", "a@example.org" in json.dumps(ADMIN.get("/api/email/history").json()) and "ops-teams" in json.dumps(ADMIN.get("/api/webhooks/history").json()))
    check("no old history files are written any more", not os.path.exists(os.path.join(WH, ".metadata", "email_history.json"))
          and not any(n.startswith("webhook") and "history" in n for n in os.listdir(os.path.join(WH, ".metadata"))), os.listdir(os.path.join(WH, ".metadata")))

    print("5. kept 30 days")
    c = sqlite3.connect(os.path.join(WH, ".metadata", "deliveries.db"))
    c.execute("UPDATE deliveries SET at = '2020-01-01T00:00:00Z' WHERE rowid = 1"); c.commit(); c.close()
    n0 = len(rows()); deliveries.prune()
    check("prune removes entries older than DELIVERY_HISTORY_DAYS (30)", len(rows()) == n0 - 1, (n0, len(rows())))

    print("6. every send call says what it is for")
    pat = re.compile(r"\b(send_email|send_notification|send_webhook|send_dashboard_report)\(|to_thread\((send_email|send_notification|send_webhook|send_dashboard_report)\b")
    missing = []
    for fn in sorted(os.listdir(os.path.join(ROOT, "web"))):
        if not fn.endswith(".py"): continue
        src = open(os.path.join(ROOT, "web", fn), encoding="utf-8").read()
        for mt in pat.finditer(src):
            line_start = src.rfind("\n", 0, mt.start()) + 1
            if src[line_start:mt.start()].lstrip().startswith("def "):
                continue
            depth, i = 0, (mt.end() - 1) if mt.group(1) else (mt.start() + len("to_thread"))
            while i < len(src):
                depth += {"(": 1, ")": -1}.get(src[i], 0)
                if depth == 0: break
                i += 1
            if "delivery=" not in src[mt.end():i]:
                missing.append(f"{fn}:{src.count(chr(10), 0, mt.start()) + 1}")
    check("no call of a send function without delivery=", not missing, missing)
except BaseException:
    import traceback; traceback.print_exc(); FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
