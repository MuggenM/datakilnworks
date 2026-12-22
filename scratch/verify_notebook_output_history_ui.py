#!/usr/bin/env python3
"""Notebook reads in the query history and the readability of a cell's error output (Playwright, /usr/bin/python3):
  * the History's Source filter "Notebook" lists every notebook client (NOTEBOOK, NOTEBOOK_KERNEL = a local kernel's reads through the
    studio, NOTEBOOK_SANDBOX), and every row carries a source label (rows of those clients had none, hand test N51);
  * a cell's error output is readable in light AND dark mode (contrast >= 4.5 for its heading and its traceback; in light mode the
    text was pale red on pale red).
Starts its own throwaway studio `nhui` on 8149 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_notebook_output_history_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps on a CI runner)
SETUP = """
from web.audit import log_query
for client in ("SQL_EDITOR", "NOTEBOOK", "NOTEBOOK_KERNEL", "NOTEBOOK_SANDBOX", "POSTGRES_WIRE", "GENIE"):
    log_query(query_text=f"SELECT 'from {client.lower()}' AS src", duration_ms=1, rows_produced=1, client=client, user="admin")
"""
BASE, STUDIO = _ui_studio.self_started("nhui", 8149, SETUP)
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

with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1400, "height": 1000})
    assert ctx.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"}).ok
    page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    page.goto(BASE, wait_until="networkidle")
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=20000)

    print("the query history")
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'history'; d.historyFilter.client = 'NOTEBOOK'; await d.fetchHistory(); }")
    page.wait_for_function("() => !Alpine.$data(document.body).historyLoading", timeout=10000)
    page.wait_for_timeout(800)
    texts = page.locator("tbody tr:visible").all_inner_texts()
    found = {c for c in ("notebook", "notebook_kernel", "notebook_sandbox") if any(f"'from {c}'" in x for x in texts)}
    check("Source = Notebook lists every notebook client", found == {"notebook", "notebook_kernel", "notebook_sandbox"}, texts)
    check("...and nothing else", not any("'from sql_editor'" in x or "'from genie'" in x for x in texts), texts)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.historyFilter.client = 'ALL'; await d.fetchHistory(); }")
    page.wait_for_timeout(800)
    unlabeled = []
    for client in ("sql_editor", "notebook", "notebook_kernel", "notebook_sandbox", "postgres_wire", "genie"):
        row = page.locator(f"tr:has-text(\"'from {client}'\"):visible").first
        if row.count() == 0 or not row.locator("[data-testid=hist-source]:visible").count():
            unlabeled.append(client)
    check("every row has a source label", not unlabeled, unlabeled)
    def label(c):
        el = page.locator(f"tr:has-text(\"'from {c}'\"):visible [data-testid=hist-source]:visible")
        return el.first.inner_text().strip() if el.count() else None
    check("a notebook's read through the studio is labelled Notebook", label("notebook_kernel") == "Notebook", label("notebook_kernel"))

    print("the error output of a notebook cell")
    page.evaluate("""() => { const d = Alpine.$data(document.body); d.currentView = 'workspace';
        d.workspaceFileDetail = { rel_path: 'Users/admin/x.ipynb', name: 'x.ipynb', type: 'notebook', cells: [
          { id: 'c1', cell_type: 'code', source: "%sql SELECT 1", execution_count: 1,
            outputs: [{ type: 'error', ename: 'RuntimeError', evalue: 'Tables of lake are read through the studio', traceback: ['Traceback (most recent call last)', '--> 341 res = duckrun_conn.sql(query)'] }] }] };
        d.selectedWorkspaceItem = { rel_path: 'Users/admin/x.ipynb', name: 'x.ipynb', type: 'notebook' }; }""")
    try:
        page.locator("[data-testid=nb-error-output]:visible").first.wait_for(timeout=10000)
    except Exception:
        check("the error output is shown", False, "no [data-testid=nb-error-output]")
    for mode in ("light", "dark"):
        page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        page.wait_for_timeout(400)
        ratios = page.evaluate(CONTRAST, "[data-testid=nb-error-output] [data-testid=nb-error-title], [data-testid=nb-error-output] [data-testid=nb-error-line]")
        check(f"{mode} mode: the error text is readable (contrast >= 4.5)", ratios and min(ratios) >= 4.5, ratios)
    check("no page errors", not errs, errs)
    b.close()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS"); sys.exit(1 if FAIL else 0)
