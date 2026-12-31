#!/usr/bin/env python3
"""Metric views in the page (Playwright, /usr/bin/python3): an admin makes one in Ask Data > Knowledge > Metric views (source, a join
from the Joins tab, a filter, a formula and a ratio measure, a dimension with a month grain), it shows in the catalog tree with its own
icon, a click opens its entry, Open in SQL editor puts a MEASURE() query there and that query answers the right numbers, a bad
definition shows the server's reason, a plain user sees it without Edit / Delete and no Add button, Delete asks first; zero page errors.
Starts its own throwaway studio `mxui` on 8161 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_metric_views_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.sales.customers AS SELECT * FROM (VALUES (1, 'EU'), (2, 'US')) v(id, region)"})
api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.sales.orders AS SELECT * FROM (VALUES (1, 1, 10.0, 'paid', DATE '2026-01-05'), "
    "(2, 1, 20.0, 'paid', DATE '2026-02-07'), (3, 2, 5.0, 'paid', DATE '2026-02-09'), (4, 2, 900.0, 'test', DATE '2026-02-10')) v(id, customer_id, amount, status, order_date)"})
api("POST", "/api/semantics/joins", {"left_table": "warehouse.sales.orders", "left_column": "customer_id", "right_table": "warehouse.sales.customers",
    "right_column": "id", "kind": "many_to_one"})
from web import auth
auth.create_user("plain", "plainpass1234", "Plain", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
"""
BASE, STUDIO = _ui_studio.self_started("mxui", 8161, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"
SHOTS = os.environ.get("ARTIFACT_DIR", "")


def sign_in(page, user, password):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.evaluate(f"{J}.showSettingsModal = false")
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)


def open_tab(page):
    page.evaluate(f"() => {{ {J}.currentView = 'genie'; }}")
    page.locator("[data-testid=knowledge-open]").first.click()
    page.locator("[data-testid=knowledge-tab-metric_views]").click()
    page.wait_for_selector("[data-testid=metric-views-panel]", timeout=20000)


def fill(page, testid, value, nth=0):
    page.locator(f"[data-testid={testid}]").nth(nth).fill(value)


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_context(viewport={"width": 1500, "height": 1000}).new_page()
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    sign_in(page, "admin", "adminpassword123")

    print("making one")
    open_tab(page)
    check("the tab says there are none yet", page.locator("text=No metric views yet.").is_visible())
    page.locator("[data-testid=mv-add]").click()
    fill(page, "mv-name", "warehouse.sales.revenue")
    fill(page, "mv-source", "warehouse.sales.orders")
    fill(page, "mv-description", "Revenue of real orders")
    fill(page, "mv-filter", "status <> 'test'")
    page.wait_for_selector("[data-testid=mv-join]", timeout=10000)
    check("the saved many-to-one join is offered", page.locator("[data-testid=mv-join]").count() == 1)
    page.locator("[data-testid=mv-join]").first.check()
    fill(page, "mv-measure-name", "revenue"); fill(page, "mv-measure-expr", "sum(amount)")
    page.locator("[data-testid=mv-add-measure]").click()
    fill(page, "mv-measure-name", "orders", 1); fill(page, "mv-measure-expr", "count(*)", 1)
    page.locator("[data-testid=mv-add-measure]").click()
    fill(page, "mv-measure-name", "per_order", 2)
    page.locator("[data-testid=mv-measure-kind]").nth(2).select_option("ratio")
    fill(page, "mv-measure-num", "revenue"); fill(page, "mv-measure-den", "orders")
    page.locator("[data-testid=mv-add-dimension]").click()
    fill(page, "mv-dim-name", "region"); fill(page, "mv-dim-expr", "customers.region")
    page.locator("[data-testid=mv-add-dimension]").click()
    fill(page, "mv-dim-name", "order_date", 1)
    page.locator("[data-testid=mv-grain-month]").nth(1).check()

    print("a bad one first")
    fill(page, "mv-measure-expr", "amount")      # not an aggregate
    page.locator("[data-testid=mv-save]").click()
    page.wait_for_selector("[data-testid=mv-error]:visible", timeout=20000)
    check("a measure that does not aggregate: the server's reason is shown", "must aggregate" in page.locator("[data-testid=mv-error]").inner_text(),
          page.locator("[data-testid=mv-error]").inner_text())
    check("...and the form stays open", page.locator("[data-testid=mv-form]").is_visible())
    fill(page, "mv-measure-expr", "sum(amount)")
    page.locator("[data-testid=mv-save]").click()
    page.wait_for_selector("[data-testid=mv-entry]", timeout=20000)
    entry = page.locator("[data-testid=mv-entry]").first
    check("saved: the entry lists its measures and dimensions", all(t in entry.inner_text() for t in ("warehouse.sales.revenue", "per_order", "revenue / orders",
          "(by month)")), entry.inner_text())
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, "mxui-knowledge.png"))

    print("the catalog tree")
    page.locator("[data-testid=knowledge-dialog] .ph-x").first.click()
    page.evaluate(f"async () => {{ const d = {J}; d.currentView = 'catalog'; await d.fetchCatalogs(); }}")
    page.evaluate(f"() => {{ const d = {J}; if (!d.isCatalogExpanded('warehouse')) d.toggleCatalog('warehouse'); if (!d.isSchemaExpanded('warehouse', 'sales')) d.toggleSchema('warehouse', 'sales'); }}")
    row = page.locator("[data-testid=metric-view-row][data-name='warehouse.sales.revenue']")
    row.wait_for(state="visible", timeout=20000)
    check("it is in the tree under its schema, with its own icon", row.locator("[data-testid=metric-view-icon]").count() == 1 and "revenue" in row.inner_text())
    row.click()
    page.wait_for_selector("[data-testid=mv-entry][data-name='warehouse.sales.revenue']", timeout=20000)
    check("a click opens its entry, marked", "border-fuchsia-500" in (page.locator("[data-testid=mv-entry]").first.get_attribute("class") or ""))

    print("Open in SQL editor")
    page.locator("[data-testid=mv-open-sql]").first.click()
    page.wait_for_function(f"() => {J}.currentView === 'sql' && window._monacoEditor && window._monacoEditor.getValue().includes('MEASURE(')", timeout=30000)
    text = page.evaluate("() => window._monacoEditor.getValue()")
    check("the editor gets a MEASURE() query on the view", "FROM warehouse.sales.revenue" in text and "MEASURE(revenue)" in text, text)
    page.evaluate(f"() => {{ const d = {J}; d.queryResult = null; d.sqlQuery = window._monacoEditor.getValue(); d.runQuery(); }}")
    page.wait_for_function(f"() => !{J}.isExecuting && {J}.queryResult", timeout=60000)
    res = page.evaluate(f"() => JSON.parse(JSON.stringify({J}.queryResult))")
    got = [tuple(r.values()) for r in res.get("rows") or []]
    check("...and it answers revenue by region, the test order filtered out", got == [["EU", 30.0], ["US", 5.0]] or got == [("EU", 30.0), ("US", 5.0)],
          (res.get("error"), got))

    print("a plain user")
    sign_in(page, "plain", "plainpass1234")
    open_tab(page)
    page.wait_for_selector("[data-testid=mv-entry]", timeout=20000)
    check("sees the metric view (they may read its tables)", page.locator("[data-testid=mv-entry]").count() == 1)
    check("...without Edit, Delete or Add", not page.locator("[data-testid=mv-edit]").first.is_visible() and not page.locator("[data-testid=mv-delete]").first.is_visible()
          and not page.locator("[data-testid=mv-add]").is_visible())

    print("deleting")
    sign_in(page, "admin", "adminpassword123")
    open_tab(page)
    page.wait_for_selector("[data-testid=mv-entry]", timeout=20000)
    page.once("dialog", lambda d: d.dismiss())
    page.locator("[data-testid=mv-delete]").first.click()
    page.wait_for_timeout(800)
    check("Delete asks first; Cancel keeps it", page.locator("[data-testid=mv-entry]").count() == 1)
    page.once("dialog", lambda d: d.accept())
    page.locator("[data-testid=mv-delete]").first.click()
    page.wait_for_function("() => !document.querySelector('[data-testid=mv-entry]')", timeout=20000)
    check("OK deletes it", page.evaluate("async () => (await (await fetch('/api/metric-views')).json()).metric_views.length") == 0)
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
