#!/usr/bin/env python3
"""Column lineage in the lineage view (Playwright, /usr/bin/python3): selecting a table lists its columns; a column shows where its data
comes from and what uses it, through every step; clicking an entry selects that table and column; the text is readable in light and dark
mode; the page throws no errors. Starts its own throwaway studio `clui` on 8152 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_column_lineage_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
for q in ("CREATE TABLE warehouse.dbo.src AS SELECT * FROM (VALUES (1, 2)) t(x, y)",
          "CREATE TABLE warehouse.dbo.o AS SELECT x AS a, y FROM warehouse.dbo.src",
          "CREATE TABLE warehouse.dbo.o2 AS SELECT a AS b FROM warehouse.dbo.o"):
    r = api("POST", "/api/sql/execute", {"query": q, "catalog": "warehouse"})
"""
BASE, STUDIO = _ui_studio.self_started("clui", 8152, SETUP)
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


def texts(page, testid):
    return page.locator(f"[data-testid={testid}] [data-testid=lineage-column-link]").all_inner_texts()


def wait_links(page, testid, want, timeout=20000):
    page.wait_for_function("([t, w]) => { const s = [...document.querySelectorAll(`[data-testid=${t}] [data-testid=lineage-column-link]`)].map(e => e.innerText); "
                           "return w.every(x => s.some(y => y.startsWith(x))); }", arg=[testid, want], timeout=timeout)


with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1500, "height": 1000})
    page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'lineage'; await d.fetchGlobalLineage(); }")
    page.wait_for_function("() => (Alpine.$data(document.body).globalLineage?.nodes || []).some(n => n.id === 'table:warehouse.dbo.o2')", timeout=30000)

    print("a table's columns")
    page.evaluate("() => { const d = Alpine.$data(document.body); d.selectLineageNode(d.globalLineage.nodes.find(n => n.id === 'table:warehouse.dbo.o2')); }")
    try:
        page.locator("[data-testid=lineage-columns] [data-testid=lineage-column][data-name=b]").wait_for(timeout=20000)
        listed = True
    except Exception:
        listed = False
    check("selecting o2 lists its column b", listed)
    if listed:
        page.locator("[data-testid=lineage-column][data-name=b]").click()
        try:
            wait_links(page, "lineage-comes-from", ["warehouse.dbo.o.a", "warehouse.dbo.src.x"])
            ok = True
        except Exception:
            ok = False
        check("b comes from o.a and src.x", ok, texts(page, "lineage-comes-from"))
        check("...src.x is two steps away", any(t.startswith("warehouse.dbo.src.x") and "2 steps" in t for t in texts(page, "lineage-comes-from")),
              texts(page, "lineage-comes-from"))
        check("the panel does not say not traced", page.locator("[data-testid=lineage-not-traced]:visible").count() == 0)

        print("following a link")
        page.locator("[data-testid=lineage-comes-from] [data-testid=lineage-column-link]", has_text="warehouse.dbo.src.x").click()
        try:
            page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.selectedLineageNode?.id === 'table:warehouse.dbo.src' && d.lineageCols.selected === 'x'; }",
                                   timeout=20000)
            moved = True
        except Exception:
            moved = False
        check("clicking src.x selects src with column x", moved,
              page.evaluate("() => { const d = Alpine.$data(document.body); return [d.selectedLineageNode?.id, d.lineageCols.selected]; }"))
        try:
            wait_links(page, "lineage-used-by", ["warehouse.dbo.o.a", "warehouse.dbo.o2.b"])
            used = True
        except Exception:
            used = False
        check("src.x is used by o.a and o2.b", used, texts(page, "lineage-used-by"))

        for mode in ("light", "dark"):
            page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
            page.wait_for_timeout(300)
            low = [r for r in page.evaluate(CONTRAST, "[data-testid=lineage-columns] button, [data-testid=lineage-columns] div") if r < 4.5]
            check(f"readable in {mode} mode (contrast >= 4.5)", not low, low)
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
