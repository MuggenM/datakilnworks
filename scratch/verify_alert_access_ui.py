#!/usr/bin/env python3
"""Alerts page per user (Playwright, host /usr/bin/python3): the owner creates and runs an alert; someone it is shared with sees its status
but no values and no buttons to change or run it; private alerts are not listed; signing in as somebody else in the same tab keeps nothing
of the previous user's alerts; a refused check says why. Throwaway studio `alui` on port 8129. ARTIFACT_DIR receives screenshots."""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8129"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
sh("docker", "rm", "-f", "alui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "alui", "-p", "127.0.0.1:8129:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = sh("docker", "exec", "alui", "python", "-c",
       "import sys;sys.path.insert(0,'/workspace');from web import auth;auth.create_user('bob','bobpass1234','Bob',role='user');"
       "c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("bob's account exists", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1700, "height": 1000}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text[:200]) if m.type == "error" and "Failed to load resource" not in m.text else None)
        sent = []
        page.on("request", lambda q: sent.append(q) if "/api/alerts" in q.url else None)
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        row = lambda name: page.locator("tr", has=page.locator(f"div:text-is('{name}')"))
        def sign_in(user, pw):
            page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            page.fill("input[x-ref=loginUsernameInput]", user); page.fill("input[type=password]:visible", pw); page.keyboard.press("Enter")
            page.wait_for_function("u => { const d = Alpine.$data(document.body); return d.isAuthenticated && d.currentUser?.username === u && d.alerts.length > 0; }", arg=user, timeout=60000)

        print("the owner")
        page.goto(BASE); sign_in("admin", "adminpassword123")
        page.evaluate("() => { Alpine.$data(document.body).currentView = 'alerts'; }")
        def create(name, shared, sql="SELECT 4242 AS v"):
            page.click("button:visible:has-text('Create Alert')")
            page.fill("input[x-model='alertForm.name']", name); page.fill("textarea[x-model='alertForm.custom_query']", sql)
            page.fill("input[x-model='alertForm.target_column']", "v")
            page.set_checked("input[x-model='alertForm.is_shared']", shared)
            page.locator("form:has(input[x-model='alertForm.name']) button[type=submit]").click()
            row(name).wait_for(state="visible", timeout=20000)
        create("shared-one", True); create("private-one", False); create("failing-one", False, "SELECT v FROM nowhere_at_all")
        row("shared-one").locator("button[title*=Run]").click()
        page.wait_for_function("() => Alpine.$data(document.body).alerts.find(a => a.name === 'shared-one').last_value === '4242'", timeout=30000)
        check("the owner sees the value", "4242" in row("shared-one").inner_text(), row("shared-one").inner_text())
        check("the owner has all six buttons (Deliveries included)", row("shared-one").locator("button:visible").count() == 6
              and row("shared-one").locator("[data-testid=alert-deliveries]").is_visible())
        row("failing-one").locator("button[title*=Run]").click()
        page.wait_for_function("() => Alpine.$data(document.body).alerts.find(a => a.name === 'failing-one').state === 'ERROR'", timeout=30000)
        row("failing-one").click()
        page.wait_for_selector("[data-test=alert-error]", state="visible", timeout=10000)
        check("a failed check says so and why", page.locator("text=CHECK FAILED").is_visible() and "nowhere_at_all" in page.inner_text("[data-test=alert-error]")
              and not page.locator("text=SYSTEM HEALTHY").is_visible())
        page.screenshot(path=f"{ART}/alerts_owner.png")
        check("no request names a user", sent and not any("user=" in q.url or "x-user" in q.headers or '"user"' in (q.post_data or "") for q in sent))

        print("somebody else, in the same tab")
        page.evaluate("() => { Alpine.$data(document.body).logout(); }")
        page.wait_for_function("() => !Alpine.$data(document.body).isAuthenticated", timeout=15000)
        left = data("JSON.stringify([d.alerts, d.selectedAlert, d.alertsSummary.recent_triggered, d.alertHistory])")
        check("signing out clears the alerts", left == "[[],null,[],[]]", left)
        sign_in("bob", "bobpass1234")
        page.evaluate("() => { Alpine.$data(document.body).currentView = 'alerts'; }")
        row("shared-one").wait_for(state="visible", timeout=20000)
        check("private alerts of others are not listed", row("private-one").count() == 0 and "private-one" not in data("JSON.stringify(d.alerts)"))
        text = row("shared-one").inner_text()
        check("the shared alert shows its status, not its value", "TRIGGERED" in text and "only for its owner" in text and "4242" not in text, text)
        check("its value is nowhere in the page's data", "\"last_value\":\"4242\"" not in data("JSON.stringify([d.alerts, d.alertsSummary])"))
        check("only the history button is left", row("shared-one").locator("button:visible").count() == 1)
        row("shared-one").click()
        page.locator("text=BREACH DETECTED").wait_for(state="visible", timeout=10000)
        check("no Run or Edit in the details", not page.locator("button:visible:has-text('Edit Alert')").count() and not page.locator("button:visible:has-text('Run Check')").count())
        row("shared-one").locator("button:visible").click()
        page.locator("h3:has-text('Evaluation History')").wait_for(state="visible", timeout=10000)
        page.wait_for_function("() => Alpine.$data(document.body).alertHistory.length > 0", timeout=15000)
        check("the history has the status without the value", data("d.alertHistory.every(e => e.observed_value === null && e.state === 'TRIGGERED')")
              and not page.locator("button:visible:has-text('Run Check Now')").count(), data("JSON.stringify(d.alertHistory)"))
        page.wait_for_timeout(500); page.screenshot(path=f"{ART}/alerts_viewer.png")
        check("no JavaScript errors", not errors, errors[:5])
        b.close()
finally:
    if FAIL: print(sh("docker", "logs", "--tail", "25", "alui").stderr[-2500:])
    sh("docker", "rm", "-f", "alui")
print(f"\n{len(FAIL)} FAILED: {FAIL}" if FAIL else "\nAll checks passed.")
sys.exit(1 if FAIL else 0)
