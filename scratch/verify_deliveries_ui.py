#!/usr/bin/env python3
"""Message deliveries in the page (Playwright, /usr/bin/python3): the user menu's *Message deliveries* lists a power user's own send
attempts only (channel, target, source, outcome with its reason), the channel / *failed only* filters work, a job's *Deliveries*
button opens the list filtered to that job (*Show all items* clears it), an admin sees every entry with its owner (the portal's too),
a plain user who owns nothing sees "No messages"; zero page errors. Starts its own throwaway studio `dlui` on 8163 (locally with
DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_deliveries_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
from web import auth, deliveries
for name, role in (("pat", "power_user"), ("una", "user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
deliveries.record("email", "ops@example.org", {"source": "alert", "source_id": "al_1", "owner": "pat"}, True)
deliveries.record("slack", "team-slack", {"source": "job", "source_id": "pjob", "owner": "pat"}, False, "HTTP 500")
deliveries.record("teams", "ops-teams", {"source": "job", "source_id": "pjob", "owner": "pat"}, True)
deliveries.record("email", "boss@example.org", {"source": "export", "source_id": "sched_9", "owner": "admin"}, True)
deliveries.record("webhook", "approvers", {"source": "portal", "source_id": "ds_1", "owner": ""}, False, "timed out")
"""
BASE, STUDIO = _ui_studio.self_started("dlui", 8163, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"
SHOTS = os.environ.get("ARTIFACT_DIR", "")
JOB = {"id": "pjob", "name": "Nightly load", "enabled": False, "schedule_cron": "",
       "tasks": [{"id": "load", "name": "load", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 1 AS one"}}]}


def sign_in(page, user, password="userpass1234"):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.evaluate(f"{J}.showSettingsModal = false")
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)


def open_from_menu(page):
    page.locator("button[\\@click='userMenuOpen = !userMenuOpen']").first.click()
    page.locator("[data-testid=menu-deliveries]").click()
    page.wait_for_selector("[data-testid=deliveries-modal]:visible", timeout=10000)
    page.wait_for_function(f"() => !{J}.dlv.loading", timeout=20000)


def rows(page):
    return [r.inner_text() for r in page.locator("[data-testid=dlv-row]").all()]


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 1500, "height": 1000})
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))

    print("a power user")
    sign_in(page, "pat")
    open_from_menu(page)
    r = rows(page)
    check("lists pat's three entries only", len(r) == 3 and not any("boss@" in x or "approvers" in x for x in r), r)
    check("...with channel, target, source and outcome", any("Slack" in x and "team-slack" in x and "Job pjob" in x and "failed: HTTP 500" in x for x in r), r)
    check("...and no owner column for a non-admin", "OWNER" not in page.locator("[data-testid=deliveries-modal] thead").inner_text().upper())
    page.locator("[data-testid=dlv-failed]").check()
    page.wait_for_function(f"() => !{J}.dlv.loading", timeout=20000)
    r = rows(page)
    check("Failed only: one row", len(r) == 1 and "HTTP 500" in r[0], r)
    page.locator("[data-testid=dlv-failed]").uncheck()
    page.locator("[data-testid=dlv-channel]").select_option("email")
    page.wait_for_function(f"() => !{J}.dlv.loading", timeout=20000)
    r = rows(page)
    check("channel E-mail: one row", len(r) == 1 and "ops@example.org" in r[0], r)
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, "dlui-own.png"))
    page.keyboard.press("Escape")

    print("a job's Deliveries button")
    resp = page.context.request.post(f"{BASE}/api/jobs", data=JOB)
    check("setup: pat's job", resp.status == 200, resp.text()[:200])
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'jobs'; await d.fetchJobs(); "
                  "d.selectJob(d.jobs.find(j => j.id === 'pjob')); }")
    page.wait_for_selector("[data-testid=job-deliveries]:visible", timeout=20000)
    page.locator("[data-testid=job-deliveries]").click()
    page.wait_for_selector("[data-testid=deliveries-modal]:visible", timeout=10000)
    page.wait_for_function(f"() => !{J}.dlv.loading", timeout=20000)
    r = rows(page)
    title = page.locator("[data-testid=deliveries-modal] h3").inner_text()
    check("opens filtered to the job (2 rows), titled with it", len(r) == 2 and all("pjob" in x for x in r) and "Nightly load" in title, (r, title))
    page.locator("[data-testid=dlv-all-items]").click()
    page.wait_for_function(f"() => !{J}.dlv.loading", timeout=20000)
    check("Show all items: back to the job source's entries", len(rows(page)) == 2 and not page.locator("[data-testid=dlv-all-items]").is_visible())
    page.locator("[data-testid=dlv-source]").select_option("")
    page.wait_for_function(f"() => !{J}.dlv.loading", timeout=20000)
    check("All sources: all three of pat's", len(rows(page)) == 3, rows(page))
    page.keyboard.press("Escape")

    print("an admin and a plain user")
    sign_in(page, "admin", "adminpassword123")
    open_from_menu(page)
    r = rows(page)
    check("an admin sees all five, the portal's too, with the owner", len(r) == 5 and any("Supplier portal" in x and "failed: timed out" in x for x in r)
          and any("pat" in x for x in r), r)
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, "dlui-admin.png"))
    page.keyboard.press("Escape")
    sign_in(page, "una")
    open_from_menu(page)
    check("a plain user who owns nothing: No messages", not rows(page) and page.locator("[data-testid=dlv-empty]").is_visible())
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
