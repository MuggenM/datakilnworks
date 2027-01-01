#!/usr/bin/env python3
"""Vector search in the browser (Playwright, /usr/bin/python3): an admin allows an embedding model in Platform Settings > AI and tests it,
creates a search index on a table's text column in its *Search index* tab and sees it become ready, runs vector_search in the SQL
editor and gets the closest rows with a score, and a plain user sees the index but cannot manage it. The text is readable in light and
dark mode, and the page throws no errors. Starts its own throwaway studio `vsui` on 8154 with a fake OpenAI-compatible embedding server
inside the container (scratch/_fake_embeddings.py on 127.0.0.1:8898; locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_vector_search_ui.py"""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow

HERE = os.path.dirname(os.path.abspath(__file__))
BASE, STUDIO = _ui_studio.self_started("vsui", 8154)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)

subprocess.run(["docker", "cp", f"{HERE}/_fake_embeddings.py", "vsui:/tmp/_fake_embeddings.py"], check=True, capture_output=True)
subprocess.run(["docker", "exec", "-d", "vsui", "python", "/tmp/_fake_embeddings.py", "8898"], check=True, capture_output=True)
time.sleep(1)
SETUP = """
from web import auth
auth.create_user("bob", "userpass1234", "Bob", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.dbo.tickets AS SELECT * FROM (VALUES "
    "(1, 'The parcel arrived a week late', 'EU'), (2, 'Great service, thank you', 'EU'), (3, 'I want a refund for the broken lamp', 'US'),"
    "(4, 'Courier lost my order', 'EU')) t(id, body, region)"})
api("POST", "/api/settings/llm", {"local_openai_base_url": "http://127.0.0.1:8898/v1"})
"""
r = STUDIO.py(_ui_studio._PRELUDE + SETUP)
check("the studio is prepared (users, table, model server)", r.returncode == 0, (r.stdout + r.stderr)[-600:])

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


def signed_in(b, user, password):
    ctx = b.new_context(viewport={"width": 1500, "height": 1000})
    page = _ui_slow.apply(ctx.new_page()); errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.on("console", lambda m: m.type == "error" and "Alpine" in m.text and errs.append(m.text))
    ctx.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)
    return page, errs


def open_tab(page):
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.selectTable('dbo', 'tickets', 'warehouse'); }")
    page.wait_for_function("() => (Alpine.$data(document.body).selectedTable?.columns || []).length", timeout=30000)
    page.click('[data-testid="tab-vector"]')
    page.wait_for_selector('[data-testid="vector-panel"]', state="visible", timeout=30000)


with sync_playwright() as p:
    b = p.chromium.launch()
    page, errs = signed_in(b, "admin", "adminpassword123")

    print("1. Platform Settings > AI: the embedding model")
    page.evaluate("() => { const d = Alpine.$data(document.body); d.openPlatformSettings ? d.openPlatformSettings('ai') : null; }")
    page.evaluate("async () => { const d = Alpine.$data(document.body); await d.loadLlmConfig?.(); }")
    has_field = page.evaluate("() => !!document.querySelector('[data-testid=embedding-test-model]')")
    check("the AI settings (the LLM servers card) can test an embedding model", has_field)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.embedTest.model = 'fake-embed'; await d.testEmbeddingModel(); }")
    msg = page.evaluate("() => Alpine.$data(document.body).embedTest")
    check("Test tries the typed model before saving and says how long its vectors are", msg.get("ok") and "numbers per text" in msg.get("message", ""), msg)
    # offer it: the LLM servers card (web/llm_catalogue.py) lists what the server has; tick it as an embedding model and save
    page.evaluate("() => { const d = Alpine.$data(document.body); d.showSettingsModal = true; d.settingsTab = 'llm'; }")
    row = '[data-testid="llm-model-OAI_fake-embed"]'
    page.wait_for_selector(row, state="attached", timeout=30000)
    page.select_option(f"{row} [data-testid=llm-model-kind]", "embedding")
    page.locator(f"{row} [data-testid=llm-model-tick]").check()
    page.click("[data-testid=llm-servers-save]")
    page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.llmSrv.message && !d.llmSrv.saving; }", timeout=20000)
    check("...and ticking it as an embedding model offers it", page.evaluate("Alpine.$data(document.body).llmSrv.message") == "Saved.",
          page.evaluate("Alpine.$data(document.body).llmSrv.message"))
    page.evaluate("() => { Alpine.$data(document.body).showSettingsModal = false; }")

    print("2. the Search index tab")
    open_tab(page)
    page.wait_for_selector('[data-testid="vector-none"]', state="visible", timeout=20000)
    check("no index yet", page.is_visible('[data-testid="vector-none"]'))
    opts = page.eval_on_selector_all('[data-testid="vector-column"] option', "els => els.map(e => e.value)")
    check("only text columns are offered", "body" in opts and "region" in opts and "id" not in opts, opts)
    page.select_option('[data-testid="vector-column"]', "body")
    page.select_option('[data-testid="vector-model"]', "OAI_fake-embed")      # offered by alias (web/llm_catalogue.py)
    page.click('[data-testid="vector-create"]')
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=vector-state]')].some(e => e.textContent.trim() === 'ready')", timeout=60000)
    check("the new index becomes ready by itself (the tab follows the build)", True)
    text = page.inner_text('[data-testid="vector-index"]')
    check("...with its column, model, text count and owner", "body" in text and "fake-embed" in text and "4 texts" in text and "owner admin" in text, text)
    page.screenshot(path=os.path.join(os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"), "vector_index_dark.png")) if os.path.isdir(os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots")) else None
    worst = min(page.evaluate(CONTRAST, '[data-testid="vector-panel"] .qc-text, [data-testid="vector-state"]') or [0])
    check("readable in dark mode (contrast >= 4.5)", worst >= 4.5, worst)
    page.evaluate("() => { document.documentElement.classList.add('light'); document.documentElement.classList.remove('dark'); }")
    worst = min(page.evaluate(CONTRAST, '[data-testid="vector-panel"] .qc-text, [data-testid="vector-state"]') or [0])
    check("readable in light mode (contrast >= 4.5)", worst >= 4.5, worst)
    page.evaluate("() => { document.documentElement.classList.remove('light'); document.documentElement.classList.add('dark'); }")

    print("3. vector_search in the SQL editor")
    res = page.evaluate("""async () => { const r = await fetch('/api/sql/execute', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({query: "SELECT id, score FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel', 2)"})}); return r.json(); }""")
    check("the editor's query answers the closest rows, best first", res.get("success") and [r["id"] for r in res["rows"]][:1] == [1], res)
    page.evaluate("() => { Alpine.$data(document.body).currentView = 'sql'; }")
    page.wait_for_function("() => window.monaco && window._monacoEditor", timeout=60000)
    page.evaluate("() => window._monacoEditor.setValue(\"SELECT id, body, score FROM vector_search('warehouse.dbo.tickets', 'body', 'lost order', 3)\")")
    page.evaluate("() => Alpine.$data(document.body).runQuery()")
    page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.queryResult && (d.queryResult.rows || []).length; }", timeout=60000)
    rows = page.evaluate("() => Alpine.$data(document.body).queryResult.rows")
    check("...and in the editor's grid, with a score column", rows and rows[0]["id"] == 4 and "score" in rows[0], rows)
    check("no page errors for the admin", not errs, errs)
    b2page, errs2 = signed_in(b, "bob", "userpass1234")

    print("4. a plain user")
    open_tab(b2page)
    b2page.wait_for_selector('[data-testid="vector-index"]', state="visible", timeout=20000)
    check("sees the index and its state", "ready" in b2page.inner_text('[data-testid="vector-index"]'))
    check("...but no Create, Rebuild or Delete", not b2page.is_visible('[data-testid="vector-create"]') and not b2page.is_visible('[data-testid="vector-rebuild"]')
          and not b2page.is_visible('[data-testid="vector-delete"]'))
    check("no page errors for the plain user", not errs2, errs2)

    print("5. Delete")
    page.evaluate("() => { Alpine.$data(document.body).currentView = 'catalog'; }")
    open_tab(page)
    page.once("dialog", lambda d: d.accept())
    page.click('[data-testid="vector-delete"]')
    page.wait_for_selector('[data-testid="vector-none"]', state="visible", timeout=20000)
    check("an admin deletes the index", page.is_visible('[data-testid="vector-none"]'))
    b.close()

print(f"\n{'ALL PASS' if not FAIL else f'{len(FAIL)} FAILED: {FAIL}'}")
sys.exit(1 if FAIL else 0)
