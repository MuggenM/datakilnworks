#!/usr/bin/env python3
"""A page left open across a studio update offers a reload (Playwright, host /usr/bin/python3). Signing out and in does
not reload the page, so it used to keep running the old code without saying so (hand test L1).
Throwaway studio `vnui` on port 8133, started on a COPY of web/ that the script then "updates" (one line added to the
template). Checks: no notice while nothing changed; GET /api/studio/version needs a session; after the update the notice
appears (here triggered at once instead of after 5 minutes), "Later" hides it for that version, a further update brings it
back, Reload loads the new page and the notice is gone. ARTIFACT_DIR receives screenshots."""
import os, shutil, subprocess, sys, tempfile, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8133"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
WEB = tempfile.mkdtemp(prefix="vnui_web_")
shutil.rmtree(WEB); shutil.copytree(os.path.join(ROOT, "web"), WEB, ignore=shutil.ignore_patterns("__pycache__"))
os.chmod(WEB, 0o755)
TEMPLATE = os.path.join(WEB, "templates", "index.html")
def update(tag):
    with open(TEMPLATE, "a") as f:
        f.write(f"\n<!-- update {tag} -->\n")
sh("docker", "rm", "-f", "vnui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "vnui", "-p", "127.0.0.1:8133:8891",
   "-v", f"{WEB}:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = sh("docker", "exec", "vnui", "python", "-c",
           "import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    r = sh("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", f"{BASE}/api/studio/version")
    check("the version needs a session", r.stdout == "401", r.stdout)
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1000}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        notice = page.locator("[data-testid=studio-update]")

        def sign_in():
            page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            page.fill("input[x-ref=loginUsernameInput]", "admin"); page.fill("input[type=password]:visible", "adminpassword123"); page.keyboard.press("Enter")
            page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)

        def check_now():
            page.evaluate("() => Alpine.$data(document.body).checkStudioVersion()")
            page.wait_for_timeout(500)

        page.goto(BASE); sign_in()
        first = page.evaluate("() => document.querySelector('meta[name=\"dkw-version\"]').content")
        check("the page carries its version", len(first) == 16, first)
        check_now()
        check("no notice while nothing changed", not notice.is_visible())

        print("the studio is updated")
        update(1)
        check_now()
        try:
            notice.wait_for(state="visible", timeout=10000); shown = True
        except Exception:
            shown = False
        check("the notice offers a reload", shown and "studio was updated" in notice.inner_text(), notice.inner_text() if shown else "")
        page.screenshot(path=f"{ART}/version_notice.png")
        notice.get_by_role("button", name="Later").click()
        notice.wait_for(state="hidden", timeout=5000)
        check_now()
        check("Later hides it for that version", not notice.is_visible())
        update(2)
        check_now()
        try:
            notice.wait_for(state="visible", timeout=10000); shown = True
        except Exception:
            shown = False
        check("a further update brings it back", shown)
        with page.expect_navigation(timeout=30000):
            notice.get_by_role("button", name="Reload").click()
        page.wait_for_function("() => window.Alpine && Alpine.$data(document.body).isAuthenticated", timeout=60000)
        now = page.evaluate("() => document.querySelector('meta[name=\"dkw-version\"]').content")
        check("Reload loads the new page", now not in ("", first), (first, now))
        check_now()
        check("...and the notice is gone", not notice.is_visible())
        check("no JavaScript errors", not errors, errors)
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "vnui")
        shutil.rmtree(WEB, ignore_errors=True)
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
