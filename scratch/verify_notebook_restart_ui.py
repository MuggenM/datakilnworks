#!/usr/bin/env python3
"""A notebook left open while the studio restarts keeps working (Playwright, host /usr/bin/python3; hand test after the Python 3.14
update: Shift+Enter did nothing in a page that stayed open across the update, a reload fixed it). Throwaway studio `nrui` on 8145.
Checks, in a middle cell and in the last one (where Shift+Enter also adds a cell: adding one used to replace the page's cells with the
server's copy, so the line just typed vanished, was then saved away and the output was lost): Shift+Enter runs the typed line, keeps it in
the cell and on disk and shows the output; then the same after `docker restart` of the studio under the open page (no reload).
NO_RESTART=1 skips the restart. On a failure it prints the page's notebook state, JS errors and failed requests.
UI_IMAGE picks the image (default localspark-lakehouse-notebook). Locally: DOCKER_NETWORK=datakilnworks_default."""
import json, os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8145"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
NB = "Users/admin/restart_test.ipynb"
NAME = "nrui"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:600]}" if d and not c else ""), flush=True)
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
in_studio = lambda code: sh("docker", "exec", NAME, "python", "-c", code)
WRITE_NB = """
import json, os
p = '/workspace/notebooks/""" + NB + """'
os.makedirs(os.path.dirname(p), exist_ok=True)
cell = lambda t, s: {"cell_type": t, "metadata": {}, "source": s, **({"outputs": [], "execution_count": None} if t == "code" else {})}
json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"}},
           "cells": [cell("markdown", "# Restart"), cell("code", "print('first', 1 + 1)"), cell("code", "print('second', 2 + 2)")]}, open(p, "w"))
"""

def healthy(timeout=120):
    for _ in range(timeout):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: return True
        time.sleep(1)
    return False

sh("docker", "rm", "-f", NAME)
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", NAME, "-p", "127.0.0.1:8145:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", os.getenv("UI_IMAGE", "localspark-lakehouse-notebook"),
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    check("the studio starts", healthy())
    r = in_studio("import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    check("a notebook is written", in_studio(WRITE_NB).returncode == 0)
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(viewport={"width": 1500, "height": 1100}); page = _ui_slow.apply(ctx.new_page())
        errors, failed = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: m.type == "error" and errors.append("console: " + m.text))
        page.on("requestfailed", lambda q: failed.append(f"{q.method} {q.url.replace(BASE, '')} {q.failure}"))
        page.on("response", lambda q: q.status >= 400 and "/api/" in q.url and failed.append(f"{q.request.method} {q.url.replace(BASE, '')} {q.status}"))
        page.on("framenavigated", lambda f: f == page.main_frame and print("  navigated to", f.url, flush=True))
        box = lambda idx: page.locator(f"[data-testid=nb-cell-monaco][data-cell='{idx}']")

        def state():
            return page.evaluate("""() => { const d = Alpine.$data(document.body); const f = d.workspaceFileDetail || {};
                const pick = {}; for (const k of Object.keys(d)) { if (/^(nb|cell|kernel|running|execut)/i.test(k)) { const v = d[k];
                  if (v === null || ['string', 'number', 'boolean'].includes(typeof v)) pick[k] = v; else { try { pick[k] = JSON.stringify(v).slice(0, 200); } catch (e) {} } } }
                return { auth: d.isAuthenticated, login: d.showLoginModal, file: f.rel_path, cells: (f.cells || []).map(c => [c.index, JSON.stringify(c.outputs || []).slice(0, 400), c.running || c.status || null]),
                         editors: Object.keys(window.__dkwCellEditors || {}).length, boxes: document.querySelectorAll('[data-testid=nb-cell-monaco]').length,
                         active: document.activeElement && (document.activeElement.className || document.activeElement.tagName), pick }; }""")

        def dump(tag):
            print(f"  [FAIL] | {tag} state: {json.dumps(state())[:1500]}", flush=True)
            for e in errors[-10:]: print(f"  [FAIL] | js error: {e[:300]}", flush=True)
            for q in failed[-15:]: print(f"  [FAIL] | request: {q[:200]}", flush=True)
            page.screenshot(path=f"{ART}/notebook_restart_{tag}.png")

        page.goto(BASE)
        page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
        page.fill("input[x-ref=loginUsernameInput]", "admin"); page.fill("input[type=password]:visible", "adminpassword123"); page.keyboard.press("Enter")
        page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)
        for _ in range(20):
            try: page.evaluate("() => { Alpine.$data(document.body).currentView = 'workspace'; }")
            except Exception: page.wait_for_timeout(1000); continue
            try:
                page.evaluate("(rel) => Alpine.$data(document.body).selectWorkspaceFileByPath(rel)", NB)
                page.wait_for_function("(rel) => { const d = Alpine.$data(document.body); return d.workspaceFileDetail?.rel_path === rel && (d.workspaceFileDetail.cells || []).length >= 3; }", arg=NB, timeout=15000)
            except Exception:
                continue
            page.wait_for_timeout(1500)
            try:
                if page.evaluate("(rel) => Alpine.$data(document.body).workspaceFileDetail?.rel_path === rel", NB): break
            except Exception:
                continue
        box(2).locator(".monaco-editor").wait_for(state="visible", timeout=30000)

        def saved():
            return [c.get("source") or "" for c in page.request.get(f"{BASE}/api/workspace/file?path={NB}").json().get("cells", [])]

        def editor_text(idx):
            return page.evaluate(f"() => {{ const b = document.querySelector(\"[data-testid=nb-cell-monaco][data-cell='{idx}']\"); return b && b.__dkwEditor ? b.__dkwEditor.getValue() : null; }}")

        def output_of(idx):
            return page.evaluate(f"() => JSON.stringify((Alpine.$data(document.body).workspaceFileDetail.cells.find(c => c.index === {idx}) || {{}}).outputs || [])")

        def run_with_shift_enter(idx, marker, tag):
            """Types a line at the end of cell idx and presses Shift+Enter: the cell runs with it, the line stays in the cell (on the page
            and on disk) and its output is shown."""
            box(idx).locator("textarea").focus()
            page.keyboard.press("Control+End"); page.keyboard.press("Enter"); page.keyboard.type(f"print('{marker}')")
            page.keyboard.press("Shift+Enter")
            try:
                page.wait_for_function(f"() => {{ const c = Alpine.$data(document.body).workspaceFileDetail.cells.find(c => c.index === {idx}); return c && JSON.stringify(c.outputs || []).includes('{marker}'); }}", timeout=180000)
                ran = True
            except Exception:
                ran = False
            page.wait_for_timeout(2000)
            check(f"{tag}: Shift+Enter runs the cell with the typed line and shows its output", ran, output_of(idx))
            check(f"{tag}: ...the typed line stays in the cell", f"print('{marker}')" in (editor_text(idx) or ""), editor_text(idx))
            check(f"{tag}: ...and is saved", any(f"print('{marker}')" in t for t in saved()), saved())
            if not (ran and f"print('{marker}')" in (editor_text(idx) or "")): dump(tag)

        print("before the restart", flush=True)
        run_with_shift_enter(2, "marker_middle", "a middle cell")
        run_with_shift_enter(3, "marker_last", "the last cell")
        check("...which added a new cell after it", len(saved()) == 4, saved())

        print("the studio restarts under the open page", flush=True)
        errors.clear(); failed.clear()
        if os.getenv("NO_RESTART") != "1": sh("docker", "restart", "-t", "5", NAME)
        check("the studio is back", healthy())
        page.wait_for_timeout(3000)

        print("after the restart (same page, no reload)", flush=True)
        run_with_shift_enter(2, "marker_after_middle", "after the restart, a middle cell")
        run_with_shift_enter(4, "marker_after_last", "after the restart, the last cell")
        noise = [e for e in errors if "Failed to fetch" not in e and "ERR_EMPTY_RESPONSE" not in e and "ERR_CONNECTION" not in e]
        check("no JavaScript errors after the restart (other than requests made while it was down)", not noise, noise[:5])
        b.close()
finally:
    if os.getenv("KEEP") != "1": sh("docker", "rm", "-f", NAME)
print(f"\n{len(FAIL)} FAILED: {FAIL}" if FAIL else "\nALL PASSED")
sys.exit(1 if FAIL else 0)
