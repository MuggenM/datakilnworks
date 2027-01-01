#!/usr/bin/env python3
"""Scheduled reports with chart images in the page (Playwright, /usr/bin/python3): the export dialog offers "Charts in the mail" (saved
as png) with a note on what is drawn, a run with a failing widget shows "1 of 2 widgets could not run: <title>" in the schedules list,
and the mail's link /?dashboard=<id> opens that dashboard after sign-in; zero page errors. Starts its own throwaway studio `rptui` on 8165
(locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_report_charts_ui.py"""
import os, sys, time
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
from web import dashboards
dashboards.save_dashboards_store([{"id": "dash_rc", "name": "Weekly sales", "widgets": [
    {"id": "w1", "type": "bar", "title": "By region", "query": "SELECT * FROM (VALUES ('north', 120), ('south', 80)) t(region, amount)"},
    {"id": "w2", "type": "line", "title": "Broken widget", "query": "SELECT x FROM no_such_table_xyz"}]}])
"""
BASE, STUDIO = _ui_studio.self_started("rptui", 8165, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"


def sign_in(page, path="/"):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"})
    _ui_slow.open_studio(page, BASE + path)
    page.evaluate(f"{J}.showSettingsModal = false")
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 1500, "height": 1000})
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    page.on("dialog", lambda d: d.accept())

    print("the mail's link opens the dashboard")
    sign_in(page, "/?dashboard=dash_rc")
    page.wait_for_function(f"() => {J}.currentView === 'dashboards' && {J}.currentDashboard?.id === 'dash_rc'", timeout=30000)
    check("/?dashboard=dash_rc opens that dashboard", page.evaluate(f"{J}.currentDashboard?.name") == "Weekly sales")
    check("...and the parameter is taken out of the address bar", "dashboard=" not in page.url, page.url)

    print("the export dialog")
    page.evaluate(f"() => {{ {J}.showScheduledExportsModal = true; {J}.fetchScheduledExports(); }}")
    page.evaluate(f"{J}.openCreateScheduleModal()")
    sel = page.locator("[data-testid=sched-format]")
    sel.wait_for(state="visible", timeout=10000)
    check("the format offers 'Charts in the mail'", "Charts in the mail" in sel.inner_text(), sel.inner_text())
    sel.select_option("png")
    page.wait_for_selector("[data-testid=sched-png-note]:visible", timeout=5000)
    check("...with a note on what is drawn", page.locator("[data-testid=sched-png-note]").is_visible()
          and "not shown" in page.locator("[data-testid=sched-png-note]").inner_text())
    page.evaluate(f"{J}.newSchedule.name = 'Weekly charts'")
    page.evaluate(f"async () => {{ await {J}.submitCreateSchedule(); }}")
    page.wait_for_function(f"() => {J}.scheduledExports.some(s => s.name === 'Weekly charts')", timeout=15000)
    sch = page.evaluate(f"{J}.scheduledExports.find(s => s.name === 'Weekly charts')")
    check("saved with format png", sch.get("format") == "png", sch)
    r = page.context.request.post(f"{BASE}/api/schedules", data={"dashboard_id": "dash_rc", "name": "bad", "frequency": "daily", "format": "gif"})
    check("an unknown format is refused (400)", r.status == 400, (r.status, r.text()[:200]))

    print("a run with a failing widget")
    r = page.context.request.post(f"{BASE}/api/schedules/{sch['id']}/trigger")
    check("Run now starts", r.ok, r.text()[:200])
    deadline = time.time() + 60
    while time.time() < deadline:
        page.evaluate(f"async () => {{ await {J}.fetchScheduledExports(); }}")
        s = page.evaluate(f"{J}.scheduledExports.find(s => s.name === 'Weekly charts')")
        if s.get("last_run_status"):
            break
        time.sleep(1)
    check("the run is partial", s.get("last_run_status") == "partial", {k: v for k, v in s.items() if k.startswith("last_")})
    line = page.locator("[data-testid=sched-status]").first.inner_text()
    check("the list says '1 of 2 widgets could not run: Broken widget'", "1 of 2 widgets could not run" in line and "Broken widget" in line, line)
    check("no page errors", not errs, errs[:3])
    b.close()

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
