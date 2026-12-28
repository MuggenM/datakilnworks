#!/usr/bin/env python3
"""Self-refreshing views in the catalog explorer (Playwright, /usr/bin/python3): a view made in the SQL editor is marked in the catalog
tree; its Refresh tab shows how it refreshes, its state, rows and time; Refresh now records a new refresh; Pause / Resume switch;
a plain reader sees the state but no query, no sources and no Refresh button; an ordinary table has no Refresh tab; light and dark
mode; no page errors. Starts its own throwaway studio `mvui` on 8157 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_mviews_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.shop.orders AS SELECT range AS id, range % 3 AS store FROM range(9)"})
r = api("POST", "/api/sql/execute", {"query": "CREATE MATERIALIZED VIEW warehouse.shop.by_store AS SELECT store, count(*) AS n FROM warehouse.shop.orders GROUP BY store"})
assert r.get("success"), r
from web import auth
auth.create_user("plain", "plainpass1234", "Plain", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
"""
BASE, STUDIO = _ui_studio.self_started("mvui", 8157, SETUP)
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


def sign_in(page, user, password):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_load_state("load")                 # the studio may still be navigating (its version check, the session watch)
    page.wait_for_function("() => window.Alpine && Alpine.$data(document.body)", timeout=30000)
    page.evaluate("() => Alpine.$data(document.body).showSettingsModal = false")
    for attempt in range(3):      # a rare reload right after sign-in destroys the context (as in verify_app_forms_ui.py)
        try:
            page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)
            page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.fetchCatalogs(); "
                          "if (!d.isCatalogExpanded('warehouse')) d.toggleCatalog('warehouse'); }")
            page.wait_for_function("() => (Alpine.$data(document.body).catalogs || []).some(c => c.id === 'warehouse')", timeout=30000)
            return
        except Exception as exc:
            if "context was destroyed" not in str(exc) or attempt == 2:
                raise
            print(f"  [nav] the page reloaded during sign-in as {user}; trying again")
            page.wait_for_load_state("load")
            page.wait_for_function("() => window.Alpine && Alpine.$data(document.body)", timeout=30000)


def open_table(page, name):
    page.evaluate(f"async () => {{ const d = Alpine.$data(document.body); d.activeCatalogTab = 'schema'; await d.selectTable('shop', '{name}', 'warehouse'); }}")
    try:
        page.wait_for_function(f"() => Alpine.$data(document.body).mv.ref === 'warehouse.shop.{name}'", timeout=20000)
    except Exception:
        print("  [FAIL] | state:", page.evaluate("() => { const d = Alpine.$data(document.body); return {ref: d.mv.ref, user: d.currentUser?.username, "
                                                 "view: d.currentView, sel: d.selectedTable && d.selectedTable.table_name}; }"))
        raise
    page.wait_for_timeout(500)


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_context(viewport={"width": 1500, "height": 1000}).new_page()
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.on("framenavigated", lambda f: f == page.main_frame and print(f"  [nav] {f.url}"))
    sign_in(page, "admin", "adminpassword123")
    print("the tree")
    page.evaluate("() => { const d = Alpine.$data(document.body); const k = 'warehouse.shop'; if (d.isSchemaExpanded && !d.isSchemaExpanded('warehouse', 'shop')) d.toggleSchema('warehouse', 'shop'); }")
    marked = page.evaluate("""() => { const cat = (Alpine.$data(document.body).catalogs || []).find(c => c.id === 'warehouse');
      const s = cat && cat.schemas.find(s => s.name === 'shop'); return s ? s.tables.filter(t => t.materialized).map(t => t.name) : null; }""")
    check("the tree marks the view, not the table", marked == ["by_store"], marked)
    print("an ordinary table")
    open_table(page, "orders")
    check("has no Refresh tab", not page.locator("[data-testid=tab-mview]").is_visible())
    print("the view, as its owner")
    open_table(page, "by_store")
    tab = page.locator("[data-testid=tab-mview]")
    check("has a Refresh tab", tab.is_visible())
    tab.click()
    panel = page.locator("[data-testid=mview-panel]")
    check("which says how it refreshes", "when one of its sources changes" in panel.inner_text(), panel.inner_text()[:300])
    check("...its state and rows", page.locator("[data-testid=mview-state]").inner_text().lower() == "ok"
          and page.locator("[data-testid=mview-rows]").inner_text() == "3 rows")
    check("...the query and the sources", "GROUP BY store" in page.locator("[data-testid=mview-query]").inner_text()
          and page.locator("[data-testid=mview-source]").all_inner_texts() == ["warehouse.shop.orders"])
    before = page.locator("[data-testid=mview-refresh-row]").count()
    page.locator("[data-testid=mview-refresh]").click()
    page.wait_for_function(f"() => document.querySelectorAll('[data-testid=mview-refresh-row]').length > {before}", timeout=30000)
    check("Refresh now records a new refresh", page.locator("[data-testid=mview-refresh-row]").count() == before + 1)
    page.locator("[data-testid=mview-pause]").click()
    page.wait_for_function("() => Alpine.$data(document.body).mv.view?.paused === true", timeout=20000)
    check("Pause switches it off", page.locator("[data-testid=mview-pause]").inner_text() == "Resume"
          and page.locator("[data-testid=mview-state]").inner_text().lower() == "paused")
    page.locator("[data-testid=mview-pause]").click()
    page.wait_for_function("() => Alpine.$data(document.body).mv.view?.paused === false", timeout=20000)
    check("Resume switches it on again", page.locator("[data-testid=mview-pause]").inner_text() == "Pause")
    for mode in ("light", "dark"):
        page.evaluate(f"() => {{ document.documentElement.classList.toggle('dark', {str(mode == 'dark').lower()}); }}")
        page.wait_for_timeout(300)
        os.makedirs(os.environ.get("ARTIFACT_DIR", "ci/.local/artifacts"), exist_ok=True)
        page.screenshot(path=os.path.join(os.environ.get("ARTIFACT_DIR", "ci/.local/artifacts"), f"mviews-{mode}.png"))
        check(f"the panel shows in {mode} mode", panel.is_visible())
    print("a plain reader")
    sign_in(page, "plain", "plainpass1234")
    open_table(page, "by_store")
    page.locator("[data-testid=tab-mview]").click()
    check("sees the state and rows", page.locator("[data-testid=mview-state]").is_visible()
          and page.locator("[data-testid=mview-rows]").inner_text() == "3 rows")
    check("...but no query, no sources and no buttons", page.locator("[data-testid=mview-query]").count() == 0
          and page.locator("[data-testid=mview-source]").count() == 0 and page.locator("[data-testid=mview-refresh]").count() == 0
          and "GROUP BY" not in page.locator("[data-testid=mview-panel]").inner_text())
    print("deleting the view")
    dialogs = []

    def on_dialog(d):
        dialogs.append(d.message)
        d.accept()
    page.on("dialog", on_dialog)
    sign_in(page, "admin", "adminpassword123")
    open_table(page, "by_store")
    page.get_by_title("Drop Table").click()
    page.wait_for_function("() => true")
    page.wait_for_timeout(500)
    check("Drop Table on a view points to Delete view and drops nothing", dialogs and "Delete view" in dialogs[-1]
          and page.locator("[data-testid=tab-mview]").is_visible(), dialogs)
    page.locator("[data-testid=tab-mview]").click()
    page.locator("[data-testid=mview-delete]").click()
    page.wait_for_function("""() => { const cat = (Alpine.$data(document.body).catalogs || []).find(c => c.id === 'warehouse');
      const s = cat && cat.schemas.find(s => s.name === 'shop'); return s && !s.tables.some(t => t.name === 'by_store'); }""", timeout=30000)
    check("Delete view asks first", any("Delete the self-refreshing view" in m for m in dialogs), dialogs)
    left = page.evaluate("""() => { const cat = (Alpine.$data(document.body).catalogs || []).find(c => c.id === 'warehouse');
      const s = cat && cat.schemas.find(s => s.name === 'shop'); return s ? s.tables.map(t => t.name) : null; }""")
    check("...and the view is gone from the tree, its source table stays", left == ["orders"], left)
    sel = page.evaluate("() => { const t = Alpine.$data(document.body).selectedTable; return t && t.table_name; }")
    check("...and the deleted view is no longer the selected table", sel != "by_store", sel)
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
