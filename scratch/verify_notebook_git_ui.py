#!/usr/bin/env python3
"""UI check of Workspace > Git (Playwright, /usr/bin/python3 on the HOST) against the CI services stack's Gitea (profile `git`,
repo ga/nb-ui) and a throwaway studio `ngui` on the stack's network whose Shared folder holds one file, h.py:
    ci/services/up.sh git; set -a; . ci/services/out/git.env; set +a; /usr/bin/python3 scratch/verify_notebook_git_ui.py; ci/services/down.sh"""
import json, os, sys, time
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps)
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _services, _ui_studio  # noqa: E402
BASE = _ui_studio.BASE
GIT_HOST, TOK = os.environ.get("GIT_HOST", ""), os.environ.get("TOK", "")     # from the stack's git.env; no default
if not GIT_HOST and not _services.require_or_skip("Gitea", "", 3000):
    sys.exit(0)
ST = _ui_studio.Studio("ngui", {"NOTEBOOKS_DIR": "/tmp/nb_ui", "NOTEBOOKS_GIT_REMOTE_URL": f"http://{GIT_HOST}/ga/nb-ui.git", "GIT_TOKEN": TOK})
READY = ST.start()
if READY and not ST.require("Gitea", *_services.host_port(GIT_HOST, 3000)):
    ST.stop(); sys.exit(0)
if READY:
    ST.sh("mkdir -p /tmp/nb_ui/Shared && printf 'def helper():\\n    return 1\\n' > /tmp/nb_ui/Shared/h.py")
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)
check("the throwaway studio started", READY, "" if READY else ST.logs())
try:
    if not READY:
        raise SystemExit(1)
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1000}); page = _ui_slow.apply(ctx.new_page())
        errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
        check("login", ctx.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"}).ok)
        page.goto(BASE, wait_until="networkidle"); time.sleep(1)
        page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'workspace'; await d.fetchWorkspaceTree(); }")
        page.locator("[data-testid=nb-git-open]:visible").click()
        m = page.locator("[data-testid=nb-git-modal]:visible"); m.wait_for(timeout=8000)
        m.locator("[data-testid=nb-git-connect]").wait_for(timeout=8000)      # status is fetched after the modal opens
        check("Connect offered", True)
        m.locator("[data-testid=nb-git-connect]").click(); m.locator("[data-testid=nb-git-message]").wait_for(timeout=15000)
        check("Shared file shows as a change", "h.py" in m.inner_text())
        m.locator("[data-testid=nb-git-message]").fill("shared helpers"); time.sleep(0.3)
        m.locator("[data-testid=nb-git-commit]").click(); m.locator("text=/^Committed [0-9a-f]+/").wait_for(timeout=15000); time.sleep(0.7)
        m.locator("[data-testid=nb-git-push]").click(); m.locator("text=/^Pushed\\.$/").wait_for(timeout=15000)
        check("pushed, ahead 0", "ahead 0" in m.inner_text())
        page.screenshot(path="/tmp/nb_git.png")
        check("no page errors", not errs, errs)
        b.close()
finally:
    if FAIL: print(ST.logs())
    ST.stop()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS"); sys.exit(1 if FAIL else 0)
