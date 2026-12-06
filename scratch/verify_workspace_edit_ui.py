#!/usr/bin/env python3
"""Workspace text files are edited in the studio (Playwright, host /usr/bin/python3; hand test J1: a Python file could only be
looked at; hand test M2: the plain text box did not behave like a Python editor). Throwaway studio `weui` on port 8134.
Checks: Edit opens the text in Monaco with the file's language (Python: indent after a colon), Ctrl+S saves it (on disk too),
the view shows the new text; a file changed elsewhere since it was opened is not overwritten (error shown, file unchanged); leaving a
file with unsaved changes asks first; a file that is not text has no Edit button; when Monaco cannot load (cdnjs blocked)
the plain text box is used and saves. ARTIFACT_DIR receives screenshots."""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8134"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
def in_studio(code):
    return sh("docker", "exec", "weui", "python", "-c", code)
def read_file(rel):
    return in_studio(f"print(open('/workspace/notebooks/{rel}').read(), end='')").stdout
sh("docker", "rm", "-f", "weui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "weui", "-p", "127.0.0.1:8134:8891",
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
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1000}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        page.goto(BASE)
        page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
        page.fill("input[x-ref=loginUsernameInput]", "admin"); page.fill("input[type=password]:visible", "adminpassword123"); page.keyboard.press("Enter")
        page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)
        r = page.request.post(f"{BASE}/api/workspace/item", data={"target_dir": "Users/admin", "name": "helpers", "type": "python"})
        check("a Python file is created", r.ok, r.text()[:200])
        in_studio("open('/workspace/notebooks/Users/admin/blob.bin','wb').write(b'\\xff\\x00\\x01')")
        page.evaluate("() => { Alpine.$data(document.body).currentView = 'workspace'; }")
        # The sign-in's own tree load opens the scratchpad; opening a file before it finished was overwritten (CI)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.rel_path || '').endsWith('_scratchpad.ipynb')", timeout=60000)

        def open_file(rel):
            page.evaluate(f"() => {{ Alpine.$data(document.body).selectWorkspaceFileByPath('{rel}'); }}")
            page.wait_for_function(f"() => Alpine.$data(document.body).workspaceFileDetail?.rel_path === '{rel}'", timeout=20000)

        def sign_in(pg):
            pg.goto(BASE)
            pg.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            pg.fill("input[x-ref=loginUsernameInput]", "admin"); pg.fill("input[type=password]:visible", "adminpassword123"); pg.keyboard.press("Enter")
            pg.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)

        model = lambda expr: page.evaluate("() => { const e = window.__dkwWsEditor; return e ? " + expr + " : null; }")

        print("edit and save")
        open_file("Users/admin/helpers.py")
        page.locator("[data-testid=ws-edit]").click()
        mon = page.locator("[data-testid=ws-monaco] .monaco-editor")
        try:
            mon.wait_for(state="visible", timeout=30000); has_monaco = True
        except Exception:
            has_monaco = False
        check("Edit opens a code editor (Monaco)", has_monaco)
        check("...in the file's language", model("e.getModel().getLanguageId()") == "python", model("e.getModel().getLanguageId()"))
        check("...with the file's text", "def greet" in (model("e.getValue()") or ""), model("e.getValue()"))
        check("...and the plain text box is not shown", not page.locator("[data-testid=ws-editor]").is_visible())
        page.locator("[data-testid=ws-monaco] .monaco-editor textarea").focus()
        page.keyboard.press("Control+a"); page.keyboard.press("Delete")
        page.keyboard.type("def add(a, b):"); page.keyboard.press("Enter"); page.keyboard.type("return a + b")
        typed = model("e.getValue()")
        check("Python indents after a colon", typed == "def add(a, b):\n    return a + b", repr(typed))
        check("...and the text reaches the page state", data("d.wsEdit.text") == typed, repr(data("d.wsEdit.text")))
        page.screenshot(path=f"{ART}/workspace_edit.png")
        page.keyboard.press("Control+s")
        page.wait_for_function("() => !Alpine.$data(document.body).wsEdit.active", timeout=15000)
        check("Ctrl+S saves the file", read_file("Users/admin/helpers.py") == "def add(a, b):\n    return a + b", repr(read_file("Users/admin/helpers.py")))
        check("...and the view shows the new text", "return a + b" in page.locator(".workspace-code-viewer").inner_text())
        check("...and the editor is closed", page.evaluate("() => !window.__dkwWsEditor"))

        print("a file changed elsewhere")
        page.locator("[data-testid=ws-edit]").click()
        mon.wait_for(state="visible", timeout=30000)
        in_studio("open('/workspace/notebooks/Users/admin/helpers.py','w').write('# changed elsewhere\\n')")
        model("(e.setValue('# my change\\n'), true)")
        page.locator("[data-testid=ws-save]").click()
        try:
            page.wait_for_selector("text=/Not saved: The file was changed since you opened it/", timeout=10000); shown = True
        except Exception:
            shown = False
        check("the save is refused with a message", shown)
        check("...the file keeps the other change", read_file("Users/admin/helpers.py") == "# changed elsewhere\n")
        check("...and the editor keeps my text", data("d.wsEdit.active && d.wsEdit.text") == "# my change\n")

        print("leaving with unsaved changes")
        asked = []
        def on_dialog(dlg):
            asked.append(dlg.message); dlg.dismiss()
        page.on("dialog", on_dialog)
        page.evaluate("() => { Alpine.$data(document.body).selectWorkspaceFileByPath('Users/admin/blob.bin'); }")
        page.wait_for_timeout(500)
        check("leaving asks first", asked and "unsaved changes" in asked[0], asked)
        check("...and staying keeps the text", data("d.wsEdit.active && d.wsEdit.text") == "# my change\n")
        page.remove_listener("dialog", on_dialog)
        page.once("dialog", lambda dlg: dlg.accept())
        open_file("Users/admin/blob.bin")
        check("...discarding leaves edit mode", data("d.wsEdit.active") is False)
        page.wait_for_timeout(300)
        check("a file that is not text has no Edit button", page.locator("[data-testid=ws-edit]").count() == 0)
        check("no JavaScript errors", not errors, errors)

        print("without Monaco")
        ctx2 = b.new_context(viewport={"width": 1500, "height": 1000})
        ctx2.route("**/cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = _ui_slow.apply(ctx2.new_page()); errors2 = []
        page.on("pageerror", lambda e: errors2.append(str(e)))
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        sign_in(page)
        page.evaluate("() => { Alpine.$data(document.body).currentView = 'workspace'; }")
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.rel_path || '').endsWith('_scratchpad.ipynb')", timeout=60000)
        open_file("Users/admin/helpers.py")
        page.locator("[data-testid=ws-edit]").click()
        ed = page.locator("[data-testid=ws-editor]")
        ed.wait_for(state="visible", timeout=10000)
        check("the plain text box has the file's text", ed.input_value() == "# changed elsewhere\n", repr(ed.input_value()))
        page.wait_for_timeout(1000)
        check("...and stays when Monaco cannot load", ed.is_visible() and page.locator("[data-testid=ws-monaco] .monaco-editor").count() == 0)
        ed.fill("x = 1\n")
        ed.press("Control+s")
        page.wait_for_function("() => !Alpine.$data(document.body).wsEdit.active", timeout=15000)
        check("...and saves", read_file("Users/admin/helpers.py") == "x = 1\n", repr(read_file("Users/admin/helpers.py")))
        check("no JavaScript errors without Monaco", not errors2, errors2)
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "weui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
