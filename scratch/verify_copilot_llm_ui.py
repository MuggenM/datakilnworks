#!/usr/bin/env python3
"""The SQL copilot in the browser (hand test J2): with only the ai_query server set up, an admin picks one of its allowed models
and gets that model's SQL; a plain user is told no LLM is set up and gets no query. Playwright, host /usr/bin/python3;
throwaway studio `cpui` on port 8136 with a fake OpenAI-compatible server started inside the container (127.0.0.1:8899).
ARTIFACT_DIR receives screenshots."""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8136"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
def in_studio(code):
    return sh("docker", "exec", "cpui", "python", "-c", code)

FAKE = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        open("/tmp/fake_llm_models.log", "a").write(body.get("model", "") + "\n")
        content = json.dumps({"sql": "SELECT count(*) AS n FROM warehouse.dbo.orders", "explanation": "Counts the orders (" + body.get("model", "") + ")."})
        out = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
ThreadingHTTPServer(("127.0.0.1", 8899), H).serve_forever()
'''

sh("docker", "rm", "-f", "cpui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "cpui", "-p", "127.0.0.1:8136:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "OLLAMA_HOST=http://127.0.0.1:9", "-e", "LMSTUDIO_HOST=http://127.0.0.1:9",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    sh("docker", "exec", "-d", "cpui", "python", "-c", FAKE)
    r = in_studio("import sys;sys.path.insert(0,'/workspace');from web import auth, llm_settings;c=auth.get_db_connection();"
                  "auth.create_user('uma','userpass1234','Uma',role='user');c.execute('UPDATE users SET must_change_password=0');c.commit();"
                  "llm_settings.save_llm_config({'local_openai_base_url':'http://127.0.0.1:8899/v1','ai_query_models':['small-model','big-model']})")
    check("admin, a plain user and the ai_query server are ready", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch()

        def session(user, pw):
            ctx = b.new_context(viewport={"width": 1500, "height": 1000}); page = _ui_slow.apply(ctx.new_page()); errs = []
            page.on("pageerror", lambda e: errs.append(str(e)))
            page.goto(BASE)
            page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            page.fill("input[x-ref=loginUsernameInput]", user); page.fill("input[type=password]:visible", pw); page.keyboard.press("Enter")
            page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)
            page.evaluate("() => { Alpine.$data(document.body).currentView = 'sql'; }")
            page.wait_for_function("() => window.monaco && window._monacoEditor", timeout=60000)
            page.wait_for_timeout(1000)
            page.evaluate("() => Alpine.$data(document.body).openCopilot()")
            page.wait_for_selector("input[x-ref=copilotInput]", state="visible", timeout=10000)
            return page, errs

        def ask(page):
            page.fill("input[x-ref=copilotInput]", "count the rows of the table orders")
            page.keyboard.press("Enter")
            page.wait_for_function("() => { const d = Alpine.$data(document.body); return !d.isCopilotGenerating && (d.copilotResult || d.copilotError); }", timeout=60000)
            return page.evaluate("() => { const d = Alpine.$data(document.body); return { r: d.copilotResult, e: d.copilotError }; }")

        print("admin")
        page, errs = session("admin", "adminpassword123")
        # The providers come from a background load after sign-in (it probes for local LLM servers first): on a slow
        # runner the menu was opened before they arrived and read "No LLM is set up" (CI run 47995343946).
        page.wait_for_function("() => Alpine.$data(document.body).copilotProviders.some(p => p.id === 'local_server')", timeout=30000)
        page.locator("[data-testid=copilot-model-menu]").click()
        page.locator("[data-testid=copilot-model-menu] + div").wait_for(state="visible", timeout=10000)
        models = page.locator("[data-testid=copilot-model]")
        names = page.locator("[data-testid=copilot-model-name]").all_inner_texts()
        # (on a developer machine a real Ollama / LM Studio may be listed after them)
        check("the model menu lists the ai_query server's allowed models first, by alias (web/llm_catalogue.py)", names[:2] == ["OAI_small-model", "OAI_big-model"], names)
        menu_text = page.locator("[data-testid=copilot-model-menu] + div").inner_text()
        check("...under the local server's name", "Local server" in menu_text, menu_text[:300])
        models.nth(1).click()
        out = ask(page)
        check("the copilot answers with the chosen model's SQL", (out["r"] or {}).get("sql") == "SELECT count(*) AS n FROM warehouse.dbo.orders"
              and (out["r"] or {}).get("model") == "OAI_big-model", out)
        check("...which the fake server really got", in_studio("print(open('/tmp/fake_llm_models.log').read().split())").stdout.strip() == "['big-model']",
              in_studio("print(open('/tmp/fake_llm_models.log').read())").stdout)
        page.screenshot(path=f"{ART}/copilot_local_llm.png")
        check("no JavaScript errors (admin)", not errs, errs)

        print("plain user")
        page, errs = session("uma", "userpass1234")
        page.locator("[data-testid=copilot-model-menu]").click()
        # Alpine shows the menu on its next update: reading the page text at once missed it on a slow runner (CI run 48007808405).
        page.locator("[data-testid=copilot-model-menu] + div").wait_for(state="visible", timeout=10000)
        names = page.locator("[data-testid=copilot-model-name]").all_inner_texts()
        check("the plain user is not offered the ai_query server", not any(n.endswith("small-model") or n.endswith("big-model") for n in names), names)
        if not names:
            check("...the menu says no LLM is set up", "No LLM is set up for the copilot" in page.inner_text("body"))
            page.locator("[data-testid=copilot-model-menu]").click()
            out = ask(page)
            check("asking gives the reason and no query", not out["r"] and "No LLM is set up" in (out["e"] or ""), out)
        else:
            print("  (skipped the no-LLM checks: this machine has its own Ollama / LM Studio)")
        check("no JavaScript errors (plain user)", not errs, errs)
        b.close()
finally:
    if FAIL or sys.exc_info()[0] is not None:   # the studio's side of a failure (a request the browser saw fail, for one)
        print("--- the studio's log (last 60 lines) ---")
        lg = sh("docker", "logs", "--tail", "60", "cpui")
        print((lg.stdout + lg.stderr)[-8000:])
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "cpui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
