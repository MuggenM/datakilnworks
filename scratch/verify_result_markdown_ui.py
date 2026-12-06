#!/usr/bin/env python3
"""A long text in the SQL result grid (an ai_query answer, which is Markdown) opens in a viewer: rendered Markdown, the raw
text, Download .md and Save to workspace (hand test N1 follow-up). Playwright, host /usr/bin/python3; throwaway studio `rmui`
on port 8135, no LLM needed (the query returns a Markdown literal). The answer is untrusted text: raw HTML, an Alpine
attribute, a javascript: link and an image must not become live in the preview. ARTIFACT_DIR receives screenshots."""
import os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8135"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
def in_studio(code):
    return sh("docker", "exec", "rmui", "python", "-c", code)
def read_file(rel):
    r = in_studio(f"print(open('/workspace/notebooks/{rel}', encoding='utf-8').read(), end='')")
    return r.stdout if r.returncode == 0 else None

MD = ("# Title\n\n**bold** and a list:\n\n- one\n- two\n\n"
      "<img src=x onerror=\"window.__x=1\"> <b x-init=\"window.__y=1\">b</b> "
      "[js](javascript:window.__z=1) ![pic](https://example.com/p.png) [ok](https://example.com/)\n")
SQL = "SELECT " + "'" + MD.replace("'", "''").replace("\n", "' || chr(10) || '") + "' AS answer, 1 AS n, 'short' AS s"

sh("docker", "rm", "-f", "rmui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "rmui", "-p", "127.0.0.1:8135:8891",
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
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1000}, accept_downloads=True)
        page = _ui_slow.apply(ctx.new_page()); errors = []; csp = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: csp.append(m.text) if "Content Security Policy" in m.text else None)
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        page.goto(BASE)
        page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
        page.fill("input[x-ref=loginUsernameInput]", "admin"); page.fill("input[type=password]:visible", "adminpassword123"); page.keyboard.press("Enter")
        page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)
        page.evaluate("() => { Alpine.$data(document.body).currentView = 'sql'; }")
        page.wait_for_function("() => window.monaco && window._monacoEditor", timeout=60000)
        page.evaluate("(q) => { window._monacoEditor.setValue(q); const d = Alpine.$data(document.body); d.runQuery(); }", SQL)
        page.wait_for_function("() => (Alpine.$data(document.body).queryResult?.columns || []).some(c => c.name === 'answer')", timeout=60000)
        page.wait_for_timeout(500)

        print("the grid")
        opens = page.locator(".sql-results-grid [data-testid=cell-open]")
        check("only the long cell has an open button", opens.count() == 1, opens.count())
        opens.first.click()
        dlg = page.locator("[data-testid=cell-view]")
        dlg.wait_for(state="visible", timeout=10000)

        print("the preview")
        prev = dlg.locator("[data-testid=cell-preview]")
        check("the Markdown is rendered (heading, bold, list)", prev.locator("h1").inner_text().strip() == "Title"
              and prev.locator("strong").count() >= 1 and prev.locator("li").count() == 2, prev.inner_html()[:400])
        page.wait_for_timeout(500)
        check("raw HTML is shown as text, not run", prev.locator("img").count() == 0 and prev.locator("b").count() == 0
              and "onerror" in prev.inner_text(), prev.inner_html()[:600])
        check("...no Alpine attribute ran", page.evaluate("() => window.__x === undefined && window.__y === undefined"))
        check("an image is not loaded", "pic" in prev.inner_text() and prev.locator("img").count() == 0)
        hrefs = prev.locator("a").evaluate_all("as => as.map(a => [a.getAttribute('href'), a.getAttribute('rel') || ''])")
        check("a javascript: link is not a link", all(not (h or "").lower().startswith("javascript") for h, _ in hrefs), hrefs)
        check("...an https link is, opened safely", any(h == "https://example.com/" and "noopener" in r for h, r in hrefs), hrefs)
        prev.get_by_text("js", exact=True).first.click() if prev.get_by_text("js", exact=True).count() else None
        check("...and clicking its text runs nothing", page.evaluate("() => window.__z === undefined"))
        page.screenshot(path=f"{ART}/result_markdown_preview.png")

        print("raw, download")
        dlg.locator("[data-testid=cell-tab-raw]").click()
        check("Raw shows the exact text", dlg.locator("[data-testid=cell-raw]").inner_text() == MD, repr(dlg.locator("[data-testid=cell-raw]").inner_text()[:200]))
        name = dlg.locator("[data-testid=cell-name]")
        check("the file name is suggested from the column", name.input_value().startswith("answer") and name.input_value().endswith(".md"), name.input_value())
        name.fill("my answer")
        with page.expect_download(timeout=15000) as dl:
            dlg.locator("[data-testid=cell-download]").click()
        d = dl.value
        out = os.path.join(ART, "downloaded.md"); d.save_as(out)
        check("Download .md gives the exact text", d.suggested_filename == "my answer.md" and open(out, encoding="utf-8").read() == MD,
              (d.suggested_filename, open(out, encoding="utf-8").read()[:100]))

        print("save to workspace")
        dlg.locator("[data-testid=cell-save]").click()
        try:
            page.wait_for_selector("text=/Saved to your workspace/", timeout=15000); saved = True
        except Exception:
            saved = False
        check("Save to workspace says so", saved)
        check("...and the file has the exact text", read_file("Users/admin/my answer.md") == MD, repr(read_file("Users/admin/my answer.md")))
        dlg.locator("[data-testid=cell-save]").click()
        try:
            page.wait_for_selector("text=/already exists/", timeout=15000); refused = True
        except Exception:
            refused = False
        check("the same name again is refused with a message", refused)
        check("...and the file is unchanged", read_file("Users/admin/my answer.md") == MD)
        dlg.locator("[data-testid=cell-open-file]").click()
        page.wait_for_function("() => Alpine.$data(document.body).workspaceFileDetail?.rel_path === 'Users/admin/my answer.md'", timeout=20000)
        check("Open shows the file in the workspace", data("d.currentView") == "workspace" and not dlg.is_visible())
        check("no JavaScript errors", not errors, errors)
        check("no CSP violations", not csp, csp[:5])
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "rmui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
