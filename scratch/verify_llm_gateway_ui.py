#!/usr/bin/env python3
"""The LLM gateway in the browser (docs/superpowers/specs/2027-01-01-llm-gateway-design.md): an admin sets the power user's calls per
minute to 1 in Platform Settings > AI > Limits per role (saved, shown again after a reload); the power user asks the copilot twice
(the local server, a fake OpenAI-compatible one inside the container): the second answer is the rate message; My AI usage (user menu)
shows their two calls (one refused) and today's tokens; the admin's AI usage card lists the power user. Zero page errors.
Playwright, host /usr/bin/python3; throwaway studio `lgui` on 8166 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_llm_gateway_ui.py"""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
FAKE = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        content = json.dumps({"sql": "SELECT 1 AS n", "explanation": "One."})
        out = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}], "usage": {"prompt_tokens": 40, "completion_tokens": 9}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
ThreadingHTTPServer(("127.0.0.1", 8897), H).serve_forever()
'''
SETUP = """
from web import auth, llm_settings
auth.create_user('pat', 'patpass12345', 'Pat', role='power_user')
c = auth.get_db_connection(); c.execute('UPDATE users SET must_change_password = 0'); c.commit()
llm_settings.save_llm_config({'local_openai_base_url': 'http://127.0.0.1:8897/v1', 'ai_query_models': ['small-model']})
"""
BASE, STUDIO = _ui_studio.self_started("lgui", 8166, SETUP, env={"OLLAMA_HOST": "http://127.0.0.1:9", "LMSTUDIO_HOST": "http://127.0.0.1:9"})
subprocess.run(["docker", "exec", "-d", "lgui", "python", "-c", FAKE], capture_output=True)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"


def session(b, user, pw):
    ctx = b.new_context(viewport={"width": 1500, "height": 1000})
    ctx.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": pw})
    page = _ui_slow.apply(ctx.new_page()); errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => {J}.currentUser?.username === '{user}'", timeout=30000)
    return page, errs


with sync_playwright() as p:
    b = p.chromium.launch()
    print("the admin sets the limits")
    admin, aerr = session(b, "admin", "adminpassword123")
    admin.evaluate(f"() => {{ {J}.showSettingsModal = true; {J}.settingsTab = 'llm'; {J}.loadLlmConfig(); }}")
    admin.wait_for_selector("[data-testid=llm-limits]:visible", timeout=20000)
    row = admin.locator("[data-testid=llm-limit-power_user]")
    check("a row per role with calls per minute, tokens per day and providers", row.is_visible()
          and admin.locator("[data-testid=llm-limit-user] [data-testid=llm-provider-openai]").count() == 1)
    check("the plain user's cloud providers are off by default", not admin.locator("[data-testid=llm-limit-user] [data-testid=llm-provider-openai]").is_checked())
    row.locator("[data-testid=llm-calls-per-minute]").fill("1")
    admin.locator("[data-testid=llm-limits-save]").click()
    admin.wait_for_function(f"() => {J}.llmLim.msg", timeout=15000)
    check("saving says so", "Saved" in admin.evaluate(f"{J}.llmLim.msg"), admin.evaluate(f"{J}.llmLim.msg + {J}.llmLim.err"))
    admin.reload(); _ui_slow.open_studio(admin, BASE)
    admin.wait_for_function(f"() => {J}.currentUser?.username === 'admin'", timeout=30000)
    admin.evaluate(f"() => {{ {J}.showSettingsModal = true; {J}.settingsTab = 'llm'; {J}.loadLlmConfig(); }}")
    admin.wait_for_selector("[data-testid=llm-limits]:visible", timeout=20000)
    admin.wait_for_function(f"() => {J}.llmLim.limits", timeout=15000)
    check("...and shows it again after a reload", admin.locator("[data-testid=llm-limit-power_user] [data-testid=llm-calls-per-minute]").input_value() == "1")

    print("the power user hits the limit")
    pat, perr = session(b, "pat", "patpass12345")
    pat.evaluate(f"() => {{ {J}.currentView = 'sql'; }}")
    results = []
    for _ in range(2):
        results.append(pat.evaluate("""async () => { const r = await fetch('/api/sql/copilot/generate', {method: 'POST', headers: {'Content-Type': 'application/json'},
                       body: JSON.stringify({prompt: 'one', provider: 'local', model: 'small-model'})}); return await r.json(); }"""))
    check("the first copilot call answers", results[0].get("success") is True, results[0])
    check("the second is the rate message", results[1].get("success") is False and "You have reached 1 AI requests a minute" in str(results[1].get("error")), results[1])
    pat.evaluate(f"() => {{ {J}.copilotProvider = 'local'; {J}.copilotModel = 'small-model'; {J}.copilotPrompt = 'again'; }}")
    pat.evaluate(f"async () => {{ await {J}.generateCopilotSql(); }}")
    check("the copilot panel shows the rate message", "AI requests a minute" in str(pat.evaluate(f"{J}.copilotError")), pat.evaluate(f"{J}.copilotError"))
    pat.locator("button[\\@click='userMenuOpen = !userMenuOpen']").first.click()
    pat.locator("[data-testid=menu-llm-usage]").click()
    pat.wait_for_selector("[data-testid=llmu-table]:visible", timeout=15000)
    pat.wait_for_function(f"() => !{J}.llmu.loading", timeout=15000)
    t = pat.locator("[data-testid=llmu-table]").inner_text()
    check("My AI usage lists the copilot calls and the refused ones", "copilot" in t and "small-model" in t, t)
    tot = pat.evaluate(f"{J}.llmu.totals")
    check("...1 call answered, 2 refused, 49 tokens", tot.get("calls") == 1 and tot.get("refused") == 2 and tot.get("tokens_in", 0) + tot.get("tokens_out", 0) == 49, tot)
    check("...today's tokens against the daily limit", "49" in pat.locator("[data-testid=llmu-today]").inner_text()
          and "2,000,000" in pat.locator("[data-testid=llmu-today]").inner_text(), pat.locator("[data-testid=llmu-today]").inner_text())

    print("the admin's usage card")
    admin.evaluate(f"async () => {{ await {J}.loadLlmUsageAdmin(); }}")
    u = admin.locator("[data-testid=llm-usage-admin]").inner_text()
    check("the admin card lists the power user", "pat" in u and "copilot" in u, u)
    check("no page errors", not aerr and not perr, (aerr + perr)[:3])
    b.close()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
