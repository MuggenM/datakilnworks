#!/usr/bin/env python3
"""Delete schema button in the catalog tree (Playwright, /usr/bin/python3): an admin sees a trash button on an EMPTY schema only
(never dbo, never a schema with tables), deleting asks first, Cancel keeps it, OK removes it from the tree; a refusal by the server
(a file in the folder) is shown as a message and the schema stays; a plain user sees no button; the page throws no errors.
Starts its own throwaway studio `sdui` on 8155 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_schema_delete_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
api("POST", "/api/catalogs/warehouse/schemas", {"schema_name": "empty_one"})
api("POST", "/api/catalogs/warehouse/schemas", {"schema_name": "has_file"})
api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.full_one.t AS SELECT 1 AS a"})
import os
open(os.path.join(os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse"), "has_file", "notes.txt"), "w").write("x")
from web import auth
auth.create_user("plain", "plainpass1234", "Plain", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
"""
BASE, STUDIO = _ui_studio.self_started("sdui", 8155, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)

ROW = "[data-testid=schema-delete]"


def buttons(page):
    """The schema names whose row has a delete button the page shows (on hover)."""
    return page.evaluate("""() => { const d = Alpine.$data(document.body);
      const cat = (d.catalogs || []).find(c => c.id === 'warehouse');
      return cat ? cat.schemas.filter(s => d.canDeleteSchema(cat, s)).map(s => s.name).sort() : null; }""")


def schema_names(page):
    return page.evaluate("""() => { const cat = (Alpine.$data(document.body).catalogs || []).find(c => c.id === 'warehouse');
      return cat ? cat.schemas.map(s => s.name).sort() : null; }""")


def sign_in(page, user, password):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.evaluate("() => Alpine.$data(document.body).showSettingsModal = false")
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.fetchCatalogs(); "
                  "if (!d.isCatalogExpanded('warehouse')) d.toggleCatalog('warehouse'); }")
    page.wait_for_function("() => (Alpine.$data(document.body).catalogs || []).some(c => c.id === 'warehouse')", timeout=30000)


def row_button(page, name):
    row = page.locator(f"[data-testid=schema-row][data-schema='warehouse.{name}']")
    row.hover()
    return row.locator(ROW)


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_context(viewport={"width": 1500, "height": 1000}).new_page()
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    sign_in(page, "admin", "adminpassword123")
    print("the button")
    check("only the empty schemas have one (not dbo, not a schema with a table)", buttons(page) == ["empty_one", "has_file"], buttons(page))
    btn = row_button(page, "empty_one")
    check("it shows when the row is hovered", btn.is_visible())
    print("deleting asks first")
    page.once("dialog", lambda d: d.dismiss())
    btn.click()
    page.wait_for_timeout(800)
    check("Cancel keeps the schema", "empty_one" in (schema_names(page) or []), schema_names(page))
    page.once("dialog", lambda d: d.accept())
    row_button(page, "empty_one").click()
    page.wait_for_function("() => !(Alpine.$data(document.body).catalogs || []).find(c => c.id === 'warehouse').schemas.some(s => s.name === 'empty_one')",
                           timeout=20000)
    check("OK removes it from the tree", "empty_one" not in (schema_names(page) or []), schema_names(page))
    print("a refusal is shown")
    page.once("dialog", lambda d: d.accept())
    row_button(page, "has_file").click()
    page.wait_for_function("() => document.body.innerText.includes('is not empty')", timeout=20000)
    check("a folder with a file is refused with the server's reason, and stays", "has_file" in (schema_names(page) or []), schema_names(page))
    print("a plain user")
    sign_in(page, "plain", "plainpass1234")
    check("sees no delete button", buttons(page) == [], buttons(page))
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
