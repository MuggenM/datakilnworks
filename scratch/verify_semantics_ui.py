#!/usr/bin/env python3
"""Business definitions in the studio (Playwright, /usr/bin/python3): the Descriptions tab of a table, the Ask Data Knowledge dialog
(examples with Test, terms, joins) and "Save as example" on an answer; hostile text stays text; a plain user sees no edit tools.
Starts its own throwaway studio `smui` on 8146 (locally with DOCKER_NETWORK=datakilnworks_default) with Delta tables
warehouse.dbo.orders and warehouse.dbo.customers and user alice (role user, password userpass1234); GIT_UI_URL=<url> uses a studio
prepared that way by hand instead.
    python scratch/verify_semantics_ui.py"""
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
write_deltalake("/workspace/warehouse/dbo/orders", pa.table({"order_id": [1, 2], "customer_id": [10, 11], "amount_eur": [9.5, 3.0]}))
write_deltalake("/workspace/warehouse/dbo/customers", pa.table({"id": [10, 11], "name": ["A", "B"]}))
"""
BASE, STUDIO = _ui_studio.self_started("smui", 8146, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""), flush=True)
    if not c: FAIL.append(n)

HOSTILE = '<img src=x onerror="window.__xss=1"> Orders & "quotes"'
with sync_playwright() as p:
    b = p.chromium.launch()
    def session(u, pw):
        c = b.new_context(viewport={"width": 1500, "height": 1100}); assert c.request.post(f"{BASE}/api/auth/login", data={"username": u, "password": pw}).ok; return c
    actx, alice = session("admin", "adminpassword123"), session("alice", "userpass1234")

    def open_page(ctx):
        page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
        page.goto(BASE, wait_until="networkidle"); time.sleep(1)
        return page, errs

    def open_descriptions(page):
        page.evaluate("""async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.fetchCatalogs?.();
            await d.selectTable('dbo', 'orders', 'warehouse'); }""")
        page.locator("[data-testid=tab-descriptions]:visible").click()
        page.locator("[data-testid=descriptions-panel]:visible").wait_for(timeout=10000)
        page.wait_for_function("() => Alpine.$data(document.body).semDesc.data !== null", timeout=10000)

    print("admin describes a table")
    page, errs = open_page(actx)
    open_descriptions(page)
    page.locator("[data-testid=desc-table]").fill(HOSTILE)
    page.locator("[data-testid=desc-table-synonyms]").fill("sales, bookings")
    page.locator("[data-testid=desc-col-amount_eur]").fill("Order value in euro")
    page.locator("[data-testid=desc-save]").click()
    page.locator("[data-testid=desc-saved]:visible").wait_for(timeout=10000)
    got = actx.request.get(f"{BASE}/api/semantics/tables/warehouse/dbo/orders").json()
    check("the description is stored", got.get("description") == HOSTILE and got.get("synonyms") == ["sales", "bookings"], got)
    check("...with the column", any(c["name"] == "amount_eur" and c["description"] == "Order value in euro" for c in got.get("columns", [])), got)
    page.reload(wait_until="networkidle"); time.sleep(1)
    open_descriptions(page)
    check("it is shown again after a reload", page.locator("[data-testid=desc-table]").input_value() == HOSTILE)

    print("the Knowledge dialog")
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'genie'; }")
    time.sleep(0.5)
    page.locator("[data-testid=knowledge-open]:visible").click()
    dlg = page.locator("[data-testid=knowledge-dialog]:visible"); dlg.wait_for(timeout=8000)
    dlg.locator("[data-testid=knowledge-add]").click()
    dlg.locator("[data-testid=kf-question]").fill("total revenue per customer")
    dlg.locator("[data-testid=kf-sql]").fill("SELECT c.name, SUM(o.amount_eur) AS revenue FROM warehouse.dbo.orders o JOIN warehouse.dbo.customers c "
                                            "ON o.customer_id = c.id GROUP BY 1")
    dlg.locator("[data-testid=kf-test]").click()
    dlg.locator("[data-testid=kf-test-result]:visible").wait_for(timeout=20000)
    check("Test runs the example", "It runs: 2" in dlg.locator("[data-testid=kf-test-result]").inner_text())
    dlg.locator("[data-testid=kf-save]").click()
    page.wait_for_function("() => (Alpine.$data(document.body).semKnow.data?.examples || []).length === 1", timeout=10000)
    check("the example is listed", dlg.locator("[data-testid=knowledge-entry]").count() == 1)
    dlg.locator("[data-testid=knowledge-add]").click()
    dlg.locator("[data-testid=kf-question]").fill("bad")
    dlg.locator("[data-testid=kf-sql]").fill("SELECT * FROM dbo.orders")
    dlg.locator("[data-testid=kf-save]").click()
    dlg.locator("[data-testid=knowledge-error]:visible").wait_for(timeout=8000)
    check("a two-part table name is refused with the reason", "catalog.schema.table" in dlg.locator("[data-testid=knowledge-error]").inner_text())
    dlg.locator("button:has-text('Cancel')").click()

    dlg.locator("[data-testid=knowledge-tab-terms]").click()
    dlg.locator("[data-testid=knowledge-add]").click()
    dlg.locator("[data-testid=kf-name]").fill(HOSTILE)
    dlg.locator("[data-testid=kf-definition]").fill("a big order")
    dlg.locator("[data-testid=kf-condition]").fill("amount_eur > 5")
    dlg.locator("[data-testid=kf-tables]").fill("warehouse.dbo.orders")
    dlg.locator("[data-testid=kf-save]").click()
    page.wait_for_function("() => (Alpine.$data(document.body).semKnow.data?.terms || []).length === 1", timeout=10000)
    check("the term is listed as text", HOSTILE in dlg.locator("[data-testid=knowledge-entry]").first.inner_text())

    dlg.locator("[data-testid=knowledge-tab-joins]").click()
    dlg.locator("[data-testid=knowledge-add]").click()
    dlg.locator("[data-testid=kf-left-table]").fill("warehouse.dbo.orders")
    dlg.locator("[data-testid=kf-left-column]").fill("customer_id")
    dlg.locator("[data-testid=kf-right-table]").fill("warehouse.dbo.customers")
    dlg.locator("[data-testid=kf-right-column]").fill("id")
    dlg.locator("[data-testid=kf-save]").click()
    page.wait_for_function("() => (Alpine.$data(document.body).semKnow.data?.joins || []).length === 1", timeout=10000)
    check("the join is listed", "warehouse.dbo.orders.customer_id = warehouse.dbo.customers.id" in dlg.locator("[data-testid=knowledge-entry]").first.inner_text())
    page.keyboard.press("Escape"); time.sleep(0.5)

    print("Save as example on an answer")
    page.evaluate("""() => { const d = Alpine.$data(document.body);
        d.currentGenieChat = { id: 'x', title: 't', messages: [
          { id: 'm1', role: 'user', content: 'how many orders are there' },
          { id: 'm2', role: 'assistant', content: 'one count', explanation: 'one count', sql: 'SELECT COUNT(*) FROM warehouse.dbo.orders',
            query_result: { success: true, columns: [{ name: 'n', type: 'BIGINT' }], rows: [{ n: 2 }], duration_ms: 3, error: null } } ] }; }""")
    page.locator("[data-testid=save-as-example]:visible").first.click()
    dlg.wait_for(timeout=8000)
    page.wait_for_function("() => Alpine.$data(document.body).semKnow.formOpen", timeout=8000)
    check("the form has the question and its SQL", dlg.locator("[data-testid=kf-question]").input_value() == "how many orders are there"
          and dlg.locator("[data-testid=kf-sql]").input_value() == "SELECT COUNT(*) FROM warehouse.dbo.orders")
    page.keyboard.press("Escape")
    check("no injected script ran", page.evaluate("() => window.__xss") is None)
    check("no image was injected anywhere", page.locator("img[src=x]").count() == 0)
    check("no page errors for admin", not errs, errs)

    print("a plain user")
    page, errs = open_page(alice)
    open_descriptions(page)
    check("she reads the description as text", page.locator("[data-testid=desc-table-text]").inner_text() == HOSTILE)
    check("...without edit tools", page.locator("[data-testid=desc-save]:visible").count() == 0 and page.locator("[data-testid=desc-table]:visible").count() == 0)
    page.evaluate("() => { Alpine.$data(document.body).currentView = 'genie'; }"); time.sleep(0.5)
    page.locator("[data-testid=knowledge-open]:visible").click()
    dlg = page.locator("[data-testid=knowledge-dialog]:visible"); dlg.wait_for(timeout=8000)
    page.wait_for_function("() => Alpine.$data(document.body).semKnow.data !== null", timeout=8000)
    check("she sees the example", dlg.locator("[data-testid=knowledge-entry]").count() == 1)
    check("...with no add, edit or delete buttons", dlg.locator("[data-testid=knowledge-add]:visible").count() == 0 and
          dlg.locator("[data-testid=knowledge-edit]:visible").count() == 0 and dlg.locator("[data-testid=knowledge-delete]:visible").count() == 0)
    check("...and no Save as example", page.locator("[data-testid=save-as-example]:visible").count() == 0)
    check("no injected script ran for her", page.evaluate("() => window.__xss") is None and page.locator("img[src=x]").count() == 0)
    check("no page errors for her", not errs, errs)
    b.close()

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
if FAIL and STUDIO:
    print(STUDIO.logs()[-3000:])
sys.exit(1 if FAIL else 0)
