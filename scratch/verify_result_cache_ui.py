#!/usr/bin/env python3
"""Result cache in the SQL editor (Playwright, /usr/bin/python3): the second run of a query says "From cache" with its age, Run again
runs it and stores the new answer, a write makes the next run real again, the warehouse dialog's switch turns it off and on, the admin's
Result cache button shows the size and Clear empties it (asking first), a plain user sees no such button; zero page errors.
Starts its own throwaway studio `rcui` on 8160 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_result_cache_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.dbo.cities AS SELECT * FROM (VALUES (1, 'Oslo'), (2, 'Lima')) v(id, name)"})
from web import auth
auth.create_user("plain", "plainpass1234", "Plain", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
"""
BASE, STUDIO = _ui_studio.self_started("rcui", 8160, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)

Q = "SELECT id, name FROM warehouse.dbo.cities ORDER BY id"
J = "Alpine.$data(document.body)"


def sign_in(page, user, password):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.evaluate(f"{J}.showSettingsModal = false")
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)


def run(page, sql, button=None):
    """Runs `sql` in the editor (or clicks `button`) and returns the answer the page shows."""
    page.evaluate("() => { Alpine.$data(document.body).currentView = 'sql'; }")
    prev = page.evaluate(f"() => ({J}.queryResult || {{}}).query_id || ''")
    if button:
        page.locator(f"[data-testid={button}]").first.click()
    else:
        page.evaluate("(q) => { const d = Alpine.$data(document.body); d.queryResult = null; d.setEditorValue(q); d.sqlQuery = q; d.runQuery(); }", sql)
    page.wait_for_function("(prev) => { const d = Alpine.$data(document.body); return !d.isExecuting && d.queryResult && d.queryResult.query_id !== prev; }",
                           arg=prev, timeout=60000)
    page.wait_for_timeout(300)
    return page.evaluate(f"() => JSON.parse(JSON.stringify({J}.queryResult))")


def note(page):
    loc = page.locator("[data-testid=result-cache-note]")
    return loc.inner_text().strip() if loc.count() and loc.first.is_visible() else ""


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_context(viewport={"width": 1500, "height": 1000}).new_page()
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    sign_in(page, "admin", "adminpassword123")

    print("a repeated query")
    a = run(page, Q)
    check("the first run is computed, with no cache note", a.get("success") and not a.get("from_cache") and note(page) == "", (a.get("from_cache"), note(page)))
    r2 = run(page, Q)
    n = note(page)
    check("the second run says 'From cache · N s old'", r2.get("from_cache") is True and n.startswith("From cache · ") and n.endswith("s old"), n)
    check("...shows the same rows", r2.get("rows") == a.get("rows"), r2.get("rows"))
    check("...and no compute node badge", page.locator("text=Node: Result cache").count() == 0 or not page.locator("text=Node: Result cache").first.is_visible())
    check("Run again is offered", page.locator("[data-testid=result-cache-rerun]").first.is_visible())
    page.screenshot(path=os.path.join(os.environ.get("ARTIFACT_DIR", "."), "result_cache_note.png"))
    r3 = run(page, Q, button="result-cache-rerun")
    check("Run again computes it (no note)", r3.get("success") and not r3.get("from_cache") and note(page) == "", (r3.get("from_cache"), note(page)))
    check("...and the next run is from the cache again", run(page, Q).get("from_cache") is True)

    print("a write")
    w = run(page, "INSERT INTO warehouse.dbo.cities VALUES (3, 'Kyiv')")
    check("insert a row", w.get("success"), w.get("error"))
    r4 = run(page, Q)
    check("the next run is computed and has the new row", not r4.get("from_cache") and len(r4.get("rows") or []) == 3, (r4.get("from_cache"), r4.get("rows")))

    print("the warehouse switch")
    page.evaluate(f"async () => {{ const d = Alpine.$data(document.body); d.currentView = 'sql_warehouses'; await d.fetchSqlWarehouses(); }}")
    page.wait_for_function(f"() => ({J}.sqlWarehouses || []).some(w => w.id === 'wh_starter')", timeout=30000)
    page.evaluate(f"() => {{ const d = Alpine.$data(document.body); d.editWarehouse(d.sqlWarehouses.find(w => w.id === 'wh_starter')); }}")
    box = page.locator("[data-testid=wh-result-cache]")
    box.wait_for(state="visible", timeout=20000)
    check("the dialog shows the switch, on", box.is_checked())
    box.uncheck()
    page.evaluate(f"async () => {{ await {J}.saveWarehouse(); }}")
    page.wait_for_timeout(1000)
    st = page.evaluate("async () => (await (await fetch('/api/sql-warehouses/wh_starter')).json()).result_cache")
    check("saving stores it off", st is False, st)
    run(page, Q)
    check("...then a repeat is computed", run(page, Q).get("from_cache") is not True)
    page.evaluate(f"() => {{ const d = Alpine.$data(document.body); d.editWarehouse(d.sqlWarehouses.find(w => w.id === 'wh_starter')); }}")
    page.wait_for_timeout(500)
    page.evaluate(f"async () => {{ await {J}.fetchSqlWarehouses(); const d = Alpine.$data(document.body); d.editWarehouse(d.sqlWarehouses.find(w => w.id === 'wh_starter')); }}")
    box.wait_for(state="visible", timeout=20000)
    check("the dialog reopens with the switch off", not box.is_checked())
    box.check()
    page.evaluate(f"async () => {{ await {J}.saveWarehouse(); }}")
    page.wait_for_timeout(1000)
    run(page, Q)
    check("switched on again: a repeat is from the cache", run(page, Q).get("from_cache") is True)

    print("the admin's cache button")
    page.evaluate(f"async () => {{ const d = Alpine.$data(document.body); d.currentView = 'sql_warehouses'; }}")
    page.wait_for_timeout(500)
    page.locator("[data-testid=result-cache-status]").click()
    size = page.locator("[data-testid=result-cache-size]")
    size.wait_for(state="visible", timeout=20000)
    check("Result cache shows the answers and the size", " answer" in size.inner_text() and "MB of" in size.inner_text(), size.inner_text())
    page.once("dialog", lambda d: d.dismiss())
    page.locator("[data-testid=result-cache-clear]").click()
    page.wait_for_timeout(800)
    check("Clear asks first; Cancel keeps the answers", page.evaluate("async () => (await (await fetch('/api/sql/result-cache')).json()).entries") > 0)
    page.once("dialog", lambda d: d.accept())
    page.locator("[data-testid=result-cache-clear]").click()
    page.wait_for_selector("[data-testid=result-cache-msg]:visible", timeout=20000)
    check("OK clears it", page.evaluate("async () => (await (await fetch('/api/sql/result-cache')).json()).entries") == 0,
          page.locator("[data-testid=result-cache-msg]").inner_text())
    check("...and the next run is computed", run(page, Q).get("from_cache") is not True)

    print("a plain user")
    sign_in(page, "plain", "plainpass1234")
    page.evaluate(f"() => {{ {J}.currentView = 'sql_warehouses'; }}")
    page.wait_for_timeout(800)
    check("sees no Result cache button", not page.locator("[data-testid=result-cache-status]").is_visible())
    run(page, Q)
    check("...but gets cached answers in the editor", run(page, Q).get("from_cache") is True)
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
