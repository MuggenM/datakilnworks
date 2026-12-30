#!/usr/bin/env python3
"""Phone layout (Playwright, host /usr/bin/python3). Below 768 px the left menu is a drawer (the menu button in the header,
a backdrop, Escape, and it closes when a view is chosen); the views most used on a phone fit 390 px without anything
sticking out to the right (wide tables scroll inside their own `overflow-x-auto` box); the editors show "Best used on a
larger screen". A 1600 px desktop keeps the fixed menu and shows neither the menu button nor the hint. Zero CSP violations.
Throwaway studio `phui` on port 8137. ARTIFACT_DIR receives screenshots."""
import json, os, subprocess, sys, time, urllib.request
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8137"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:600]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)

# Elements whose right edge is past the viewport, outermost only, unless an ancestor is a horizontal scroller the page
# declares on purpose (class overflow-x-auto) or a wide editor (data-wide-ok).
OVERFLOW_JS = r"""() => {
  const W = window.innerWidth, out = [];
  const visible = el => { const r = el.getBoundingClientRect(); if (r.width < 1 || r.height < 1) return null;
    const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || +cs.opacity === 0) return null; return r; };
  const allowed = el => { for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
    if (a.hasAttribute('data-wide-ok') || a.classList.contains('monaco-editor')) return true;
    if ((a.className && typeof a.className === 'string') && /(^|\s)overflow-x-(auto|scroll)(\s|$)/.test(a.className)
        && a.getBoundingClientRect().right <= W + 1) return true; } return false; };
  const bad = new Set();
  for (const el of document.querySelectorAll('body *')) {
    if (['SCRIPT', 'STYLE', 'TEMPLATE', 'OPTION'].includes(el.tagName)) continue;
    const r = visible(el); if (!r || r.right <= W + 1 || r.left >= W) continue;
    // something inside a box that clips it at the right (a cut-off, not a sideways scroll) still counts
    if (allowed(el)) continue;
    bad.add(el);
  }
  for (const el of bad) { let a = el.parentElement, inner = false; for (; a; a = a.parentElement) if (bad.has(a)) { inner = true; break; }
    if (inner) continue;
    const r = el.getBoundingClientRect();
    out.push(`${el.tagName.toLowerCase()}${el.getAttribute('data-testid') ? '[' + el.getAttribute('data-testid') + ']' : ''}.${String(el.className).slice(0, 70)} right=${Math.round(r.right)} text=${(el.innerText || '').trim().slice(0, 40)}`); }
  return out;
}"""

sh("docker", "rm", "-f", "phui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "phui", "-p", "127.0.0.1:8137:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "WH_STARTER_ENDPOINT=http://127.0.0.1:9", "-e", "WH_ANALYTICS_PRO_ENDPOINT=http://127.0.0.1:9", "-e", "WH_ETL_BATCH_ENDPOINT=http://127.0.0.1:9",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(120):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = sh("docker", "exec", "phui", "python", "-c",
           "import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch()
        csp = []

        def new_page(w, h):
            ctx = b.new_context(viewport={"width": w, "height": h}, is_mobile=w < 768, has_touch=w < 768)
            ctx.add_init_script("document.addEventListener('securitypolicyviolation', e => (window.__csp = window.__csp || []).push(e.violatedDirective + ' ' + e.blockedURI))")
            pg = _ui_slow.apply(ctx.new_page()); errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            return pg, errs

        def sign_in(pg):
            pg.goto(BASE)
            pg.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            return pg

        def finish_sign_in(pg):
            pg.fill("input[x-ref=loginUsernameInput]", "admin"); pg.fill("input[type=password]:visible", "adminpassword123"); pg.keyboard.press("Enter")
            pg.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)
            pg.wait_for_timeout(1500)

        def go(pg, view, call=""):
            pg.evaluate(f"() => {{ const d = Alpine.$data(document.body); d.currentView = {json.dumps(view)}; {call} }}")
            pg.wait_for_timeout(1200)

        def fits(pg, name):
            bad = pg.evaluate(OVERFLOW_JS)
            pg.screenshot(path=f"{ART}/mobile_{name}.png")
            check(f"{name}: nothing sticks out to the right", not bad, bad[:8])
            sw = pg.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
            check(f"{name}: no page-wide sideways scroll", sw[0] <= sw[1], sw)

        print("phone, 390 x 844")
        pg, errs = new_page(390, 844)
        sign_in(pg)
        fits(pg, "sign_in")
        finish_sign_in(pg)
        # a little data for the views
        pg.evaluate("""async () => {
          await fetch('/api/sql/execute', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({query: 'SELECT 42 AS answer'})});
          await fetch('/api/sql/execute', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({query: 'CREATE TABLE warehouse.dbo.phone_telemetry_with_a_long_name AS SELECT 1 AS a'})});
          await fetch('/api/dashboard-apps/samples/' + 'sample_sales_explorer' + '/clone', {method: 'POST'}).catch(() => null);
        }""")

        aside_box = lambda: pg.evaluate("() => { const r = document.querySelector('aside').getBoundingClientRect(); return [r.left, r.right]; }")
        check("the menu is hidden at first", aside_box()[1] <= 1, aside_box())
        btn = pg.locator("[data-testid=nav-toggle]")
        check("the header has a menu button", btn.count() == 1 and btn.is_visible())
        fits(pg, "home")
        btn.click(); pg.wait_for_timeout(500)
        check("the menu button opens the drawer", aside_box()[0] >= -1 and aside_box()[1] > 150, aside_box())
        check("a backdrop covers the page", pg.locator("[data-testid=nav-backdrop]").is_visible())
        pg.screenshot(path=f"{ART}/mobile_drawer.png")
        pg.locator("aside button", has_text="Jobs & Pipelines").click(); pg.wait_for_timeout(800)
        check("choosing a view opens it and closes the drawer",
              pg.evaluate("() => Alpine.$data(document.body).currentView") == "jobs" and aside_box()[1] <= 1, aside_box())
        btn.click(); pg.wait_for_timeout(400); pg.keyboard.press("Escape"); pg.wait_for_timeout(500)
        check("Escape closes the drawer", aside_box()[1] <= 1, aside_box())
        btn.click(); pg.wait_for_timeout(400); pg.locator("[data-testid=nav-backdrop]").click(position={"x": 370, "y": 400}); pg.wait_for_timeout(500)
        check("a tap on the backdrop closes the drawer", aside_box()[1] <= 1, aside_box())

        go(pg, "dashboards", "d.loadDashboards();")
        fits(pg, "dashboards")
        did = pg.evaluate("() => { const l = Alpine.$data(document.body).dashboards || []; return l.length ? l[0].id : null; }")
        check("a dashboard exists", bool(did))
        if did:
            pg.evaluate(f"() => Alpine.$data(document.body).selectDashboard({json.dumps(did)})"); pg.wait_for_timeout(3000)
            fits(pg, "dashboard_open")
        go(pg, "apps", "d.loadApps();")
        fits(pg, "apps")
        go(pg, "jobs", "d.fetchJobs();")
        fits(pg, "jobs")
        go(pg, "alerts", "d.fetchAlerts();")
        fits(pg, "alerts")
        go(pg, "history", "d.fetchHistory();")
        fits(pg, "history")
        go(pg, "portal_releases", "d.loadPortalReview();")
        fits(pg, "releases")

        # the catalog: a table's details used to share the phone's width with the tree (about 70 px, actions cut off; 2026-12-30)
        go(pg, "catalog", "d.fetchCatalogs && d.fetchCatalogs();")
        tree_w = pg.evaluate("() => { const t = document.querySelector('[data-testid=catalog-tree]') || document.querySelector('[data-testid=catalog-toolbar]')?.closest('.w-80'); return t ? Math.round(t.getBoundingClientRect().width) : 0; }")
        check("phone catalog: the tree takes the whole width", tree_w >= 380, tree_w)
        fits(pg, "catalog_tree")
        tbl = pg.locator("button", has_text="phone_telemetry_with_a_long_name").first
        if tbl.count() and not tbl.is_visible():
            pg.evaluate("() => { const d = Alpine.$data(document.body); d.toggleAllSchemas && !d.allSchemasExpanded && d.toggleAllSchemas(); }"); pg.wait_for_timeout(800)
        check("phone catalog: the table is in the tree", tbl.count() == 1)
        if tbl.count():
            tbl.click(); pg.wait_for_timeout(2500)
            q = pg.locator("button:visible", has_text="Query in SQL Editor").first
            box = q.bounding_box() if q.count() else None
            check("phone catalog: a tapped table's actions are on screen", bool(box) and box["x"] >= 0 and box["x"] + box["width"] <= 391, box)
            pane_w = pg.evaluate("() => { const h = [...document.querySelectorAll('h2')].find(e => e.innerText.includes('phone_telemetry')); return h ? Math.round(h.closest('.flex-1.flex.flex-col.overflow-hidden').getBoundingClientRect().width) : 0; }")
            check("phone catalog: the table's details take the whole width", pane_w >= 380, pane_w)
            fits(pg, "catalog_table")
            back = pg.locator("[data-testid=catalog-back]")
            check("phone catalog: a back button returns to the tree", back.count() == 1 and back.is_visible())
            if back.count() and back.is_visible():
                back.click(); pg.wait_for_timeout(600)
                check("...and the tree is shown again", pg.locator("[data-testid=catalog-toolbar]").is_visible())

        for name, call, close in [("settings", "openSettingsModal()", "d.showSettingsModal = false"),
                                  ("iam", "openIamModal()", "d.showIamModal = false"),
                                  ("change_password", "openChangePassword()", "d.changePasswordOpen = false"),
                                  ("two_factor", "openMfa()", "d.mfa.open = false"),
                                  ("sessions", "openSessions()", "d.sess.open = false")]:
            pg.evaluate(f"() => {{ const d = Alpine.$data(document.body); d.{call}; }}"); pg.wait_for_timeout(1500)
            fits(pg, name)
            pg.evaluate(f"() => {{ const d = Alpine.$data(document.body); {close}; }}"); pg.wait_for_timeout(400)

        go(pg, "jobs", "d.fetchJobs();")
        pg.evaluate("() => { const d = Alpine.$data(document.body); if (d.jobs.length) d.selectJob(d.jobs[0]); }"); pg.wait_for_timeout(1500)
        check("an open job hides the workflow list on a phone", pg.locator("[data-testid=job-back]").is_visible())
        for view, call in [("sql", ""), ("workspace", ""), ("jobs", ""), ("lineage", "d.fetchGlobalLineage();"), ("dbt", "d.fetchDbtAll();")]:
            go(pg, view, call)
            hint = pg.locator(f"[data-testid=larger-screen-hint]:visible")
            check(f"{view}: says it is best used on a larger screen", hint.count() == 1 and "larger screen" in hint.inner_text(), hint.count())
        csp_phone = pg.evaluate("() => window.__csp || []")
        check("phone: no CSP violations", not csp_phone, csp_phone)
        check("phone: no JavaScript errors", not errs, errs)

        print("desktop, 1600 x 1000")
        pg, errs = new_page(1600, 1000)
        sign_in(pg); finish_sign_in(pg)
        check("desktop: the menu is in place", pg.evaluate("() => { const r = document.querySelector('aside').getBoundingClientRect(); return r.left >= 0 && r.width > 150; }"))
        btn = pg.locator("[data-testid=nav-toggle]")
        check("desktop: a menu button to fold the menu away", btn.is_visible())
        main_w = lambda: pg.evaluate("() => document.querySelector('main').getBoundingClientRect().width")
        w_open = main_w()
        btn.click(); pg.wait_for_timeout(300)
        check("desktop: folding hides the menu", not pg.locator("aside").is_visible())
        check("desktop: ...and the page gets the room", main_w() > w_open + 150, (w_open, main_w()))
        pg.reload(); pg.wait_for_function("() => window.Alpine && document.querySelector('[x-data]')._x_dataStack", timeout=60000); pg.wait_for_timeout(1500)
        check("desktop: the menu stays folded after a reload", not pg.locator("aside").is_visible())
        pg.locator("[data-testid=nav-toggle]").click(); pg.wait_for_timeout(300)
        check("desktop: the button brings it back", pg.evaluate("() => document.querySelector('aside').getBoundingClientRect().width > 150"))
        go(pg, "catalog", "d.fetchCatalogs && d.fetchCatalogs();")
        cut = pg.evaluate("""() => { const pane = document.querySelector('[data-testid=catalog-toolbar]'); if (!pane) return ['no toolbar'];
            const box = (document.querySelector('[data-testid=catalog-tree]') || pane.closest('.w-80')).getBoundingClientRect();
            return [...pane.querySelectorAll('button')].filter(b => b.offsetParent).filter(b => { const r = b.getBoundingClientRect(); return r.right > box.right + 0.5; }).map(b => b.title || b.innerText); }""")
        check("desktop catalog: no toolbar button is cut off", not cut, cut)
        dt = pg.locator("button", has_text="phone_telemetry_with_a_long_name").first
        if not dt.is_visible():
            pg.evaluate("() => { const d = Alpine.$data(document.body); d.toggleAllSchemas && !d.allSchemasExpanded && d.toggleAllSchemas(); }"); pg.wait_for_timeout(800)
        dt.click(); pg.wait_for_timeout(2000)
        both = pg.evaluate("() => [!!document.querySelector('[data-testid=catalog-toolbar]')?.offsetParent, [...document.querySelectorAll('button')].some(b => b.offsetParent && b.innerText.includes('Query in SQL Editor')), !!document.querySelector('[data-testid=catalog-back]')?.offsetParent]")
        check("desktop catalog: the tree and the table's details side by side, no back button", both == [True, True, False], both)
        pg.screenshot(path=f"{ART}/desktop_catalog.png", clip={"x": 0, "y": 0, "width": 900, "height": 300})
        pg.locator("[data-testid=nav-toggle]").click(); pg.wait_for_timeout(300)
        pg.screenshot(path=f"{ART}/desktop_catalog_folded.png", clip={"x": 0, "y": 0, "width": 900, "height": 300})
        pg.locator("[data-testid=nav-toggle]").click(); pg.wait_for_timeout(300)
        for view, call in [("dashboards", "d.loadDashboards();"), ("jobs", "d.fetchJobs();"), ("sql", "")]:
            go(pg, view, call)
            bad = pg.evaluate(OVERFLOW_JS)
            check(f"desktop {view}: nothing sticks out", not bad, bad[:6])
        check("desktop: no larger-screen hint", pg.locator("[data-testid=larger-screen-hint]:visible").count() == 0)
        pg.screenshot(path=f"{ART}/desktop_sql.png")
        csp_desk = pg.evaluate("() => window.__csp || []")
        check("desktop: no CSP violations", not csp_desk, csp_desk)
        check("desktop: no JavaScript errors", not errs, errs)
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "phui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
