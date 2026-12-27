#!/usr/bin/env python3
"""Dashboard colours (Playwright, /usr/bin/python3): a new dashboard keeps today's colours; the organisation preset set on the Branding
tab colours every dashboard without its own; a dashboard's own colours win; a bad value is refused, a hard-to-read one saved with a
warning; the embedded view uses the same colours; both dialogs are readable in light and dark mode; the page throws no errors.
Starts its own throwaway studio `dcui` on 8153 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_dashboard_colours_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
d = api("POST", "/api/dashboards", {"name": "Colour board", "description": ""})
did = (d.get("dashboard") or d)["id"]
api("POST", f"/api/dashboards/{did}/widgets", {"title": "Bars", "type": "bar", "x_col": "k", "y_col": "v",
    "query": "SELECT 'k' || range AS k, range AS v FROM range(4)"})
api("POST", f"/api/dashboards/{did}/widgets", {"title": "Slices", "type": "pie", "x_col": "k", "y_col": "v",
    "query": "SELECT 'k' || range AS k, range + 1 AS v FROM range(3)"})
api("POST", f"/api/dashboards/{did}/widgets", {"title": "Bubbles", "type": "bubble", "x_col": "x", "y_col": "y",
    "query": "SELECT range AS x, range * 2 AS y, range + 3 AS z FROM range(4)"})
"""
BASE, STUDIO = _ui_studio.self_started("dcui", 8153, SETUP)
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
  return [...document.querySelectorAll(sel)].filter(e => e.offsetParent && e.innerText.trim()).map(e => {
    const bg = background(e), fg = blend(getComputedStyle(e).color, bg); const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    return Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100; });
}"""

CHART = """(title) => {
  const d = Alpine.$data(document.body);
  const w = (d.currentDashboard?.widgets || []).find(x => x.title === title);
  const el = w && document.getElementById('chart-' + w.id);
  const inst = el && window.echarts && echarts.getInstanceByDom(el);
  if (!inst) return null;
  const o = inst.getOption();
  const s = (o.series || [])[0] || {};
  return { bar: (s.itemStyle || {}).color, border: (s.itemStyle || {}).borderColor, palette: o.color };
}"""


def open_board(page):
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'dashboards'; "
                  "const list = await (await fetch('/api/dashboards')).json(); const b = list.dashboards.find(x => x.name === 'Colour board'); "
                  "await d.fetchDashboard(b.id); }")
    page.wait_for_function(CHART.replace("(title) =>", "() => ((title) =>") + ")('Bars') !== null", timeout=30000)
    page.wait_for_timeout(500)


def chart(page, title):
    return page.evaluate(CHART, title)


with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1500, "height": 1000})
    page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": "admin", "password": "adminpassword123"})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)
    presets = page.evaluate("async () => (await (await fetch('/api/dashboard-style')).json()).presets")
    earth = next(x for x in presets if x["id"] == "earth")

    print("today's colours")
    open_board(page)
    c = chart(page, "Bars")
    check("a new dashboard's bars are #6366f1", c and str(c["bar"]).lower() == "#6366f1", c)

    print("the organisation's colours")
    page.evaluate("() => Alpine.$data(document.body).openSettingsModal()")
    page.locator("[data-testid=settings-tab-branding]").click()
    page.locator("[data-testid=org-colours]").wait_for(timeout=20000)
    page.locator("[data-testid=org-colours-source]").select_option("earth")
    page.locator("[data-testid=org-colours-save]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=org-colours-saved]')?.offsetParent", timeout=20000)
    for mode in ("light", "dark"):
        page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        page.wait_for_timeout(300)
        low = [r for r in page.evaluate(CONTRAST, "[data-testid=org-colours] label, [data-testid=org-colours] p, [data-testid=org-colours] span") if r < 4.5]
        check(f"the Branding card is readable in {mode} mode", not low, low)
    page.evaluate("() => Alpine.$data(document.body).showSettingsModal = false")
    page.reload(wait_until="networkidle")
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)
    open_board(page)
    c = chart(page, "Bars")
    check("the bars take earth's accent", c and str(c["bar"]).lower() == earth["accent"], (c, earth["accent"]))
    c = chart(page, "Slices")
    check("the pie takes earth's palette", c and [x.lower() for x in (c["palette"] or [])][:len(earth["palette"])] == earth["palette"], c)
    c = chart(page, "Bubbles")
    check("the bubbles' edge takes the accent too (it stayed indigo)", c and str(c["border"]).lower() == earth["accent"], (c, earth["accent"]))

    print("the open dashboard follows a change of the organisation's colours")
    ocean = page.evaluate("async () => (await (await fetch('/api/dashboard-style')).json()).presets.find(p => p.id === 'ocean')")
    page.evaluate("async () => { const d = Alpine.$data(document.body); await d.loadOrgColours(); d.orgCol.source = 'ocean'; await d.saveOrgColours(); }")
    page.wait_for_function("(a) => { const d = Alpine.$data(document.body); return d.currentDashboard?.colors?.accent === a; }", arg=ocean["accent"], timeout=20000)
    page.wait_for_timeout(500)
    c = chart(page, "Bars")
    check("the open dashboard is redrawn in the new colours without a reload", c and str(c["bar"]).lower() == ocean["accent"], (c, ocean["accent"]))
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.orgCol.source = 'earth'; await d.saveOrgColours(); }")
    page.wait_for_function("(a) => Alpine.$data(document.body).currentDashboard?.colors?.accent === a", arg=earth["accent"], timeout=20000)

    print("the dashboard's own colours")
    page.locator("[data-testid=dash-colours]").click()
    page.locator("[data-testid=dash-colours-dialog]").wait_for(timeout=20000)
    page.locator("[data-testid=colours-source]").select_option("custom")
    page.locator("[data-testid=colours-accent]").fill("red")
    page.locator("[data-testid=colours-palette]").fill("#123456")
    page.locator("[data-testid=colours-save]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=colours-error]')?.innerText.trim()", timeout=20000)
    check("'red' is refused and nothing is saved",
          page.evaluate("async () => { const d = Alpine.$data(document.body); return (await (await fetch('/api/dashboards/' + d.currentDashboard.id)).json()).style; }") is None)
    page.locator("[data-testid=colours-accent]").fill("#ffff00")
    page.locator("[data-testid=colours-save]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=colours-warnings]')?.innerText.includes('#ffff00')", timeout=20000)
    check("a hard-to-read colour is saved with a warning", True)
    for mode in ("light", "dark"):
        page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        page.wait_for_timeout(300)
        low = [r for r in page.evaluate(CONTRAST, "[data-testid=dash-colours-dialog] label, [data-testid=dash-colours-dialog] p, [data-testid=dash-colours-dialog] li") if r < 4.5]
        check(f"the Colours dialog is readable in {mode} mode", not low, low)
    page.locator("[data-testid=colours-accent]").fill("#123456")
    page.locator("[data-testid=colours-palette]").fill("#123456, #abcdef")
    page.locator("[data-testid=colours-save]").click()
    # #123456 is dark: the dialog stays open with its warning, the dashboard is already redrawn
    page.wait_for_function(CHART.replace("(title) =>", "() => ((title) =>") + ")('Bars')?.bar === '#123456'", timeout=20000)
    check("the bars take the dashboard's own accent", True)
    page.keyboard.press("Escape")
    c = chart(page, "Slices")
    check("the pie takes its own palette", c and [x.lower() for x in (c["palette"] or [])][:2] == ["#123456", "#abcdef"], c)

    print("the Refresh button reloads the open dashboard")
    page.evaluate("""async () => { const d = Alpine.$data(document.body); const w = d.currentDashboard.widgets.find(x => x.title === 'Bars');
        await fetch('/api/dashboards/' + d.currentDashboard.id + '/widgets/' + w.id, { method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ...w, result: undefined, title: 'Bars renamed' }) }); }""")
    page.locator("button[title='Refresh Platform']").click()
    try:
        page.wait_for_function("() => (Alpine.$data(document.body).currentDashboard?.widgets || []).some(w => w.title === 'Bars renamed')", timeout=20000)
        refreshed = True
    except Exception:
        refreshed = False
    check("Refresh shows a change made elsewhere", refreshed)

    print("the embedded view")
    did = page.evaluate("() => Alpine.$data(document.body).currentDashboard.id")
    emb = ctx.new_page(); emb.on("pageerror", lambda e: errs.append("embed: " + str(e)))
    emb.goto(f"{BASE}/embed/dashboard/{did}", wait_until="networkidle")
    try:
        emb.wait_for_function("() => { const els = [...document.querySelectorAll('div')].filter(e => window.echarts && echarts.getInstanceByDom(e)); "
                              "return els.some(e => { const s = (echarts.getInstanceByDom(e).getOption().series || [])[0] || {}; "
                              "return s.type === 'bar' && (s.itemStyle || {}).color === '#123456'; }); }", timeout=30000)
        embedded = True
    except Exception:
        embedded = False
    check("the embedded view draws the bars in #123456", embedded)
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
