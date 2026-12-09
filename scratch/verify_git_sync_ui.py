#!/usr/bin/env python3
"""UI check of the Git panel of Project files (Playwright, /usr/bin/python3 on the HOST) against the CI services stack's Gitea
(profile `git`, repo ga/dbt-sync-ui) and a throwaway studio `gsui` on the stack's network (scratch/_ui_studio.py):
    ci/services/up.sh git; set -a; . ci/services/out/git.env; set +a; /usr/bin/python3 scratch/verify_git_sync_ui.py; ci/services/down.sh"""
import json, os, sys, time
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps)
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _services, _ui_studio  # noqa: E402
BASE = _ui_studio.BASE
GIT_HOST, TOK = os.environ.get("GIT_HOST", ""), os.environ.get("TOK", "")     # from the stack's git.env; no default
if not GIT_HOST and not _services.require_or_skip("Gitea", "", 3000):
    sys.exit(0)
ST = _ui_studio.Studio("gsui", {"DBT_PROJECT_DIR": "/tmp/dbt_ui", "GIT_REMOTE_URL": f"http://{GIT_HOST}/ga/dbt-sync-ui.git", "GIT_TOKEN": TOK})
READY = ST.start()
if READY and not ST.require("Gitea", *_services.host_port(GIT_HOST, 3000)):
    ST.stop(); sys.exit(0)
OUT = os.getenv("ARTIFACT_DIR", "/tmp/git_ui_shots"); os.makedirs(OUT, exist_ok=True)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)
check("the throwaway studio started", READY, "" if READY else ST.logs())
try:
    if not READY:
        raise SystemExit(1)
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1100}); page = _ui_slow.apply(ctx.new_page())
        errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
        check("login", ctx.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"}).ok)
        page.goto(BASE, wait_until="networkidle"); time.sleep(1)
        page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'dbt'; await d.fetchDbtAll(); }")
        page.click("button:has-text('Project files'):visible")
        panel = page.locator("[data-testid=git-panel]:visible")
        panel.wait_for(timeout=30000)               # the modal loads the project files and the Git status first: slow on a shared runner
        check("panel offers Connect before connecting", panel.locator("[data-testid=git-connect]").is_visible())
        panel.locator("[data-testid=git-connect]").click()
        panel.locator("[data-testid=git-message]").wait_for(timeout=15000)   # seeded files are uncommitted changes
        check("connected; seeded files show as changes", panel.locator("text=uncommitted change").is_visible())
        check("Commit disabled without a message", panel.locator("[data-testid=git-commit]").is_disabled())
        panel.locator("[data-testid=git-message]").fill("initial dbt project")
        panel.locator("[data-testid=git-commit]").click()
        panel.locator("text=Committed").wait_for(timeout=15000)
        check("commit reported", True)
        time.sleep(0.7)
        check("Push enabled (ahead 1)", panel.locator("[data-testid=git-push]").is_enabled())
        panel.locator("[data-testid=git-push]").click(); panel.locator("text=Pushed.").wait_for(timeout=15000)
        check("push reported, ahead 0", "ahead 0" in panel.inner_text())
        page.screenshot(path=f"{OUT}/git_panel.png")
        # an unprivileged view: non-admin gets 403
        check("no page errors", not errs, errs)
        b.close()
finally:
    if FAIL: print(ST.logs())
    ST.stop()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS"); sys.exit(1 if FAIL else 0)
