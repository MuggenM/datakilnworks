#!/usr/bin/env python3
"""App forms (Playwright, /usr/bin/python3): an author builds a Form, an update form and an Editable table in the form dialog; Test as
me writes nothing; a viewer submits (a double click makes one row), the table block shows the new row, Edit changes it, a stale edit
says reload; a viewer who may not write the table sees the form disabled with the reason; an XSS string is stored and shown as text;
the form is readable in light and dark mode; the embedded view shows no form; the page throws no errors.
Starts its own throwaway studio `afui` on 8156 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_app_forms_ui.py"""
import json, os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
from web import auth, permissions
from web.dashboard_permissions import grant_permission
api("POST", "/api/sql/execute", {"query": "CREATE SCHEMA IF NOT EXISTS warehouse.finance"})
r = api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.finance.budget AS SELECT * FROM (VALUES "
        "(1::BIGINT, 'rent', 100::BIGINT, 'seed', TIMESTAMP '2026-12-28 10:00:07.123456'), (2::BIGINT, 'travel', 50::BIGINT, 'seed', NULL::TIMESTAMP)) "
        "t(line_id, reason, amount, submitted_by, noted_at)"})
assert r.get("success"), r
api("POST", "/api/catalogs", {"name": "Ops", "id": "ops", "description": ""})
r = api("POST", "/api/sql/execute", {"query": "CREATE TABLE ops.dbo.orders AS SELECT 1::BIGINT AS id, 'x' AS note"})
assert r.get("success"), r
for u in ("carol", "bob"):
    auth.create_user(u, u + "pass1234", u.title(), role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
admin = auth.get_user_by_username("admin")
permissions.grant_catalog_permission("ops", auth.get_user_by_username("bob")["id"], "READ", admin)
a = api("POST", "/api/dashboard-apps", {"name": "Budget app"})
aid = (a.get("dashboard") or a)["id"]
w = api("POST", f"/api/dashboards/{aid}/widgets", {"title": "Ops order", "type": "form", "query": "",
        "form": {"target": "ops.dbo.orders", "mode": "insert", "fields": [{"column": "id", "type": "integer", "required": True}]}})
assert w.get("id"), w
uo = api("POST", f"/api/dashboards/{aid}/widgets", {"title": "Ops edit", "type": "form", "query": "",
         "form": {"target": "ops.dbo.orders", "mode": "update", "key": ["id"], "fields": [{"column": "note", "type": "text"}]}})
assert uo.get("id"), uo
t = api("POST", f"/api/dashboards/{aid}/widgets", {"title": "Ops orders", "type": "editable_table", "query": "SELECT id, note FROM ops.dbo.orders",
        "edit_form": uo["id"]})
assert t.get("id"), t
for u in ("carol", "bob"):
    grant_permission(aid, user=u, level="viewer", granted_by="admin")
print("APP=" + aid)
"""
BASE, STUDIO = _ui_studio.self_started("afui", 8156, SETUP)
FAIL = []
XSS = "<img src=x onerror=window.__xss=1>"
TYPES = []      # the column types the form dialog showed
PICKED = []     # what the table field's list offered, and the field's value after a click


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


def sql(page, q):
    return page.evaluate("async (q) => (await (await fetch('/api/sql/execute', {method: 'POST', headers: {'Content-Type': 'application/json'}, "
                         "body: JSON.stringify({query: q})})).json())", q)


def lines(page):
    r = sql(page, "SELECT line_id, reason, amount FROM warehouse.finance.budget ORDER BY line_id")
    return r.get("rows") or []


def sign_in(ctx, user, pw):
    page = ctx.new_page()
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.on("framenavigated", lambda f: f == page.main_frame and print(f"  [nav] {user}: {f.url}"))
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": pw})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)
    return page, errs


def open_app(page):
    for attempt in range(3):      # a rare reload right after sign-in destroys the context; the [nav] lines show it
        try:
            _open_app(page)
            return
        except Exception as exc:
            if attempt == 2 or "context was destroyed" not in str(exc):
                raise
            page.wait_for_load_state("load")
            page.wait_for_function("() => !!(window.Alpine && Alpine.$data(document.body)?.currentUser)", timeout=30000)


def _open_app(page):
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'dashboards'; "
                  "const list = await (await fetch('/api/dashboards')).json(); const b = list.dashboards.find(x => x.name === 'Budget app'); "
                  "await d.fetchDashboard(b.id); }")
    page.wait_for_selector("[data-testid=app-form]", timeout=30000)
    page.wait_for_timeout(500)


def form(page, title):
    return page.locator("[data-testid=app-form]").filter(has=page.locator(f"[data-form-title='{title}']"))


def build_form(page, title, mode, roles, key=()):
    """roles: column -> 'field' | 'required' | value for a fixed column ('$user', ...)."""
    page.click("[data-testid=add-form]")
    dlg = page.locator("[data-testid=form-dlg]")
    dlg.wait_for(state="visible")
    dlg.locator("[data-testid=fdlg-title]").fill(title)
    dlg.locator("[data-testid=fdlg-target]").fill("budg")
    opt = dlg.locator("[data-testid=fdlg-target-option]:visible", has_text="warehouse.finance.budget")
    try:
        opt.first.wait_for(timeout=15000)
        PICKED.append(dlg.locator("[data-testid=fdlg-target-option]:visible").all_inner_texts())
        opt.first.click()
    except Exception:
        PICKED.append(None)
        dlg.locator("[data-testid=fdlg-target]").fill("warehouse.finance.budget")
    PICKED.append(dlg.locator("[data-testid=fdlg-target]").input_value())
    dlg.locator("[data-testid=fdlg-load]").click()
    page.wait_for_selector("[data-testid=fdlg-col]", timeout=20000)
    TYPES.extend(dlg.locator("[data-testid=fdlg-type]").all_inner_texts())
    dlg.locator("[data-testid=fdlg-mode]").select_option(mode)
    for col, role in roles.items():
        row = dlg.locator(f"[data-testid=fdlg-col][data-col='{col}']")
        if role in ("field", "required"):
            row.locator("[data-testid=fdlg-role]").select_option("field")
            if role == "required":
                row.locator("[data-testid=fdlg-required]").check()
        else:
            row.locator("[data-testid=fdlg-role]").select_option("fixed")
            row.locator("[data-testid=fdlg-fixed]").fill(role)
    for col in key:
        dlg.locator(f"[data-testid=fdlg-col][data-col='{col}'] [data-testid=fdlg-role]").select_option("key")
    dlg.locator("[data-testid=fdlg-save]").click()
    page.wait_for_selector("[data-testid=form-dlg]", state="hidden", timeout=20000)
    err = page.evaluate("() => Alpine.$data(document.body).fDlg.error")
    return err


def save_row(pg, rd):
    """Save in the row editor and wait for it to close; on a timeout say what the editor shows."""
    rd.locator("[data-testid=row-save]").click()
    try:
        pg.wait_for_selector("[data-testid=row-dlg]", state="hidden", timeout=20000)
    except Exception:
        print("  [FAIL] | the row editor stayed open: " + str(pg.evaluate("() => Alpine.$data(document.body).rowDlg.msg")))
        raise


with sync_playwright() as p:
    b = p.chromium.launch()
    actx = b.new_context(viewport={"width": 1500, "height": 1100})
    page, errs = sign_in(actx, "admin", "adminpassword123")
    for attempt in range(3):      # the page may still reload once right after sign-in ("execution context was destroyed")
        try:
            aid = page.evaluate("async () => (await (await fetch('/api/dashboards')).json()).dashboards.find(x => x.name === 'Budget app').id")
            break
        except Exception:
            if attempt == 2:
                raise
            page.wait_for_load_state("load")
            page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)

    print("building the blocks")
    open_app(page)
    check("the app has an Add form button", page.locator("[data-testid=add-form]").is_visible())
    for mode in ("light", "dark"):
        page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        page.click("[data-testid=add-form]")
        page.wait_for_selector("[data-testid=form-dlg]", state="visible")
        look = page.evaluate("""() => [...document.querySelectorAll('[data-testid=form-dlg] input[type=text], [data-testid=form-dlg] select')]
            .filter(e => e.offsetParent).map(e => { const c = getComputedStyle(e);
              return { border: parseFloat(c.borderTopWidth), bg: c.backgroundColor, w: e.getBoundingClientRect().width }; })""")
        dark_bg = all(x["bg"] not in ("rgb(255, 255, 255)",) for x in look)
        check(f"the form dialog's inputs have a border ({mode} mode)", look and all(x["border"] >= 1 for x in look), look[:3])
        if mode == "dark":
            check("...and a dark background in dark mode", look and dark_bg, look[:3])
        page.evaluate("() => { Alpine.$data(document.body).fDlg.open = false; }")
    page.evaluate("() => { const d = Alpine.$data(document.body); if (d.isDarkMode) d.toggleTheme(); }")
    err = build_form(page, "Add line", "insert", {"line_id": "required", "reason": "field", "amount": "field", "submitted_by": "$user"})
    check("the insert form is saved from the dialog", not err and form(page, "Add line").count() == 1, err)
    check("typing in the table field lists matching tables to pick", len(PICKED) >= 2 and PICKED[0]
          and all("budg" in t for t in PICKED[0]) and PICKED[1] == "warehouse.finance.budget", PICKED[:2])
    check("the dialog shows plain column types", TYPES and "long" in TYPES and "string" in TYPES and not any("Type(" in t for t in TYPES), TYPES)
    err = build_form(page, "Edit line", "update", {"reason": "field", "amount": "field", "noted_at": "field"}, key=("line_id",))
    check("the update form is saved from the dialog", not err, err)
    check("...and on its own page it asks to be opened from its table",
          "from its table" in form(page, "Edit line").inner_text(), form(page, "Edit line").inner_text()[:200])
    page.click("[data-testid=add-editable]")
    dlg = page.locator("[data-testid=form-dlg]")
    prob = dlg.locator("[data-testid=fdlg-table-problem]")
    check("an editable table without a chosen form cannot be saved, and says why", dlg.locator("[data-testid=fdlg-save]").is_disabled()
          and prob.is_visible() and "Pick the form" in prob.inner_text(), prob.inner_text() if prob.count() else "no message")
    dlg.locator("[data-testid=fdlg-title]").fill("Lines")
    page.evaluate("() => { Alpine.$data(document.body).fDlg.form.query = 'SELECT line_id, reason, amount, noted_at FROM warehouse.finance.budget ORDER BY line_id'; }")
    dlg.locator("[data-testid=fdlg-edit-form]").select_option(label="Edit line")
    dlg.locator("[data-testid=fdlg-save]").click()
    page.wait_for_selector("[data-testid=form-dlg]", state="hidden", timeout=20000)
    page.wait_for_selector("[data-testid=editable-table][data-table-title=Lines] tbody tr", timeout=20000)
    check("the editable table shows the table's rows", page.locator("[data-testid=editable-table][data-table-title=Lines] tbody tr").count() == 2)

    # an app whose only form adds rows: the dialog says to add a form that changes rows first
    page.evaluate("""async () => { const d = Alpine.$data(document.body);
        const a = await (await fetch('/api/dashboard-apps', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: 'Only adds'})})).json();
        const id = (a.dashboard || a).id;
        await fetch(`/api/dashboards/${id}/widgets`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({title: 'Add only', type: 'form', query: '',
            form: {target: 'warehouse.finance.budget', mode: 'insert', fields: [{column: 'line_id', type: 'integer', required: true}]}})});
        await d.fetchDashboard(id); d.openFormDlg('editable_table'); }""")
    dlg.wait_for(state="visible")
    prob = dlg.locator("[data-testid=fdlg-table-problem]")
    txt = prob.inner_text() if prob.count() and prob.is_visible() else ""
    check("...and in an app with no form that changes rows, says to add one first", "no form that changes" in txt.lower() and "Change a row" in txt
          and dlg.locator("[data-testid=fdlg-save]").is_disabled(), txt or "no message")
    check("...its edit list says so too", "No form here changes rows yet" in dlg.locator("[data-testid=fdlg-edit-form]").inner_text(),
          dlg.locator("[data-testid=fdlg-edit-form]").inner_text())
    page.evaluate("() => { Alpine.$data(document.body).fDlg.open = false; }")
    open_app(page)

    print("Test as me")
    f = form(page, "Add line")
    f.locator("[data-field='line_id']").fill("9")
    f.locator("[data-testid=form-test]").click()
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=form-msg]')].some(e => e.innerText.includes('Checked'))", timeout=20000)
    check("Test as me writes nothing", not any(r["line_id"] == 9 for r in lines(page)), lines(page))

    print("a viewer submits")
    cctx = b.new_context(viewport={"width": 1500, "height": 1100})
    cpage, cerrs = sign_in(cctx, "carol", "carolpass1234")
    open_app(cpage)
    check("a viewer sees no Test as me button", form(cpage, "Add line").locator("[data-testid=form-test]").count() == 0
          or not form(cpage, "Add line").locator("[data-testid=form-test]").is_visible())
    f = form(cpage, "Add line")
    f.locator("[data-field='line_id']").fill("10")
    f.locator("[data-field='reason']").fill(XSS)
    f.locator("[data-field='amount']").fill("7")
    f.locator("[data-testid=form-submit]").dblclick()
    cpage.wait_for_function("() => [...document.querySelectorAll('[data-testid=editable-table][data-table-title=Lines] tbody tr')].length === 3", timeout=30000)
    rows = [r for r in lines(page) if r["line_id"] == 10]
    check("a double click makes one row", len(rows) == 1, rows)
    check("the XSS string is stored as typed", rows and rows[0]["reason"] == XSS, rows)
    cell = cpage.locator("[data-testid=editable-table][data-table-title=Lines] tbody tr").filter(has_text="onerror")
    check("...and shown as text", cell.count() == 1 and cpage.evaluate("() => window.__xss === undefined"))
    check("the fixed column holds the viewer's name",
          (sql(page, "SELECT submitted_by FROM warehouse.finance.budget WHERE line_id = 10").get("rows") or [{}])[0].get("submitted_by") == "carol")
    check("the form is empty again after the save", form(cpage, "Add line").locator("[data-field='line_id']").input_value() == "")

    print("edit")
    row = cpage.locator("[data-testid=editable-table][data-table-title=Lines] tbody tr").filter(has_text="onerror")
    row.locator("[data-testid=row-edit]").click()
    rd = cpage.locator("[data-testid=row-dlg]")
    rd.wait_for(state="visible")
    cpage.wait_for_function("() => (document.querySelector('[data-testid=row-key]')?.innerText || '').trim().length > 0", timeout=20000)
    check("the key is shown, not editable", rd.locator("[data-testid=row-key]").inner_text().strip().startswith("line_id"),
          rd.inner_text()[:400] + " | " + str(cpage.evaluate("() => { const d = Alpine.$data(document.body).rowDlg; return {msg: d.msg, key: d.key, info: !!d.info}; }")))
    check("the row's values are filled in", rd.locator("[data-field='amount']").input_value() == "7")
    rd.locator("[data-field='amount']").fill("8")
    save_row(cpage, rd)
    cpage.wait_for_function("() => [...document.querySelectorAll('[data-testid=editable-table][data-table-title=Lines] tbody tr')].some(r => r.innerText.includes('onerror') && /\\b8\\b/.test(r.innerText))", timeout=20000)
    check("Edit changed the row", [r["amount"] for r in lines(page) if r["line_id"] == 10] == [8], lines(page))

    print("an edit keeps what was not changed")
    row = cpage.locator("[data-testid=editable-table][data-table-title=Lines] tbody tr").filter(has_text="rent")
    row.locator("[data-testid=row-edit]").click()
    rd.wait_for(state="visible")
    cpage.wait_for_function("() => (document.querySelector('[data-testid=row-key]')?.innerText || '').trim().length > 0", timeout=20000)
    check("a date-time field says it is UTC", "(UTC)" in rd.inner_text(), rd.inner_text()[:300])
    rd.locator("[data-field='amount']").fill("101")
    save_row(cpage, rd)
    got = (sql(page, "SELECT amount, CAST(noted_at AS VARCHAR) AS t FROM warehouse.finance.budget WHERE line_id = 1").get("rows") or [{}])[0]
    check("an unchanged timestamp keeps its seconds", got.get("amount") == 101 and str(got.get("t")).startswith("2026-12-28 10:00:07.123456"), got)

    print("a stale edit")
    row = cpage.locator("[data-testid=editable-table][data-table-title=Lines] tbody tr").filter(has_text="onerror")
    row.locator("[data-testid=row-edit]").click()
    rd.wait_for(state="visible")
    cpage.wait_for_function("() => (document.querySelector('[data-testid=row-key]')?.innerText || '').trim().length > 0", timeout=20000)
    wid = page.evaluate("() => Alpine.$data(document.body).currentDashboard.widgets.find(w => w.title === 'Edit line').id")
    r = page.evaluate("async (a) => { const r = await fetch(`/api/dashboard-apps/${a[0]}/forms/${a[1]}/submit`, {method: 'POST', headers: {'Content-Type': 'application/json'}, "
                      "body: JSON.stringify({request_id: crypto.randomUUID(), key: {line_id: 10}, values: {reason: a[2], amount: 9, noted_at: null}, before: {reason: a[2], amount: 8, noted_at: null}})}); return r.status; }",
                      [aid, wid, XSS])
    check("someone else changes the row meanwhile", r == 200, r)
    rd.locator("[data-field='amount']").fill("11")
    rd.locator("[data-testid=row-save]").click()
    cpage.wait_for_function("() => (document.querySelector('[data-testid=row-msg]')?.innerText || '').includes('Reload')", timeout=20000)
    check("the stale edit says reload and changes nothing", [r["amount"] for r in lines(page) if r["line_id"] == 10] == [9], lines(page))
    rd.locator("[data-testid=row-reload]").click()
    cpage.wait_for_selector("[data-testid=row-dlg]", state="hidden", timeout=20000)
    cpage.wait_for_function("() => [...document.querySelectorAll('[data-testid=editable-table][data-table-title=Lines] tbody tr')].some(r => r.innerText.includes('onerror') && /\\b9\\b/.test(r.innerText))", timeout=20000)
    check("Reload shows the other change", True)

    print("readable in both modes")
    for mode in ("light", "dark"):
        cpage.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        cpage.wait_for_timeout(400)
        ratios = cpage.evaluate(CONTRAST, "[data-testid=app-form] label > span, [data-testid=form-reason], [data-testid=editable-table] td")
        check(f"form text is readable in {mode} mode", ratios and min(ratios) >= 4.5, ratios)

    print("a viewer who may not write the table")
    bctx = b.new_context(viewport={"width": 1500, "height": 1100})
    bpage, berrs = sign_in(bctx, "bob", "bobpass1234")
    open_app(bpage)
    bpage.wait_for_function("() => (document.querySelector(\"[data-form-title='Ops order']\")?.closest('[data-testid=app-form]')?.innerText || '').includes('may not write')", timeout=20000)
    of = form(bpage, "Ops order")
    check("the form is disabled with the reason", of.locator("[data-testid=form-submit]").is_disabled()
          and "may not write" in of.locator("[data-testid=form-reason]").inner_text(), of.inner_text()[:300])
    ot = bpage.locator("[data-testid=editable-table][data-table-title='Ops orders']")
    try:
        bpage.wait_for_function("() => (document.querySelector(\"[data-table-title='Ops orders']\")?.parentElement?.querySelector('[data-testid=table-reason]')?.innerText || '').includes('may not write')", timeout=20000)
    except Exception:
        pass
    reason = ot.locator("xpath=..").locator("[data-testid=table-reason]")
    check("an editable table whose form the viewer cannot use has Edit greyed out", ot.locator("[data-testid=row-edit]").count() == 1
          and ot.locator("[data-testid=row-edit]").is_disabled(), ot.inner_text()[:200] if ot.count() else "no table")
    check("...and says why before anyone clicks", reason.count() == 1 and "may not write" in reason.inner_text(),
          reason.inner_text() if reason.count() else "no reason shown")

    print("embed")
    page.goto(f"{BASE}/embed/dashboard/{aid}")
    page.wait_for_function("() => document.body.innerText.includes('only available in the studio')", timeout=30000)
    check("the embedded view shows a note, no inputs", page.locator("input").count() == 0)

    for name, e in (("admin", errs), ("carol", cerrs), ("bob", berrs)):
        check(f"no page errors ({name})", not e, e[:3])
    b.close()

print("\n" + ("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}"))
sys.exit(1 if FAIL else 0)
