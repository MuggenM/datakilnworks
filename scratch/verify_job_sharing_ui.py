#!/usr/bin/env python3
"""Sharing a job in the page (Playwright, /usr/bin/python3; design docs/superpowers/specs/2026-12-30-share-a-job-design.md): the owner
sees Share (levels VIEW and RUN), a View grantee sees the job marked "Shared by ... · view only" with no Run / Edit / Delete / Pause /
Share, a read-only graph and panel, and no task logs on the run page; a Run grantee can run it and sees the logs and Repair, but cannot
edit it. No page errors. Starts its own throwaway studio `jsui` on 8159 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_job_sharing_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow

SETUP = """
from web import auth
for name, role in (("paula", "power_user"), ("vera", "user"), ("ron", "user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
"""
BASE, STUDIO = _ui_studio.self_started("jsui", 8159, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

JOB = {"id": "pjob", "name": "Nightly load", "description": "shared job", "enabled": False, "schedule_cron": "",
       "tasks": [{"id": "load", "name": "load", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 1 AS one"}},
                 {"id": "check", "name": "check", "type": "sql", "depends_on": ["load"],
                  "parameters": {"query": "SELECT CAST(s AS INTEGER) FROM (SELECT 'LEAK' || 'VALUE' AS s)"}}]}


def sign_in(page, user):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": "userpass1234"})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)


def open_job(page):
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'jobs'; await d.fetchJobs(); }")
    page.wait_for_function("() => (Alpine.$data(document.body).jobs || []).some(j => j.id === 'pjob')", timeout=30000)
    page.evaluate("() => { const d = Alpine.$data(document.body); d.selectJob(d.jobs.find(j => j.id === 'pjob')); }")
    page.wait_for_timeout(2000)


def visible(page, tid):
    loc = page.locator(f"[data-testid={tid}]")
    return loc.count() > 0 and loc.first.is_visible()


def open_run(page, run_id):
    page.evaluate(f"() => Alpine.$data(document.body).openRunView('{run_id}')")
    page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.runView && d.runView.run && d.runView.run.run_id; }", timeout=30000)
    page.evaluate("() => { const d = Alpine.$data(document.body); d.runView.selTask = 'check'; }")
    page.wait_for_timeout(1200)


with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1500, "height": 950})
    page = _ui_slow.apply(ctx.new_page())
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.add_init_script("try { localStorage.setItem('dkwJobView', 'graph'); } catch (e) {}")

    print("the owner")
    sign_in(page, "paula")
    r = page.request.post(f"{BASE}/api/jobs", data=JOB)
    check("paula saves a job", r.ok, r.text()[:200])
    r = page.request.post(f"{BASE}/api/jobs/pjob/run", data={"wait": True}, timeout=120000)
    run_id = r.json().get("run_id")
    check("its run fails at the second task", r.ok and r.json().get("status") == "FAILED", r.text()[:200])
    open_job(page)
    for tid in ("job-run-now", "job-edit", "job-delete", "job-pause", "job-share"):
        check(f"owner: {tid} is shown", visible(page, tid))
    check("owner: no 'shared' label", not visible(page, "job-shared-pill"))
    page.locator("[data-testid=job-share]").click()
    page.wait_for_function("() => Alpine.$data(document.body).shareDlg.open && Alpine.$data(document.body).shareDlg.permissions.length", timeout=20000)
    perms = page.evaluate("() => Alpine.$data(document.body).shareDlg.permissions")
    check("the Share dialog offers View and Run, nothing more", perms == ["VIEW", "RUN"], perms)
    page.evaluate("() => Alpine.$data(document.body).shareDlg.open = false")
    ids = page.request.get(f"{BASE}/api/principals?q=").json()
    uid = {u["name"] if "name" in u else u.get("username"): u["principal"] for u in ids.get("users", [])}
    for who, perm in (("vera", "VIEW"), ("ron", "RUN")):
        r = page.request.post(f"{BASE}/api/grants/job/pjob", data={"principal": uid.get(who) or f"user:{who}", "permission": perm})
        check(f"paula shares {perm} with {who}", r.ok, r.text()[:200])

    print("a View grantee")
    sign_in(page, "vera")
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'jobs'; await d.fetchJobs(); d.selectedJob = null; }")
    page.wait_for_timeout(1500)
    check("the table marks it 'shared: view'", page.locator("[data-testid=jobs-shared]", has_text="shared: view").count() == 1)
    check("...without a Run button", page.locator("[data-testid=jobs-run]:visible").count() == 0)
    open_job(page)
    pill = page.locator("[data-testid=job-shared-pill]")
    check("the job says 'Shared by paula · view only'", pill.is_visible() and "Shared by paula" in pill.inner_text() and "view only" in pill.inner_text(),
          pill.inner_text() if pill.count() else "")
    for tid in ("job-run-now", "job-edit", "job-delete", "job-pause", "job-share", "job-schedule-btn"):
        check(f"view: {tid} is not shown", not visible(page, tid))
    check("the graph says it is read only, no Add task", visible(page, "graph-readonly") and not visible(page, "graph-add-sql"))
    page.evaluate("() => { Alpine.$data(document.body).graphSel = 'load'; }"); page.wait_for_timeout(600)
    dis = page.evaluate("() => { const f = document.querySelector('[data-testid=graph-task-panel]'); return f ? f.disabled : null; }")
    check("the task panel cannot be edited", dis is True, dis)
    open_run(page, run_id)
    check("the run page shows no task log, and says why", not visible(page, "run-task-log") and visible(page, "run-task-log-hidden"))
    check("...nor the value from the error anywhere on the page", "LEAKVALUE" not in page.content())
    check("...no Repair", page.locator("[data-testid=run-repair]:visible").count() == 0)

    print("a Run grantee")
    sign_in(page, "ron")
    open_job(page)
    pill = page.locator("[data-testid=job-shared-pill]")
    check("the job says 'you can run it'", pill.is_visible() and "you can run it" in pill.inner_text(), pill.inner_text() if pill.count() else "")
    check("run: Run now is shown", visible(page, "job-run-now"))
    for tid in ("job-edit", "job-delete", "job-pause", "job-share"):
        check(f"run: {tid} is not shown", not visible(page, tid))
    open_run(page, run_id)
    log = page.locator("[data-testid=run-task-log]")
    check("the run page shows the task's error", log.is_visible() and "LEAKVALUE" in log.inner_text(), log.inner_text()[:200] if log.count() else "")
    check("...and Repair", page.locator("[data-testid=run-repair]:visible").count() == 1)
    page.screenshot(path=os.path.join(os.environ.get("ARTIFACT_DIR", "/tmp"), "job_sharing_run.png"))

    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
