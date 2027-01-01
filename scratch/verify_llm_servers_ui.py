#!/usr/bin/env python3
"""The model catalogue in the browser (docs/superpowers/specs/2027-01-01-model-catalogue-design.md): the admin's LLM servers card lists
a Lemonade server (machine "ai") and an LM Studio server (machine "ws") with what each offers and what is loaded, never an address; the
admin ticks google/gemma-4-12b on LM Studio and saves, a reload shows it ticked; the power user's copilot picker lists the ticked models
by alias (LEM_Qwen with the loaded mark, LEM_B, LM_google/gemma-4-12b) and not the unticked ones; while a slow LEM_Qwen call runs,
asking with LEM_B shows the busy warning naming the free LM Studio model. Zero page errors.
The fake servers (scratch/_fake_llm_servers.py) run inside the studio container on 127.0.0.1:8893 and 8894.
Playwright, host /usr/bin/python3; throwaway studio `lsui` on 8167 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_llm_servers_ui.py"""
import json, os, subprocess, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow

SETUP = """
from web import auth, llm_settings
auth.create_user('pat', 'patpass12345', 'Pat', role='power_user')
c = auth.get_db_connection(); c.execute('UPDATE users SET must_change_password = 0'); c.commit()
M = lambda i, t=True: {'id': i, 'kind': 'chat', 'ticked': t}
llm_settings.save_llm_config({'llm_servers': [
    {'name': 'Lemonade', 'type': 'lemonade', 'address': 'http://127.0.0.1:8893/api/v1', 'machine': 'ai', 'models': [M('Qwen'), M('B'), M('C', False)]},
    {'name': 'LM Studio', 'type': 'lmstudio', 'address': 'http://127.0.0.1:8894/v1', 'machine': 'ws', 'models': []}],
    'default_model': 'LEM_Qwen'})
"""
BASE, STUDIO = _ui_studio.self_started("lsui", 8167, SETUP, env={"OLLAMA_HOST": "http://127.0.0.1:9", "LMSTUDIO_HOST": "http://127.0.0.1:9"})
HERE = os.path.dirname(os.path.abspath(__file__))
subprocess.run(["docker", "cp", os.path.join(HERE, "_fake_llm_servers.py"), "lsui:/tmp/fake_llm.py"], check=True, capture_output=True)
subprocess.run(["docker", "exec", "-d", "-e", "FAKE_DELAY=6", "lsui", "python", "/tmp/fake_llm.py", "lemonade", "8893",
                json.dumps([["Qwen", "chat"], ["B", "chat"], ["C", "chat"]]), "Qwen"], check=True, capture_output=True)
subprocess.run(["docker", "exec", "-d", "lsui", "python", "/tmp/fake_llm.py", "lmstudio", "8894",
                json.dumps([["google/gemma-4-12b", "chat"], ["other/model", "chat"]])], check=True, capture_output=True)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"
GEMMA = '[data-testid="llm-model-LM_google/gemma-4-12b"]'


def session(b, user, pw):
    ctx = b.new_context(viewport={"width": 1500, "height": 1000})
    ctx.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": pw})
    page = _ui_slow.apply(ctx.new_page()); errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => {J}.currentUser?.username === '{user}'", timeout=30000)
    return page, errs


def open_card(page):
    page.evaluate(f"() => {{ {J}.showSettingsModal = true; {J}.settingsTab = 'llm'; {J}.loadLlmConfig(); }}")
    page.wait_for_selector("[data-testid=llm-server-lm_studio]:visible", timeout=30000)
    page.wait_for_selector(f"{GEMMA}", state="attached", timeout=30000)


with sync_playwright() as p:
    b = p.chromium.launch()
    print("the admin's LLM servers card")
    admin, aerr = session(b, "admin", "adminpassword123")
    want = admin.evaluate("async () => (await (await fetch('/api/status')).json()).duckdb_version")
    admin.wait_for_function(f"() => {J}.status?.duckdb_version", timeout=20000)
    head = admin.locator("[data-testid=header-duckdb-version]").inner_text() if admin.locator("[data-testid=header-duckdb-version]").count() else ""
    check("the header names the DuckDB version the studio runs (it said 1.5.5 on 2.0.1)", want and head == f"(DuckDB {want})", (head, want))
    open_card(admin)
    lem = admin.locator("[data-testid=llm-server-lemonade]")
    check("both servers are listed with their models by alias", lem.locator('[data-testid="llm-model-LEM_Qwen"]').count() == 1
          and admin.locator(GEMMA).count() == 1 and admin.locator('[data-testid="llm-model-LM_other/model"]').count() == 1)
    check("...what is loaded is marked", lem.locator('[data-testid="llm-model-LEM_Qwen"] [data-testid=llm-model-loaded]').is_visible()
          and not lem.locator('[data-testid="llm-model-LEM_B"] [data-testid=llm-model-loaded]').is_visible())
    check("...the ticks from the settings are shown", lem.locator('[data-testid="llm-model-LEM_B"] [data-testid=llm-model-tick]').is_checked()
          and not lem.locator('[data-testid="llm-model-LEM_C"] [data-testid=llm-model-tick]').is_checked())
    check("...each server shows its address", admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-address]").input_value() == "http://127.0.0.1:8894/v1",
          admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-address]").input_value())
    check("...and its own type (the field used to show its first option, Lemonade, for every server)",
          admin.evaluate("() => document.querySelector('[data-testid=llm-server-lm_studio] [data-testid=llm-server-type]').selectedOptions[0]?.textContent") == "LM Studio",
          admin.evaluate("() => document.querySelector('[data-testid=llm-server-lm_studio] [data-testid=llm-server-type]').selectedOptions[0]?.textContent"))
    check("...and the type of a saved server can be changed", admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-type]").is_enabled())
    admin.locator(f"{GEMMA} [data-testid=llm-model-tick]").check()
    admin.locator("[data-testid=llm-fallback-model]").select_option("LM_google/gemma-4-12b")
    admin.locator("[data-testid=llm-servers-save]").click()
    admin.wait_for_function(f"() => {J}.llmSrv.message && !{J}.llmSrv.saving", timeout=20000)
    check("saving says so", admin.evaluate(f"{J}.llmSrv.message") == "Saved.", admin.evaluate(f"{J}.llmSrv.message"))
    admin.reload(); _ui_slow.open_studio(admin, BASE)
    admin.wait_for_function(f"() => {J}.currentUser?.username === 'admin'", timeout=30000)
    open_card(admin)
    check("...and after a reload the new tick is still there", admin.locator(f"{GEMMA} [data-testid=llm-model-tick]").is_checked())
    check("...with the fallback model", admin.locator("[data-testid=llm-fallback-model]").input_value() == "LM_google/gemma-4-12b")
    # hand test N86: changes saved with the window's own Save Settings button were lost (it saved only the cloud keys)
    admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-machine]").fill("ws2")
    admin.get_by_role("button", name="Save Settings").click()
    admin.wait_for_function(f"() => !{J}.showSettingsModal", timeout=20000)
    open_card(admin)
    check("the window's Save Settings button saves the servers card too", admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-machine]").input_value() == "ws2",
          admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-machine]").input_value())
    admin.locator("[data-testid=llm-server-lm_studio] [data-testid=llm-server-machine]").fill("ws")
    admin.locator("[data-testid=llm-servers-save]").click()
    admin.wait_for_function(f"() => {J}.llmSrv.message === 'Saved.'", timeout=20000)

    print("the power user's copilot")
    pat, perr = session(b, "pat", "patpass12345")
    pat.evaluate(f"() => {{ {J}.currentView = 'sql'; }}")
    pat.wait_for_function("() => window.monaco && window._monacoEditor", timeout=60000)
    pat.evaluate(f"async () => {{ await {J}.fetchCopilotProviders(); {J}.openCopilot(); }}")
    pat.wait_for_selector("input[x-ref=copilotInput]", state="visible", timeout=15000)
    names = pat.eval_on_selector_all("[data-testid=copilot-model-name]", "els => els.map(e => e.textContent.trim())")
    check("the picker lists the ticked models by alias", {"LEM_Qwen", "LEM_B", "LM_google/gemma-4-12b"} <= set(names), names)
    check("...and no address reaches the power user's page", "127.0.0.1:889" not in pat.content())
    check("...and not the unticked ones", "LEM_C" not in names and "LM_other/model" not in names, names)
    marks = pat.evaluate("() => [...document.querySelectorAll('[data-testid=copilot-model-name]')].filter(e => e.parentElement.querySelector('[data-testid=copilot-model-loaded]')?.style.display !== 'none').map(e => e.textContent.trim())")
    check("...LEM_Qwen carries the loaded mark", "LEM_Qwen" in marks and "LEM_B" not in marks, marks)
    pat.evaluate("""() => { window.__slow = fetch('/api/sql/copilot/generate', {method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({prompt: 'one', model: 'LEM_Qwen'})}).then(r => r.json()); }""")
    pat.wait_for_timeout(1500)
    pat.evaluate(f"() => {{ {J}.copilotProvider = 'lemonade'; {J}.copilotModel = 'LEM_B'; }}")
    pat.fill("input[x-ref=copilotInput]", "count the rows")
    pat.keyboard.press("Enter")
    pat.wait_for_function(f"() => !{J}.isCopilotGenerating && ({J}.copilotResult || {J}.copilotError)", timeout=60000)
    err = pat.evaluate(f"{J}.copilotError") or ""
    check("asking with LEM_B meanwhile shows the busy warning, naming the free model",
          err == "The ai machine is busy answering with LEM_Qwen; LEM_B would have to be loaded there first. Try again in a few minutes, or use LM_google/gemma-4-12b, which is free.", err)
    check("...in the copilot panel", "busy answering with LEM_Qwen" in (pat.locator("span[x-text=copilotError]").inner_text() or ""))
    slow = pat.evaluate("async () => await window.__slow")
    check("the slow call itself answers", slow.get("success") is True and slow.get("model") == "LEM_Qwen", slow)
    check("zero page errors", not aerr and not perr, aerr + perr)
    b.close()

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}"))
sys.exit(1 if FAIL else 0)
