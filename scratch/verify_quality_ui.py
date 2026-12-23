#!/usr/bin/env python3
"""The Quality tab of a table (Playwright, /usr/bin/python3): an admin adds two rules, runs them now and sees the results and their
history, the table gets a red dot in the catalog tree, the schedule is saved and survives a reload, a masked viewer sees pass / fail
without the measured value, the text is readable in light and dark mode, and the page throws no errors. Starts its own throwaway
studio `qcui` on 8151 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_quality_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
from web import auth
from web.governance import policies, tags
auth.create_user("bob", "userpass1234", "Bob", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
r = api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.dbo.orders AS SELECT * FROM (VALUES (1, 10), (2, NULL), (3, 11), (4, 12), (5, 13)) t(order_id, customer_id)"})
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="customer_id", tag_key="pii", tag_value="name")
policies.create_policy({"name": "Mask ids", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
"""
BASE, STUDIO = _ui_studio.self_started("qcui", 8151, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)

CONTRAST = """(sel) => {
  const lum = (c) => { const m = c.match(/[\\d.]+/g).map(Number); const [r, g, b] = m.slice(0, 3).map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
                       return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const blend = (fg, bg) => { const f = fg.match(/[\\d.]+/g).map(Number), b = bg.match(/[\\d.]+/g).map(Number); const a = f.length > 3 ? f[3] : 1;
                              return `rgb(${[0, 1, 2].map(i => Math.round(f[i] * a + b[i] * (1 - a))).join(',')})`; };
  const background = (el) => { const layers = []; for (let e = el; e; e = e.parentElement) { const c = getComputedStyle(e).backgroundColor;
                                 if (c && c !== 'rgba(0, 0, 0, 0)' && c !== 'transparent') { layers.push(c); if ((c.match(/[\\d.]+/g) || []).length < 4) break; } }
                               let bg = 'rgb(255,255,255)'; for (const c of layers.reverse()) bg = blend(c, bg); return bg; };
  return [...document.querySelectorAll(sel)].filter(e => e.offsetParent).map(e => {
    const bg = background(e), fg = blend(getComputedStyle(e).color, bg); const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    return Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100; });
}"""


def open_quality(page, user, password):
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.selectTable('dbo', 'orders', 'warehouse'); }")
    page.locator("[data-testid=tab-quality]").click()
    page.locator("[data-testid=quality-panel]").wait_for(timeout=20000)


with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1400, "height": 1000})
    page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    open_quality(page, "admin", "adminpassword123")

    print("adding rules and running them")
    page.locator("[data-testid=qc-kind]").select_option("not_null")
    page.locator("[data-testid=qc-column]").select_option("customer_id")
    page.locator("[data-testid=qc-add]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 1", timeout=20000)
    page.locator("[data-testid=qc-kind]").select_option("row_count")
    page.locator("[data-testid=qc-min]").fill("1")
    page.locator("[data-testid=qc-add]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 2", timeout=20000)
    rules = page.locator("[data-testid=qc-rule]").all_inner_texts()
    check("both rules are listed in words", "customer_id is never empty" in rules[0] and "At least 1 rows" in rules[1], rules)
    page.locator("[data-testid=qc-run]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=qc-state]')?.innerText.includes('FAILING')", timeout=60000)
    rules = page.locator("[data-testid=qc-rule]").all_inner_texts()
    check("Run now: the empty-value rule fails with 20 %", "FAIL" in rules[0] and "20" in rules[0], rules)
    check("...the row count passes with 5", "PASS" in rules[1] and "5" in rules[1], rules)
    check("...each rule shows its history", page.locator("[data-testid=qc-history-mark]").count() >= 2)
    check("the table's header gets a red dot", "rose" in (page.locator("[data-testid=quality-header-dot]:visible").first.get_attribute("class") or ""))
    page.evaluate("() => { const d = Alpine.$data(document.body); d.expandedCatalogs = { ...(d.expandedCatalogs || {}), warehouse: true }; if (!d.isSchemaExpanded('warehouse', 'dbo')) d.toggleSchema('warehouse', 'dbo'); }")
    try:
        page.wait_for_function("() => [...document.querySelectorAll('[data-testid=quality-dot]')].some(e => e.offsetParent)", timeout=20000)
        dot = True
    except Exception:
        dot = False
    check("the table gets a quality dot in the catalog", dot)
    check("...red for a failing table", dot and "rose" in (page.locator("[data-testid=quality-dot]:visible").first.get_attribute("class") or ""))

    print("schedule")
    page.locator("[data-testid=qc-schedule]").select_option("daily")
    page.locator("[data-testid=qc-time]").fill("06:00")
    page.locator("[data-testid=qc-save-schedule]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=qc-schedule-saved]')?.offsetParent", timeout=20000)
    page.reload(wait_until="networkidle")
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.selectTable('dbo', 'orders', 'warehouse'); }")
    page.locator("[data-testid=tab-quality]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 2", timeout=20000)
    check("the schedule survives a reload", page.locator("[data-testid=qc-schedule]").input_value() == "daily"
          and page.locator("[data-testid=qc-time]").input_value() == "06:00",
          (page.locator("[data-testid=qc-schedule]").input_value(), page.locator("[data-testid=qc-time]").input_value()))

    for mode in ("light", "dark"):
        page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        page.wait_for_timeout(400)
        ratios = page.evaluate(CONTRAST, "[data-testid=qc-rule] [data-testid=qc-status], [data-testid=qc-rule] [data-testid=qc-text]")
        check(f"{mode} mode: the results are readable (contrast >= 4.5)", ratios and min(ratios) >= 4.5, ratios)
    check("no page errors (admin)", not errs, errs)

    print("a masked viewer")
    ctx2 = b.new_context(viewport={"width": 1400, "height": 1000})
    page2 = ctx2.new_page(); errs2 = []; page2.on("pageerror", lambda e: errs2.append(str(e)))
    open_quality(page2, "bob", "userpass1234")
    page2.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 2", timeout=20000)
    rules = page2.locator("[data-testid=qc-rule]").all_inner_texts()
    check("bob sees FAIL but not the 20 %", "FAIL" in rules[0] and "20" not in rules[0], rules)
    check("...and no editing tools", page2.locator("[data-testid=qc-add]:visible").count() == 0
          and page2.locator("[data-testid=qc-run]:visible").count() == 0)
    check("no page errors (bob)", not errs2, errs2)
    b.close()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS"); sys.exit(1 if FAIL else 0)
