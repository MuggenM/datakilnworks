#!/usr/bin/env python3
"""An ended session is shown, not silent (Playwright, host /usr/bin/python3): when the server ends the session (here: revoked,
as after the 24 h lifetime), the next action brings up the sign-in dialog saying the session has ended; signing in again
works; a 401 of one route while the session is still alive signs nobody out; a refused dashboard creation shows its error.
Throwaway studio `seui` on port 8132. ARTIFACT_DIR receives screenshots."""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8132"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
sh("docker", "rm", "-f", "seui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "seui", "-p", "127.0.0.1:8132:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = sh("docker", "exec", "seui", "python", "-c",
           "import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1000}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")

        def sign_in():
            page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            page.fill("input[x-ref=loginUsernameInput]", "admin"); page.fill("input[type=password]:visible", "adminpassword123"); page.keyboard.press("Enter")
            page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)

        page.goto(BASE); sign_in()
        page.evaluate("() => { Alpine.$data(document.body).currentView = 'dashboards'; }")

        print("a route's own 401 while the session lives")
        page.route("**/api/fake-refusal", lambda route: route.fulfill(status=401, content_type="application/json", body='{"detail":"no"}'))
        page.evaluate("() => fetch('/api/fake-refusal')")
        page.wait_for_timeout(1500)
        check("still signed in, no dialog", data("d.isAuthenticated && !d.showLoginModal"))

        print("a refused dashboard creation")
        page.route("**/api/dashboards", lambda route: route.fulfill(status=500, content_type="application/json", body='{"detail":"disk full (test)"}')
                   if route.request.method == "POST" else route.continue_())
        page.evaluate("() => { Alpine.$data(document.body).showNewDashboardModal = true; }")
        page.fill("input[x-model='newDashboardForm.name']", "Will fail")
        page.locator("button:visible", has_text="Create").last.click()
        try:
            page.wait_for_selector("text=/could not be created: disk full \\(test\\)/", timeout=10000); shown = True
        except Exception:
            shown = False
        check("the error is shown", shown)
        page.unroute("**/api/dashboards")

        print("the session ends on the server")
        r = sh("docker", "exec", "seui", "python", "-c",
               "import sys;sys.path.insert(0,'/workspace');from web import auth, sessions;"
               "print(sessions.revoke_all(auth.get_user_by_username('admin')['id'], 'test: session lifetime over'))")
        check("the session was ended on the server", r.returncode == 0 and r.stdout.strip() not in ("", "0"), (r.stdout, r.stderr[-300:]))
        page.fill("input[x-model='newDashboardForm.name']", "After expiry")
        page.locator("button:visible", has_text="Create").last.click()
        try:
            page.wait_for_selector("text=Your session has ended. Sign in again to continue.", state="visible", timeout=15000); shown = True
        except Exception:
            shown = False
        check("the sign-in dialog says the session has ended", shown and data("d.showLoginModal && !d.isAuthenticated"))
        page.screenshot(path=f"{ART}/session_ended.png")
        sign_in()
        check("signing in again works and clears the message", data("d.isAuthenticated && !d.loginForm.error"))
        page.evaluate("() => { Alpine.$data(document.body).showNewDashboardModal = true; }")
        page.fill("input[x-model='newDashboardForm.name']", "After sign-in")
        page.locator("button:visible", has_text="Create").last.click()
        page.wait_for_function("() => (Alpine.$data(document.body).dashboards || []).some(x => x.name === 'After sign-in')", timeout=20000)
        check("and creating a dashboard works again", True)
        check("no JavaScript errors", not errors, errors)
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "seui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
