#!/usr/bin/env python3
"""Time travel from a table's History tab (Playwright, /usr/bin/python3): "Query" on an old version opens the SQL editor with
`catalog.schema.table VERSION AS OF n` (no file path), and running it shows that version's rows, for admin and a plain user.
Starts its own throwaway studio `ttui` on 8147 (locally with DOCKER_NETWORK=datakilnworks_default) with warehouse.dbo.orders
in two versions (2 rows, then 3) and user alice (role user, password userpass1234); GIT_UI_URL=<url> uses a studio prepared that
way by hand instead.
    python scratch/verify_time_travel_ui.py"""
import os, sys, time
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps on a CI runner)
SETUP = """
import pyarrow as pa
from deltalake import write_deltalake
from web import auth
auth.create_user("alice", "userpass1234", "Alice", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
write_deltalake("/workspace/warehouse/dbo/orders", pa.table({"id": [1, 2]}))
write_deltalake("/workspace/warehouse/dbo/orders", pa.table({"id": [3]}), mode="append")
"""
BASE, STUDIO = _ui_studio.self_started("ttui", 8147, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""), flush=True)
    if not c: FAIL.append(n)

with sync_playwright() as p:
    b = p.chromium.launch()
    for user, pw in (("admin", "adminpassword123"), ("alice", "userpass1234")):
        print(user)
        ctx = b.new_context(viewport={"width": 1500, "height": 1100})
        assert ctx.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": pw}).ok
        page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_function(f"() => window.Alpine && Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=20000)
        time.sleep(1)
        page.evaluate("""async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.fetchCatalogs?.();
            await d.selectTable('dbo', 'orders', 'warehouse'); d.activeCatalogTab = 'history'; }""")
        page.wait_for_function("() => (Alpine.$data(document.body).selectedTable?.history || []).length >= 2", timeout=15000)
        btn = page.locator("[data-testid=history-query-version]:visible")
        btn.last.click()                                                     # the oldest version is listed last
        page.wait_for_function("() => Alpine.$data(document.body).currentView === 'sql'", timeout=8000)
        time.sleep(1.5)
        text = page.evaluate("() => window._monacoEditor ? window._monacoEditor.getValue() : Alpine.$data(document.body).sqlQuery")
        check("the editor reads the table by name at version 0", "warehouse.dbo.orders VERSION AS OF 0" in text, text)
        check("...without a file path", "delta_scan" not in text and "/workspace" not in text, text)
        page.evaluate("() => Alpine.$data(document.body).runQuery()")
        page.wait_for_function("() => { const r = Alpine.$data(document.body).queryResult; return r && (r.success === false || (r.rows || []).length > 0); }",
                               timeout=30000)
        res = page.evaluate("() => { const r = Alpine.$data(document.body).queryResult; return {ok: r.success, n: (r.rows || []).length, err: r.error}; }")
        check("running it shows version 0 (two rows)", res.get("ok") and res.get("n") == 2, res)
        check("no page errors", not errs, errs)
        ctx.close()
    b.close()

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
if FAIL and STUDIO:
    print(STUDIO.logs()[-3000:])
sys.exit(1 if FAIL else 0)
