#!/usr/bin/env python3
"""The notebook assistant in the browser (design docs/superpowers/specs/2026-12-29-notebook-assistant-design.md): Ask AI adds ONE
new, unrun cell below the cell it was asked on (also when cells were added meanwhile), marked AI-written until it is edited; Fix with
AI replaces a failed cell's text as one undoable edit; a model answer without code adds nothing; a user who cannot run notebook code
gets no buttons; the plain text area works when Monaco cannot load. Playwright, host /usr/bin/python3; throwaway studio `naui` on port
8158 with a fake OpenAI-compatible server inside the container (127.0.0.1:8899) whose answer is read from /tmp/fake.json per call.
ARTIFACT_DIR receives screenshots."""
import json, os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8158"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
NB = "Users/admin/assist.ipynb"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
def in_studio(code):
    return sh("docker", "exec", "naui", "python", "-c", code)
def answer(content, delay=0):
    r = in_studio(f"import json; json.dump({{'content': {content!r}, 'delay': {delay}}}, open('/tmp/fake.json', 'w'))")
    assert r.returncode == 0, r.stderr

FAKE = r'''
import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        open("/tmp/fake_posts.log", "a").write(json.dumps(body) + "\n")
        a = json.load(open("/tmp/fake.json"))
        time.sleep(a.get("delay", 0))
        out = json.dumps({"choices": [{"message": {"role": "assistant", "content": a["content"]}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
ThreadingHTTPServer(("127.0.0.1", 8899), H).serve_forever()
'''
WRITE_NB = """
import json, os
p = '/workspace/notebooks/""" + NB + """'
os.makedirs(os.path.dirname(p), exist_ok=True)
cell = lambda t, s, i: {"cell_type": t, "id": i, "metadata": {}, "source": s, **({"outputs": [], "execution_count": None} if t == "code" else {})}
json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"}},
           "cells": [cell("code", "a = 40", "c1"), cell("code", "1/0", "c2")]}, open(p, "w"))
"""

sh("docker", "rm", "-f", "naui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "naui", "-p", "127.0.0.1:8158:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "OLLAMA_HOST=http://127.0.0.1:9", "-e", "LMSTUDIO_HOST=http://127.0.0.1:9", "-e", "SANDBOX_URL=http://127.0.0.1:9",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    answer(json.dumps({"code": "print(a + 2)", "explanation": "Prints a plus two."}))
    sh("docker", "exec", "-d", "naui", "python", "-c", FAKE)
    r = in_studio("import sys;sys.path.insert(0,'/workspace');from web import auth, llm_settings;c=auth.get_db_connection();"
                  "auth.create_user('uma','userpass1234','Uma',role='user');c.execute('UPDATE users SET must_change_password=0');c.commit();"
                  "llm_settings.save_llm_config({'local_openai_base_url':'http://127.0.0.1:8899/v1','ai_query_models':['small-model']})")
    check("admin, a plain user and the fake LLM are ready", r.returncode == 0, r.stderr[-300:])
    r = in_studio(WRITE_NB)
    check("a notebook is written", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch()

        def session(user, pw, block_monaco=False):
            ctx = b.new_context(viewport={"width": 1500, "height": 1100})
            if block_monaco:
                ctx.route("**/cdnjs.cloudflare.com/**", lambda route: route.abort())
            pg = _ui_slow.apply(ctx.new_page()); errs, csp = [], []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.on("console", lambda m: "Content Security Policy" in m.text and csp.append(m.text))
            _ui_slow.open_studio(pg, BASE)
            pg.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            pg.fill("input[x-ref=loginUsernameInput]", user); pg.fill("input[type=password]:visible", pw); pg.keyboard.press("Enter")
            pg.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)
            return pg, errs, csp

        def open_nb(pg, rel, n):
            pg.evaluate("() => { Alpine.$data(document.body).currentView = 'workspace'; }")
            for _ in range(20):
                pg.evaluate("(rel) => Alpine.$data(document.body).selectWorkspaceFileByPath(rel)", rel)
                try:
                    pg.wait_for_function("([rel, n]) => { const d = Alpine.$data(document.body); return d.workspaceFileDetail?.rel_path === rel && (d.workspaceFileDetail.cells || []).length >= n; }",
                                         arg=[rel, n], timeout=15000)
                except Exception:
                    continue
                pg.wait_for_timeout(1500)
                if pg.evaluate("(rel) => Alpine.$data(document.body).selectedWorkspaceItem?.rel_path === rel && Alpine.$data(document.body).workspaceFileDetail?.rel_path === rel", rel):
                    return True
            return False

        cells = lambda pg: pg.evaluate("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).map(c => ({id: c.id, source: c.source, ai: c.ai ? {provider: c.ai.provider, model: c.ai.model} : null, outputs: (c.outputs || []).length, ec: c.execution_count}))")
        saved = lambda pg: [c.get("source") for c in pg.request.get(f"{BASE}/api/workspace/file?path={NB}").json().get("cells", [])]
        cellbox = lambda pg, i: pg.locator(f"[data-nb-cell='{i}']")

        def ask_ai(pg, i, text):
            cellbox(pg, i).locator("[data-testid=nb-ai-ask]").click()
            pg.locator("[data-testid=nb-ai-box]").wait_for(state="visible", timeout=10000)
            pg.wait_for_function("() => !!document.querySelector('[data-testid=nb-ai-provider] option')", timeout=30000)
            pg.fill("[data-testid=nb-ai-request]", text)
            pg.locator("[data-testid=nb-ai-write]").click()

        def idle(pg):
            pg.wait_for_function("() => !Alpine.$data(document.body).nbAi.busy", timeout=60000)

        print("admin: Ask AI")
        page, errs, csp = session("admin", "adminpassword123")
        check("the notebook opens", open_nb(page, NB, 2))
        ask_ai(page, 1, "print a plus two")
        idle(page)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).length === 3", timeout=20000)
        cs = cells(page)
        check("a NEW cell right below cell 1 holds the model's code", [c["source"] for c in cs] == ["a = 40", "print(a + 2)", "1/0"], cs)
        check("...it did not run (no output, no execution count)", cs[1]["outputs"] == 0 and not cs[1]["ec"], cs[1])
        check("...it is marked AI-written", cellbox(page, 2).locator("[data-testid=nb-ai-mark]").is_visible())
        note = cellbox(page, 2).locator("[data-testid=nb-ai-note]")
        check("...with the explanation and the model", note.is_visible() and "Prints a plus two." in note.inner_text() and "small-model" in note.inner_text(),
              note.inner_text() if note.count() else "")
        check("...and it is saved", saved(page) == ["a = 40", "print(a + 2)", "1/0"], saved(page))
        sent = in_studio("print(open('/tmp/fake_posts.log').read().splitlines()[-1])").stdout
        check("the model got the earlier cell and the request", "a = 40" in sent and "print a plus two" in sent, sent[-300:])
        page.screenshot(path=f"{ART}/nb_ai_written.png")

        print("admin: the mark after a reload and after an edit")
        page.reload(); page.wait_for_function("() => Alpine.$data(document.body).isAuthenticated", timeout=60000)
        open_nb(page, NB, 3)
        check("after a reload the mark is still there", cellbox(page, 2).locator("[data-testid=nb-ai-mark]").is_visible(), cells(page))
        mon = cellbox(page, 2).locator("[data-testid=nb-cell-monaco]")
        mon.click(); page.keyboard.press("End"); page.keyboard.type("  # mine")
        page.wait_for_timeout(300)
        check("follow-up 9: the badge goes on the first change, before leaving the cell", not cellbox(page, 2).locator("[data-testid=nb-ai-mark]").is_visible())
        cellbox(page, 1).locator("[data-testid=nb-cell-monaco]").click()       # leave the cell
        page.wait_for_function("() => !(Alpine.$data(document.body).workspaceFileDetail?.cells || [])[1]?.ai", timeout=10000)
        check("typing in it and leaving the cell removes the mark", not cellbox(page, 2).locator("[data-testid=nb-ai-mark]").is_visible())
        page.wait_for_timeout(800)
        r = page.request.get(f"{BASE}/api/workspace/file?path={NB}").json()
        check("...on the server too", (r.get("cells") or [{}, {}])[1].get("ai") is None, r.get("cells"))

        print("admin: Fix with AI")
        answer(json.dumps({"code": "1/1", "explanation": "Divides by one."}))
        cellbox(page, 3).locator("[data-testid=nb-cell-monaco]").click()
        page.keyboard.press("Control+Enter")
        page.locator("[data-nb-cell='3'] [data-testid=nb-error-output]").wait_for(state="visible", timeout=60000)
        fix = cellbox(page, 3).locator("[data-testid=nb-ai-fix]")
        check("a failed cell offers Fix with AI", fix.is_visible())
        fix.click(); idle(page)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || [])[2]?.source === '1/1'", timeout=20000)
        ed3 = lambda expr: page.evaluate(f"() => {{ const b = document.querySelector(\"[data-testid=nb-cell-monaco][data-cell='3']\"); const e = b && b.__dkwEditor; return e ? {expr} : null; }}")
        check("the cell's text is the model's fix", ed3("e.getValue()") == "1/1", ed3("e.getValue()"))
        check("...and it is not saved until the user leaves the cell or runs it (final review I4)", saved(page)[2] == "1/0", saved(page))
        sent = in_studio("print(open('/tmp/fake_posts.log').read().splitlines()[-1])").stdout
        check("...the model got the error", "ZeroDivisionError" in sent, sent[-300:])
        check("...nothing ran (the old error is still shown, no new output)", cells(page)[2]["outputs"] == 1, cells(page)[2])
        cellbox(page, 3).locator("[data-testid=nb-cell-monaco]").click()
        page.keyboard.press("Control+z")
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || [])[2]?.source === '1/0'", timeout=10000)
        check("one Ctrl+Z restores the user's code", ed3("e.getValue()") == "1/0", ed3("e.getValue()"))

        print("admin: a cell added while the model answers")
        answer(json.dumps({"code": "late = 1"}), delay=3)
        ask_ai(page, 1, "slow one")
        page.locator("[data-testid=nb-ai-box]").wait_for(state="visible")
        page.evaluate("() => Alpine.$data(document.body).addNotebookCell(0, 'markdown')")     # a cell above everything: cell 1 is now cell 2
        idle(page)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).some(c => c.source === 'late = 1')", timeout=20000)
        srcs = [c["source"] for c in cells(page)]
        check("the answer lands below the cell it was asked on, wherever that is now", srcs.index("late = 1") == srcs.index("a = 40") + 1, srcs)

        print("admin: an answer without code")
        answer("I would rather not.")
        n = len(cells(page))
        ask_ai(page, 2, "anything")
        idle(page)
        err = page.locator("[data-testid=nb-ai-error]")
        check("the box says the model did not return code", err.is_visible() and "the model did not return code" in err.inner_text(), err.inner_text() if err.count() else "")
        check("...and no cell was added", len(cells(page)) == n, len(cells(page)))
        page.locator("[data-testid=nb-ai-cancel]").click()

        print("follow-ups 1, 5, 6")
        page.route("**/api/notebooks/assistant", lambda route: route.fulfill(status=404, content_type="application/json", body='{"detail": "Not Found"}'))
        ask_ai(page, 1, "old studio")
        idle(page)
        err = page.locator("[data-testid=nb-ai-error]")
        check("follow-up 1: a studio without the assistant says so (reload / restart), not a bare 'Not Found'",
              err.is_visible() and "reload" in err.inner_text().lower() and err.inner_text().strip() != "Not Found", err.inner_text() if err.count() else "")
        page.unroute("**/api/notebooks/assistant")
        page.locator("[data-testid=nb-ai-cancel]").click()
        answer(json.dumps({"code": "after_delete = 1"}), delay=3)
        page.evaluate("() => { window.__toasts = []; const d = Alpine.$data(document.body); const orig = d.showToast.bind(d); d.showToast = (m, t) => { window.__toasts.push(String(m)); return orig(m, t); }; }")
        last = len(cells(page))
        ask_ai(page, last, "on a cell that goes away")
        page.evaluate("(i) => { window.confirm = () => true; return Alpine.$data(document.body).deleteNotebookCell(i); }", last)
        idle(page)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).some(c => c.source === 'after_delete = 1')", timeout=20000)
        toasts = page.evaluate("() => window.__toasts")
        check("follow-up 6: the cell asked on was deleted meanwhile: the new cell is at the end and the user is told",
              cells(page)[-1]["source"] == "after_delete = 1" and any("end" in t and "deleted" in t for t in toasts), (cells(page)[-1], toasts))
        answer(json.dumps({"code": "refetched = 1"}))
        page.evaluate("""() => { const d = Alpine.$data(document.body); const orig = d.addNotebookCell.bind(d);
            d.addNotebookCell = async (after, type) => { const i = await orig(after, type); d.addNotebookCell = orig;
              d.workspaceFileDetail.cells = d.workspaceFileDetail.cells.filter(c => c.index !== i); return i; }; }""")
        empty_before = saved(page).count("")          # the Markdown cell added above everything earlier is empty
        ask_ai(page, 1, "the list changes under the add")
        idle(page)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).some(c => c.source === 'refetched = 1')", timeout=20000)
        page.wait_for_timeout(800)
        check("follow-up 5: the answer still lands when the list changed under the add, and no empty cell is left",
              saved(page).count("") == empty_before and "refetched = 1" in saved(page),
              saved(page))

        print("admin: + AI cell at the end")
        answer(json.dumps({"code": "end = 1"}))
        page.locator("[data-testid=nb-ai-add]").click()
        page.locator("[data-testid=nb-ai-box]").wait_for(state="visible", timeout=10000)
        page.fill("[data-testid=nb-ai-request]", "at the end")
        page.locator("[data-testid=nb-ai-write]").click(); idle(page)
        page.wait_for_function("() => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).slice(-1)[0]?.source === 'end = 1'", timeout=20000)
        check("+ AI cell adds the cell at the end", cells(page)[-1]["source"] == "end = 1")
        check("no JavaScript errors (admin)", not errs, errs)
        check("no CSP violations (admin)", not csp, csp)

        print("admin: Monaco blocked")
        page2, errs2, _ = session("admin", "adminpassword123", block_monaco=True)
        open_nb(page2, NB, 3)
        page2.wait_for_function("() => Alpine.$data(document.body).nbMonaco === false", timeout=60000)
        answer(json.dumps({"code": "plain = 1"}))
        n = len(cells(page2))
        ask_ai(page2, 1, "plain text area")
        idle(page2)
        page2.wait_for_function("(n) => (Alpine.$data(document.body).workspaceFileDetail?.cells || []).length === n + 1", arg=n, timeout=20000)
        check("with the plain text areas Ask AI still adds the cell", any(c["source"] == "plain = 1" for c in cells(page2)), cells(page2))
        check("no JavaScript errors (no Monaco)", not errs2, errs2)

        print("the model list belongs to the session (final review I3)")
        page.evaluate("() => Alpine.$data(document.body).logout()")
        page.wait_for_function("() => !Alpine.$data(document.body).isAuthenticated", timeout=30000)
        page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
        page.fill("input[x-ref=loginUsernameInput]", "uma"); page.fill("input[type=password]:visible", "userpass1234"); page.keyboard.press("Enter")
        page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && d.currentUser?.username === 'uma'; }", timeout=60000)
        st = page.evaluate("() => { const d = Alpine.$data(document.body); return {loaded: d.nbAiProvidersLoaded, choice: d.nbAi.choice, n: d.nbAiProviders.length}; }")
        check("after another user signs in, the admin's model list and choice are gone", st == {"loaded": False, "choice": "", "n": 0}, st)

        print("plain user without a notebook route")
        upage, uerrs, _ = session("uma", "userpass1234")
        upage.evaluate("() => { Alpine.$data(document.body).currentView = 'workspace'; }")
        upage.wait_for_function("() => Alpine.$data(document.body).notebookExecutionAllowed === false", timeout=30000)
        r = upage.request.post(f"{BASE}/api/workspace/item", data=json.dumps({"target_dir": "Users/uma", "name": "u.ipynb", "type": "notebook"}),
                               headers={"Content-Type": "application/json"})
        opened = open_nb(upage, "Users/uma/u.ipynb", 1)
        check("the plain user's notebook opens", opened, r.text()[:200])
        check("...without Ask AI, + AI cell or Fix with AI", upage.locator("[data-testid=nb-ai-ask]").count() == 0 or not upage.locator("[data-testid=nb-ai-ask]").first.is_visible())
        check("...(+ AI cell hidden)", upage.locator("[data-testid=nb-ai-add]").count() == 0 or not upage.locator("[data-testid=nb-ai-add]").first.is_visible())
        check("no JavaScript errors (plain user)", not uerrs, uerrs)
        b.close()
finally:
    if FAIL or sys.exc_info()[0] is not None:
        print("--- the studio's log (last 60 lines) ---")
        lg = sh("docker", "logs", "--tail", "60", "naui")
        print((lg.stdout + lg.stderr)[-8000:])
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "naui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
