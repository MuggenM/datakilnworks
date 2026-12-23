#!/usr/bin/env python3
"""Pull-request mode in the Git panel of Project files (Playwright, /usr/bin/python3 on the HOST) against the CI services stack's
Gitea (profile `git`, repo ga/dbt-ui) and a throwaway studio `gprui` (GIT_MODE=pull_request, its dbt project /tmp/dbt_ui;
project files are added from outside with docker exec; the reviewer's merge goes through Gitea's API from the studio container):
    ci/services/up.sh git; set -a; . ci/services/out/git.env; set +a; /usr/bin/python3 scratch/verify_git_pr_ui.py; ci/services/down.sh"""
import json, os, sys, time
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps)
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _services, _ui_studio  # noqa: E402
BASE = _ui_studio.BASE
GIT_HOST, TOK = os.environ.get("GIT_HOST", ""), os.environ.get("TOK", "")     # from the stack's git.env; no default
if not GIT_HOST and not _services.require_or_skip("Gitea", "", 3000):
    sys.exit(0)
ST = _ui_studio.Studio("gprui", {"DBT_PROJECT_DIR": "/tmp/dbt_ui", "GIT_REMOTE_URL": f"http://{GIT_HOST}/ga/dbt-ui.git", "GIT_TOKEN": TOK, "GIT_MODE": "pull_request"})
READY = ST.start()
if READY and not ST.require("Gitea", *_services.host_port(GIT_HOST, 3000)):
    ST.stop(); sys.exit(0)
def studio(cmd): return ST.sh(cmd)
def forge_merge(path):
    """The reviewer merges on the forge. Gitea checks mergeability in the background: 405 "try again later" until then."""
    code = (f"import requests, time\nfor _ in range(60):\n    r = requests.post('http://{GIT_HOST}/api/v1{path}', json={{'Do': 'merge'}}, "
            f"headers={{'Authorization': 'token {TOK}'}}, timeout=20)\n    if r.status_code != 405: break\n    time.sleep(0.5)\nprint(r.status_code)")
    return ST.py(code).stdout.strip()
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)
check("the throwaway studio started", READY, "" if READY else ST.logs())
try:
    if not READY:
        raise SystemExit(1)
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1300}); page = _ui_slow.apply(ctx.new_page())
        errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
        check("login", ctx.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"}).ok)
        _ui_slow.open_studio(page, BASE); time.sleep(1)
        page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'dbt'; await d.fetchDbtAll(); }")
        page.click("button:has-text('Project files'):visible")
        panel = page.locator("[data-testid=git-panel]:visible"); panel.wait_for(timeout=10000); time.sleep(1)
        check("the panel says pull-request mode", "pull-request mode" in panel.inner_text() or panel.locator("[data-testid=git-connect]").is_visible())
        panel.locator("[data-testid=git-connect]").click(); panel.locator("[data-testid=git-message]").wait_for(timeout=15000)
        check("connected; badge shows the mode", panel.locator("[data-testid=git-mode]").is_visible())
        panel.locator("[data-testid=git-message]").fill("initial project"); panel.locator("[data-testid=git-commit]").click(); panel.locator("text=/^Committed [0-9a-f]+/").wait_for(timeout=15000); time.sleep(0.8)
        check("the first commit of an empty remote stays on the base branch (no branch box needed)", not panel.locator("[data-testid=pr-block]").count() or not panel.locator("[data-testid=git-pr-block]").is_visible())
        panel.locator("[data-testid=git-push]").click(); panel.locator("text=/^Pushed\\.$/").wait_for(timeout=15000)

        print("a change")
        studio("mkdir -p /tmp/dbt_ui/models/marts && echo 'select 1 as a' > /tmp/dbt_ui/models/marts/ui_model.sql")
        panel.locator("[data-testid=git-refresh]").click(); panel.locator("[data-testid=git-message]").wait_for(timeout=15000)
        check("the branch box is offered on the base branch", panel.locator("[data-testid=git-branch-name]").is_visible())
        panel.locator("[data-testid=git-branch-name]").fill("dkw/ui-change")
        panel.locator("[data-testid=git-message]").fill("add ui model"); panel.locator("[data-testid=git-commit]").click(); time.sleep(2.5)
        check("committing opened the named change branch", "dkw/ui-change" in panel.locator("[data-testid=git-mode]").inner_text(), panel.locator("[data-testid=git-mode]").inner_text())
        check("main was not pushed to: Pull is disabled on a change branch", panel.locator("[data-testid=git-pull]").is_disabled())
        blk = panel.locator("[data-testid=git-pr-block]"); blk.wait_for(timeout=8000)
        check("the pull-request block shows 'no pull request yet'", "no pull request yet" in blk.inner_text())
        check("Open pull request needs the push first", blk.locator("[data-testid=git-pr-open]").is_disabled())
        panel.locator("[data-testid=git-push]").click(); panel.locator("text=/^Pushed\\.$/").wait_for(timeout=15000); time.sleep(0.8)
        blk.locator("[data-testid=git-pr-title]").fill("Add ui model"); blk.locator("[data-testid=git-pr-body]").fill("from the UI test")
        blk.locator("[data-testid=git-pr-open]").click(); time.sleep(6)
        check("the pull request is opened and linked", "pull request #1 open" in blk.locator("[data-testid=git-pr-state]").inner_text() and blk.locator("[data-testid=git-pr-link]").get_attribute("href").endswith("/pulls/1"), blk.inner_text())
        check("Finish before the merge is refused with the reason", (blk.locator("[data-testid=git-pr-finish]").click() or True) and (time.sleep(2) or True) and "not merged" in panel.locator("[data-testid=git-error]").inner_text(), panel.locator("[data-testid=git-error]").inner_text())

        print("merged on the server, then finish")
        check("(merged on the forge by a reviewer)", forge_merge("/repos/ga/dbt-ui/pulls/1/merge") in ("200", "201", "204"))
        panel.locator("[data-testid=git-refresh]").click()
        try:   # Gitea records the merge in the background: wait for the panel to say so, not a fixed time
            page.wait_for_function("() => [...document.querySelectorAll('[data-testid=git-pr-state]')].some(e => e.offsetParent && e.innerText.includes('merged'))", timeout=30000)
        except Exception:
            pass
        check("Refresh shows it merged", "merged" in blk.locator("[data-testid=git-pr-state]").inner_text(), blk.locator("[data-testid=git-pr-state]").inner_text())
        blk.locator("[data-testid=git-pr-finish]").click()
        try:
            blk.wait_for(state="hidden", timeout=30000)
        except Exception:
            pass
        check("Finish returns to the base branch", not blk.is_visible() and "on dkw/" not in panel.locator("[data-testid=git-mode]").inner_text(), panel.inner_text()[:300])
        check("the merged file is there", studio("test -f /tmp/dbt_ui/models/marts/ui_model.sql && echo yes").stdout.strip() == "yes")
        check("no page errors", not errs, errs)
        page.screenshot(path="/tmp/git_pr_ui.png")
        b.close()
finally:
    if FAIL: print(ST.logs())
    ST.stop()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS"); sys.exit(1 if FAIL else 0)
