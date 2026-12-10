#!/usr/bin/env python3
"""A dbt model's SQL is edited in Monaco (Playwright, host /usr/bin/python3; hand test N9: the edit box was a plain text area and
lost the syntax colours the read-only view has). Throwaway studio `dmui` on port 8138.
Checks: Edit SQL opens the model's text in Monaco as SQL with coloured tokens, typed text reaches the page state, Ctrl+S saves the
model (on disk too) and closes the editor; Cancel and opening another model ask first when there are unsaved changes; when Monaco
cannot load (cdnjs blocked) the plain text box is used and Save & Compile saves. ARTIFACT_DIR receives screenshots.
Locally: DOCKER_NETWORK=datakilnworks_default (a plain docker run here cannot download DuckDB's delta extension)."""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8138"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
MODEL_FILE = "/workspace/dbt_project/models/staging/edit_me.sql"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
def in_studio(code):
    return sh("docker", "exec", "dmui", "python", "-c", code)
def read_model():
    return in_studio(f"print(open('{MODEL_FILE}').read(), end='')").stdout.rstrip("\n")   # the server ends the file with a newline
sh("docker", "rm", "-f", "dmui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "dmui", "-p", "127.0.0.1:8138:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = in_studio("import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch()

        def sign_in(pg):
            pg.goto(BASE)
            pg.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            pg.fill("input[x-ref=loginUsernameInput]", "admin"); pg.fill("input[type=password]:visible", "adminpassword123"); pg.keyboard.press("Enter")
            pg.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)

        def open_model(pg, name):
            pg.evaluate("() => { const d = Alpine.$data(document.body); d.currentView = 'dbt'; d.fetchDbtAll(); }")
            pg.wait_for_function(f"() => (Alpine.$data(document.body).dbtModels || []).some(m => m.name === '{name}')", timeout=120000)
            pg.evaluate(f"() => {{ const d = Alpine.$data(document.body); d.selectDbtModel(d.dbtModels.find(m => m.name === '{name}')); }}")
            pg.wait_for_function(f"() => Alpine.$data(document.body).selectedDbtModelDetail?.name === '{name}'", timeout=60000)

        ctx = b.new_context(viewport={"width": 1500, "height": 1000}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        editor = lambda expr: page.evaluate("() => { const e = window.__dkwDbtEditor; return e ? " + expr + " : null; }")
        sign_in(page)
        r = page.request.post(f"{BASE}/api/dbt/models", data={"name": "edit_me", "layer": "staging", "materialization": "view",
                                                             "sql_content": "{{ config(materialized='view') }}\n\nselect 1 as a\n"}, timeout=180000)
        check("a model is created", r.ok, r.text()[:300])
        open_model(page, "edit_me")

        print("edit in Monaco")
        page.locator("[data-testid=dbt-edit-sql]").click()
        mon = page.locator("[data-testid=dbt-monaco] .monaco-editor")
        try:
            mon.wait_for(state="visible", timeout=30000); has_monaco = True
        except Exception:
            has_monaco = False
        check("Edit SQL opens a code editor (Monaco)", has_monaco)
        check("...as SQL", editor("e.getModel().getLanguageId()") == "sql", editor("e.getModel().getLanguageId()"))
        check("...with the model's text", "select 1 as a" in (editor("e.getValue()") or ""), editor("e.getValue()"))
        check("...and the plain text box is not shown", not page.locator("[data-testid=dbt-sql-editor]").is_visible())
        page.wait_for_timeout(500)
        colours = page.evaluate("""() => { const s = new Set();
            document.querySelectorAll('[data-testid=dbt-monaco] .view-line span span').forEach(x => x.className.split(' ').forEach(c => c.startsWith('mtk') && s.add(c)));
            return s.size; }""")
        check("...with syntax colours", colours >= 2, colours)
        page.locator("[data-testid=dbt-monaco] .monaco-editor textarea").focus()
        page.keyboard.press("Control+a"); page.keyboard.press("Delete")
        page.keyboard.type("select 2 as b")
        check("typed text reaches the page state", data("d.modelSqlEditBuffer") == "select 2 as b", repr(data("d.modelSqlEditBuffer")))
        page.screenshot(path=f"{ART}/dbt_model_edit.png")
        page.keyboard.press("Control+s")
        page.wait_for_function("() => !Alpine.$data(document.body).isEditingModelSql", timeout=180000)
        check("Ctrl+S saves the model", read_model() == "select 2 as b", repr(read_model()))
        check("...and the editor is closed", page.evaluate("() => !window.__dkwDbtEditor"))
        page.wait_for_function("() => (Alpine.$data(document.body).selectedDbtModelDetail?.raw_sql || '').includes('select 2')", timeout=60000)
        check("...and the view shows the new text", "select 2 as b" in page.locator("[data-testid=dbt-sql-view]").inner_text())

        print("unsaved changes")
        asked = []
        def on_dialog(dlg):
            asked.append(dlg.message); dlg.dismiss()
        page.on("dialog", on_dialog)
        page.locator("[data-testid=dbt-edit-sql]").click()
        mon.wait_for(state="visible", timeout=30000)
        editor("(e.setValue('select 3 as c'), true)")
        page.locator("[data-testid=dbt-edit-cancel]").click()
        page.wait_for_timeout(300)
        check("Cancel asks first", asked and "unsaved changes" in asked[0], asked)
        check("...and staying keeps the text", data("d.isEditingModelSql && d.modelSqlEditBuffer") == "select 3 as c")
        asked.clear()
        page.evaluate("() => { const d = Alpine.$data(document.body); d.selectDbtModel(d.dbtModels.find(m => m.name !== 'edit_me')); }")
        page.wait_for_timeout(300)
        check("opening another model asks first", asked and "unsaved changes" in asked[0], asked)
        check("...and staying keeps the model and text", data("d.selectedDbtModel?.name === 'edit_me' && d.modelSqlEditBuffer") == "select 3 as c")
        page.remove_listener("dialog", on_dialog)
        page.once("dialog", lambda dlg: dlg.accept())
        page.locator("[data-testid=dbt-edit-cancel]").click()
        page.wait_for_function("() => !Alpine.$data(document.body).isEditingModelSql", timeout=5000)
        check("discarding closes the editor", page.evaluate("() => !window.__dkwDbtEditor"))
        check("...and the file is unchanged", read_model() == "select 2 as b", repr(read_model()))
        page.locator("[data-testid=dbt-edit-sql]").click()
        mon.wait_for(state="visible", timeout=30000)
        page.evaluate("() => { const d = Alpine.$data(document.body); d.selectDbtModel(d.dbtModels.find(m => m.name !== 'edit_me')); }")
        page.wait_for_function("() => Alpine.$data(document.body).selectedDbtModel?.name !== 'edit_me'", timeout=5000)
        check("opening another model without changes does not ask, and closes the editor",
              page.evaluate("() => !window.__dkwDbtEditor") and data("d.isEditingModelSql") is False)
        check("no JavaScript errors", not errors, errors)

        print("without Monaco")
        ctx2 = b.new_context(viewport={"width": 1500, "height": 1000})
        ctx2.route("**/cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = _ui_slow.apply(ctx2.new_page()); errors2 = []
        page.on("pageerror", lambda e: errors2.append(str(e)))
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        sign_in(page)
        open_model(page, "edit_me")
        page.locator("[data-testid=dbt-edit-sql]").click()
        ed = page.locator("[data-testid=dbt-sql-editor]")
        ed.wait_for(state="visible", timeout=10000)
        check("the plain text box has the model's text", ed.input_value().rstrip("\n") == "select 2 as b", repr(ed.input_value()))
        page.wait_for_timeout(1000)
        check("...and stays when Monaco cannot load", ed.is_visible() and page.locator("[data-testid=dbt-monaco] .monaco-editor").count() == 0)
        ed.fill("select 4 as d")
        page.locator("[data-testid=dbt-edit-save]").click()
        page.wait_for_function("() => !Alpine.$data(document.body).isEditingModelSql", timeout=180000)
        check("...and Save & Compile saves", read_model() == "select 4 as d", repr(read_model()))
        check("no JavaScript errors without Monaco", not errors2, errors2)
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "dmui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
