#!/usr/bin/env python3
"""The user dropdown of the grant forms (Playwright, /usr/bin/python3): the catalog access dialog and a table's Access tab list the
accounts while you type (arrow keys + Enter or a click), the grant is made for the picked account, and a typo is refused with a
message instead of being stored. Starts its own throwaway studio `gpui` on 8148 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_grant_user_picker_ui.py"""
import os, sys, time
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps on a CI runner)
SETUP = """
from web import auth
for u, n in (("handtest1", "Hand Tester"), ("handtest2", "Second Tester"), ("bob", "Bob")):
    auth.create_user(u, "userpass1234", n, role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
api("POST", "/api/catalogs", {"name": "Lake", "id": "lake"})
"""
BASE, STUDIO = _ui_studio.self_started("gpui", 8148, SETUP)
FAIL = []
DIALOGS = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)
with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1400, "height": 1000})
    assert ctx.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"}).ok
    page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    page.goto(BASE, wait_until="networkidle")
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=20000)
    page.evaluate("() => Alpine.$data(document.body).openCatalogPermissionsModal('lake')")
    box = page.locator("[data-testid=cat-grant-user]:visible"); box.wait_for(timeout=10000)
    options = page.locator("[data-testid=cat-grant-user-option]:visible")

    print("the dropdown")
    STATE = "() => JSON.stringify({ ...Alpine.raw(Alpine.$data(document.body).grantPick), field: Alpine.$data(document.body).newGrantUser })"
    box.click()
    try:
        options.first.wait_for(timeout=30000)
    except Exception:
        print("  [FAIL] | the list did not open; picker state: " + page.evaluate(STATE))
        raise
    names = [t.split()[0] for t in options.all_inner_texts()]
    check("focusing the field lists the accounts", {"admin", "handtest1", "handtest2", "bob"} <= set(names), names)
    check("...with their full names", "Hand Tester" in page.locator("[data-testid=cat-grant-user-list]:visible").inner_text())
    box.fill("hand")
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=cat-grant-user-option]')].filter(e => e.offsetParent).length === 2", timeout=10000)
    check("typing narrows the list", sorted(t.split()[0] for t in options.all_inner_texts()) == ["handtest1", "handtest2"], options.all_inner_texts())
    box.press("ArrowDown"); box.press("Enter")
    check("arrow keys + Enter pick an account", box.input_value() == "handtest2", box.input_value())
    try:
        page.wait_for_function("() => ![...document.querySelectorAll('[data-testid=cat-grant-user-list]')].some(e => e.offsetParent)", timeout=5000)
    except Exception:
        pass
    check("...and the list closes", page.locator("[data-testid=cat-grant-user-list]:visible").count() == 0, page.evaluate(STATE))
    box.fill("bo")
    page.locator("[data-testid=cat-grant-user-option]:visible:has-text('bob')").click()
    check("a click picks one too", box.input_value() == "bob", box.input_value())
    box.fill("nobody-here")
    page.wait_for_function("() => document.querySelector('[data-testid=cat-grant-user-list]')?.innerText.includes('No matching account')", timeout=10000)
    check("no match says so", True)
    box.press("Escape")
    try:
        page.locator("[data-testid=cat-grant-user-list]").wait_for(state="hidden", timeout=5000)
    except Exception:
        pass
    state = page.evaluate("() => ({open: Alpine.$data(document.body).grantPick.open, dialog: Alpine.$data(document.body).showCatalogPermissionsModal})")
    check("Escape closes the list, not the dialog", page.locator("[data-testid=cat-grant-user-list]:visible").count() == 0 and box.is_visible(), state)

    print("when the account list cannot be loaded")
    VISIBLE_LIST = "() => [...document.querySelectorAll('[data-testid=cat-grant-user-list]')].find(e => e.offsetParent)?.innerText || ''"
    page.route("**/api/principals*", lambda route: route.abort())
    box.fill("hand")
    try:
        page.wait_for_function(f"() => ({VISIBLE_LIST})().includes('Could not load the accounts')", timeout=10000)
        said = True
    except Exception:
        said = False
    check("a failed request says so instead of an empty list", said, page.evaluate(VISIBLE_LIST) + " | " + page.evaluate(STATE))
    page.unroute("**/api/principals*")
    box.fill("handt")
    try:
        page.wait_for_function("() => [...document.querySelectorAll('[data-testid=cat-grant-user-option]')].filter(e => e.offsetParent).length === 2", timeout=10000)
        again = True
    except Exception:
        again = False
    check("...and the next keystroke tries again", again, page.evaluate(VISIBLE_LIST))
    box.press("Escape")

    print("granting")
    box.fill("handtest1"); box.press("Escape")
    page.locator("[data-testid=cat-grant-submit]:visible").click()
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=cat-perm-name]')].some(e => e.innerText.includes('handtest1'))", timeout=10000)
    check("the picked account is granted", True)
    print("an until date")
    import datetime
    day = (datetime.date.today() + datetime.timedelta(days=20)).isoformat()
    ends = (datetime.date.today() + datetime.timedelta(days=21)).isoformat() + " 00:00"
    box.fill("handtest2"); box.press("Escape")
    page.locator("[data-testid=cat-grant-until]:visible").fill(day)
    page.locator("[data-testid=cat-grant-submit]:visible").click()
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=cat-perm-name]')].some(e => e.innerText.includes('handtest2'))", timeout=10000)
    shown = page.locator("tr:has([data-testid=cat-perm-name]:has-text('handtest2')) [data-testid=cat-perm-until]:visible").all_inner_texts()
    check("a dated grant shows when access ends (the next local midnight)", shown == [f"ends {ends}"], shown)
    check("an undated grant shows no end", page.locator("tr:has([data-testid=cat-perm-name]:has-text('handtest1')) [data-testid=cat-perm-until]:visible").count() == 0)
    check("the date field is cleared after granting", page.locator("[data-testid=cat-grant-until]:visible").input_value() == "")
    page.evaluate("() => { const d = Alpine.$data(document.body); d.showCatalogPermissionsModal = false; d.openShare('schema', 'lake.dbo', 'dbo'); }")
    page.locator("[data-testid=share-dialog]").wait_for(state="visible", timeout=10000)
    page.locator("[data-testid=share-until]").fill(f"{day[8:10]}/{day[5:7]}/{day[:4]}")      # day/month/year, as typed in Europe
    page.locator("[data-testid=share-search]").fill("handtest1")
    page.locator("[data-testid=share-result]:has-text('handtest1')").click()
    page.locator("[data-testid=share-grant-until]").wait_for(state="visible", timeout=10000)
    check("the Share dialog grants with an end date", page.locator("[data-testid=share-grant-until]").inner_text() == f"ends {ends}",
          page.locator("[data-testid=share-grant-until]").inner_text())
    check("the date fields are text, not the browser's own date control (it shows the browser's language format)",
          page.locator("[data-testid=share-until]").get_attribute("type") == "text"
          and page.locator("[data-testid=cat-grant-until]").first.get_attribute("type") == "text")
    page.locator("[data-testid=share-until]").fill("31.31.2026")
    page.locator("[data-testid=share-search]").fill("handtest2")
    page.locator("[data-testid=share-result]:has-text('handtest2')").click()
    page.wait_for_function("() => Alpine.$data(document.body).shareDlg.error", timeout=10000)
    check("a date that is no date is refused with a message, nothing shared",
          "date" in page.locator("[data-testid=share-error]").inner_text().lower() and page.locator("[data-testid=share-grant]").count() == 1,
          page.locator("[data-testid=share-error]").inner_text())
    page.locator("[data-testid=share-grant] select").select_option("MODIFY")
    page.wait_for_function("() => Alpine.$data(document.body).shareDlg.grants[0]?.permission === 'MODIFY'", timeout=10000)
    check("changing the permission keeps the end date", page.locator("[data-testid=share-grant-until]").inner_text() == f"ends {ends}")
    page.evaluate("() => { Alpine.$data(document.body).shareDlg.open = false; Alpine.$data(document.body).openCatalogPermissionsModal('lake'); }")
    box.wait_for(timeout=10000)
    box.fill("handtes1"); box.press("Escape")
    page.locator("[data-testid=cat-grant-submit]:visible").click(); time.sleep(1.5)
    names = page.locator("[data-testid=cat-perm-name]:visible").all_inner_texts()
    check("a typo is refused, nothing is stored", not any(n.strip().startswith("handtes1") and "handtest1" not in n for n in names), names)
    check("...with a message naming it", "No account named 'handtes1'" in page.content())
    print("the dashboard permissions dialog")
    page.evaluate("() => { const d = Alpine.$data(document.body); d.showCatalogPermissionsModal = false; }")
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'dashboards'; "
                  "const r = await (await fetch('/api/dashboards', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: 'Picker board', description: ''})})).json(); "
                  "await d.fetchDashboard((r.dashboard || r).id); await d.openPermissionsModal(); d.showGrantPermissionForm = true; }")
    dbox = page.locator("[data-testid=dash-grant-user]:visible"); dbox.wait_for(timeout=10000)
    dbox.fill("hand")
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=dash-grant-user-option]')].filter(e => e.offsetParent).length === 2", timeout=10000)
    dopts = page.locator("[data-testid=dash-grant-user-option]:visible")
    check("typing in the dashboard dialog lists the matching accounts", sorted(t.split()[0] for t in dopts.all_inner_texts()) == ["handtest1", "handtest2"],
          dopts.all_inner_texts())
    dbox.press("Enter")
    check("...Enter picks the first", dbox.input_value() == "handtest1", dbox.input_value())
    page.locator("[data-testid=dash-grant-submit]:visible").click()
    page.wait_for_function("() => (Alpine.$data(document.body).dashboardPermissions?.permissions || []).some(p => p.user === 'handtest1')", timeout=10000)
    check("...and the grant is made for that account", True)
    page.evaluate("() => { Alpine.$data(document.body).showGrantPermissionForm = true; }")
    dbox.fill("handtes1"); dbox.press("Escape")
    page.on("dialog", lambda d: (DIALOGS.append(d.message), d.dismiss()))
    page.locator("[data-testid=dash-grant-submit]:visible").click()
    try:          # page.wait_for_function lets Playwright deliver the alert; a plain time.sleep does not
        page.wait_for_function("() => true", timeout=1000)
        for _ in range(20):
            if DIALOGS:
                break
            page.wait_for_timeout(250)
    except Exception:
        pass
    check("a typo in the dashboard dialog is refused with a message", any("No account named 'handtes1'" in m for m in DIALOGS), DIALOGS)
    check("no JS errors", not errs, errs)
    b.close()
print("ALL PASSED" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}")
if FAIL and STUDIO:
    print(STUDIO.logs()[-3000:])
sys.exit(1 if FAIL else 0)
