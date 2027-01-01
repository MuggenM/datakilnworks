#!/usr/bin/env python3
"""Scheduled reports with real chart images (docs/superpowers/specs/2027-01-01-report-chart-images-design.md).
1. web/report_charts.render: the drawn types give a PNG of the fixed size, other types and empty results are not drawn (with a reason),
   values that are not numbers are left out (never drawn as 0), the caps are kept and said, a user's title stays text, the dashboard's
   colours are used.
2. A scheduled export with format png end to end, as its creator, against an in-process SMTP receiver: the charts inline (cid) AND
   attached, titles escaped, not-shown and failed widgets listed, run status partial, a CSV run's failure accounting.
Throwaway warehouse; run in the image (matplotlib)."""
import email, io, os, re, sys, tempfile, threading, time
TMP = tempfile.mkdtemp(prefix="rcharts_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  STUDIO_PUBLIC_URL="https://studio.example.test",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from PIL import Image

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

from web import report_charts as rc
COLORS = {"accent": "#0f766e", "palette": ["#0f766e", "#b45309", "#1d4ed8"]}
def res(rows, cols=None):
    cols = cols or (list(rows[0].keys()) if rows else [])
    return {"success": True, "columns": [{"name": c, "type": "object"} for c in cols], "rows": rows}
SALES = res([{"region": r, "amount": v} for r, v in (("north", 120), ("south", 80), ("east", 95), ("west", 60))])
def size(png): return Image.open(io.BytesIO(png)).size
def pixels(png): return set(Image.open(io.BytesIO(png)).convert("RGB").getdata())
def hexrgb(h): return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))

print("1. the renderer", flush=True)
POINTS = res([{"x": i, "y": (i * 7) % 11} for i in range(30)])
for t in ("bar", "line", "area", "pie", "donut", "scatter", "kpi", "table"):
    out = rc.render({"type": t, "title": f"Sales {t}"}, POINTS if t == "scatter" else SALES, COLORS)
    check(f"{t}: a PNG of 1000x500", out.png is not None and out.png[:8] == b"\x89PNG\r\n\x1a\n" and size(out.png) == (1000, 500), (out.reason, out.caption))
out = rc.render({"type": "bar", "title": "Sales"}, SALES, COLORS)
check("the bars use the dashboard's accent colour", hexrgb(COLORS["accent"]) in pixels(out.png))
swapped = res([{"amount": 1, "region": "n", "share": 0.5}], ["amount", "region", "share"])
check("x_col / y_col are honoured (the first two columns would give no numbers)", rc.render({"type": "bar", "x_col": "region", "y_col": "share"}, swapped, COLORS).png is not None
      and rc.render({"type": "bar"}, res([{"region": "n", "label": "x"}]), COLORS).png is None)
for t in ("world_map", "sunburst", "gauge", "gantt", "text", "form", "editable_table", "heatmap"):
    out = rc.render({"type": t, "title": t}, SALES, COLORS)
    check(f"{t}: not drawn, with a reason", out.png is None and out.reason == "not shown in e-mail", (out.reason,))
out = rc.render({"type": "bar", "title": "Empty"}, res([], ["region", "amount"]), COLORS)
check("an empty result is not drawn: 'no rows'", out.png is None and out.reason == "no rows", out.reason)
mixed = res([{"k": "a", "v": 5}, {"k": "b", "v": "n/a"}, {"k": "c", "v": None}, {"k": "d", "v": 7}])
out = rc.render({"type": "bar", "title": "Mixed"}, mixed, COLORS)
check("values that are not numbers are left out, not drawn as 0, and the caption says so", out.png is not None and "2 values that are not numbers left out" in out.caption, out.caption)
out = rc.render({"type": "bar", "title": "Text only", "x_col": "k", "y_col": "k"}, mixed, COLORS)
check("a metric column without numbers is not drawn: 'no numbers to draw'", out.png is None and out.reason == "no numbers to draw", out.reason)
many = res([{"k": f"c{i}", "v": i} for i in range(80)])
out = rc.render({"type": "bar", "title": "Many"}, many, COLORS)
check("at most 50 categories, the caption says how many were left out", out.png is not None and "first 50 of 80" in out.caption, out.caption)
pts = res([{"x": i, "y": i * 2} for i in range(2500)])
out = rc.render({"type": "scatter", "title": "Points"}, pts, COLORS)
check("at most 2,000 points", out.png is not None and "first 2000 of 2500" in out.caption, out.caption)
wide = res([{f"c{j}": f"v{i}-{j}" for j in range(12)} for i in range(30)])
out = rc.render({"type": "table", "title": "Wide"}, wide, COLORS)
check("a table shows at most 20 rows x 8 columns and says so", out.png is not None and "20 of 30 rows" in out.caption and "8 of 12 columns" in out.caption, out.caption)
out = rc.render({"type": "bar", "title": r"$\frac{1}{0}$ <b>x</b> %s {}"}, SALES, COLORS)
check("a title with math-text and markup characters is drawn as plain text", out.png is not None, out.reason)
kpi = rc.render({"type": "kpi", "title": "Revenue"}, res([{"total": 1234567.5}]), COLORS)
check("kpi: drawn from the first value", kpi.png is not None)
check("kpi: the first NUMBER of the first row (a label before it is skipped)", rc.render({"type": "kpi"}, SALES, COLORS).png is not None)
check("kpi: its metric column when set", rc.render({"type": "kpi", "y_col": "region"}, SALES, COLORS).png is None)
check("scatter with text on the x axis is not drawn, and says why", rc.render({"type": "scatter"}, SALES, COLORS).caption == "a scatter needs numbers on both axes")
check("a pie with a negative value is not drawn", rc.render({"type": "pie"}, res([{"k": "a", "v": 3}, {"k": "b", "v": -1}]), COLORS).png is None)
check("kpi without a number: not drawn", rc.render({"type": "kpi"}, res([{"t": "abc"}]), COLORS).png is None)
check("a hostile row value cannot break drawing", rc.render({"type": "table"}, res([{"a": "$x^{2}$", "b": "\x00\x1b[31m"}]), COLORS).png is not None)
bad_colors = {"accent": "red; x", "palette": ["javascript:", 5]}
check("colours that are not #rrggbb fall back to the Default", rc.render({"type": "pie"}, SALES, bad_colors).png is not None)


print("2. a scheduled export end to end", flush=True)
import socketserver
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
                    buf.append(d[1:] if d.startswith("..") else d)
                MAILS.append("".join(buf)); self.say("250 queued")
            elif verb == "QUIT": self.say("221 bye"); return
            else: self.say("502 no")
class TS(socketserver.ThreadingTCPServer):
    daemon_threads = True; allow_reuse_address = True
smtp = TS(("127.0.0.1", 0), Smtp); threading.Thread(target=smtp.serve_forever, daemon=True).start()

import web.app  # noqa: F401  (wires the governance gateway to the engine, as in the studio, where every export runs)
from web import auth, dashboards, email_reports, scheduled_exports
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
auth.create_user("pat", "patpass12345", "Pat", role="power_user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
email_reports.update_email_config(smtp_server="127.0.0.1", smtp_port=smtp.server_address[1], security="none", smtp_login=False,
                                  sender_email="reports@example.org", enabled=True)
D = {"id": "dash_rc", "name": "Sales <Weekly>", "style": {"preset": "earth"}, "widgets": [
    {"id": "w1", "type": "bar", "title": "By <region>", "query": "SELECT * FROM (VALUES ('north', 120), ('south', 80)) t(region, amount)"},
    {"id": "w2", "type": "world_map", "title": "Map widget", "query": "SELECT 'NL' AS c, 1 AS v"},
    {"id": "w3", "type": "line", "title": "Broken widget", "query": "SELECT secret_value FROM no_such_table_xyz WHERE x = 'quoted-4711'"},
    {"id": "w4", "type": "kpi", "title": "Total", "query": "SELECT 200 AS total"},
    {"id": "w5", "type": "text", "title": "Notes", "markdown": "hello"}]}
dashboards.save_dashboards_store([D])

def run(fmt):
    MAILS.clear()
    sid = scheduled_exports.create_schedule("dash_rc", f"weekly {fmt}", "daily", format=fmt, created_by="pat", enabled=False,
                                            email_enabled=True, email_recipients=["boss@example.org"])
    scheduled_exports.SCHEDULED_EXPORTS[sid]["enabled"] = True; scheduled_exports.save_schedules()
    scheduled_exports.execute_scheduled_export(sid)
    deadline = time.time() + 20
    while time.time() < deadline and not MAILS: time.sleep(0.2)
    scheduled_exports.load_schedules()
    return scheduled_exports.SCHEDULED_EXPORTS[sid], (email.message_from_string(MAILS[0]) if MAILS else None)

from web import report_charts as _rc
_render = _rc.render
def _render_with_refresh(*a, **k):          # the page lists the schedules while a run is going: that reloads the file
    scheduled_exports.list_schedules()
    return _render(*a, **k)
_rc.render = _render_with_refresh
sched, msg = run("png")
_rc.render = _render
check("the png export sent a mail", msg is not None, sched)
parts = list(msg.walk()) if msg else []
html = next((p.get_payload(decode=True).decode() for p in parts if p.get_content_type() == "text/html"), "")
imgs = [p for p in parts if p.get_content_type() == "image/png"]
inline = [p for p in imgs if p.get("Content-ID")]
attached = [p for p in parts if p.get_content_disposition() == "attachment" and (p.get_filename() or "").endswith(".png")]
check("the charts are inline: bar and kpi as cid images", len(inline) == 2 and all(f"cid:{p['Content-ID'].strip('<>')}" in html for p in inline), (len(inline), html[:300]))
check("...in the dashboard's order (bar before kpi)", html.find("By &lt;region&gt;") < html.find("Total") and html.find("By &lt;region&gt;") > 0)
check("...and attached as PNG files too", len(attached) == 2, [p.get_filename() for p in attached])
check("the mail is multipart/related around the HTML", any(p.get_content_type() == "multipart/related" for p in parts))
check("titles and the dashboard name are escaped", "Sales &lt;Weekly&gt;" in html and "<region>" not in html and "<Weekly>" not in html)
check("the widget that is not drawn is listed as not shown", "Map widget" in html and "not shown in e-mail" in html)
check("the failed widget is listed as could not run", "Broken widget" in html and "could not run" in html)
check("...without the engine's text (it can quote values)", "quoted-4711" not in html and "no_such_table_xyz" not in html and "secret_value" not in html)
check("an Open the dashboard link to the studio", "https://studio.example.test/?dashboard=dash_rc" in html)
check("the header uses the dashboard's accent (earth), not the old orange", "#b45309" in html and "#FF3621" not in html)
check("the text block widget is neither drawn nor called failed", "Notes" not in html)
check("run status partial (1 of 4 widgets failed)", sched.get("last_run_status") == "partial", sched.get("last_run_status"))
errs = sched.get("last_run_errors") or []
check("last_run_errors names the failed widget with an error class only", len(errs) == 1 and errs[0].get("title") == "Broken widget"
      and "quoted-4711" not in str(errs) and "no_such_table" not in str(errs), errs)
check("the e-mail went out as sent", sched.get("last_email_status") == "sent", sched)

sched, msg = run("csv")
attached = [p.get_filename() for p in (msg.walk() if msg else []) if p.get_content_disposition() == "attachment"]
check("a csv export attaches one file per widget that ran (not the failed one)", len(attached) == 3 and not any("Broken" in a for a in attached), attached)
check("...and reports partial too", sched.get("last_run_status") == "partial" and len(sched.get("last_run_errors") or []) == 1, sched.get("last_run_status"))
check("file names are safe", all(re.fullmatch(r"[A-Za-z0-9._-]+", a) for a in attached), attached)

dashboards.save_dashboards_store([{**D, "widgets": [D["widgets"][2]]}])
sched, msg = run("png")
check("every widget failed: status failed", sched.get("last_run_status") == "failed", sched.get("last_run_status"))
smtp.shutdown()

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
