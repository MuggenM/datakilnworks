#!/usr/bin/env python3
"""Notebook cells are edited in Monaco (Playwright, host /usr/bin/python3; hand test N10 follow-up: every cell was a plain text
area, no syntax colours, no code-editor behaviour). Throwaway studio `nbui` on port 8139.
Checks: each code cell is a Monaco editor (Python, `%sql` cells SQL) with coloured tokens and the cell's text; typing reaches the
page state and leaving the cell saves it (on disk); Shift+Enter runs the cell and shows its output; a markdown cell opens in Monaco
(Markdown) on double-click and Shift+Enter renders it; adding and deleting a cell keeps every other cell's text in its own editor;
when Monaco cannot load (cdnjs blocked) the plain text areas are used and still save. ARTIFACT_DIR receives screenshots.
Locally: DOCKER_NETWORK=datakilnworks_default (a plain docker run here cannot download DuckDB's delta extension)."""
import json, os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8139"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
NB = "Users/admin/editor_test.ipynb"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
def in_studio(code):
    return sh("docker", "exec", "nbui", "python", "-c", code)
WRITE_NB = """
import json, os
p = '/workspace/notebooks/""" + NB + """'
os.makedirs(os.path.dirname(p), exist_ok=True)
cell = lambda t, s: {"cell_type": t, "metadata": {}, "source": s, **({"outputs": [], "execution_count": None} if t == "code" else {})}
json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"}},
           "cells": [cell("markdown", "# Title here"), cell("code", "def add(a, b):\\n    return a + b\\nprint('sum', add(2, 3))"),
                     cell("code", "%sql\\nSELECT 1 AS one")]}, open(p, "w"))
"""
sh("docker", "rm", "-f", "nbui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "nbui", "-p", "127.0.0.1:8139:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = in_studio("import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    r = in_studio(WRITE_NB)
    check("a notebook is written", r.returncode == 0, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch()

        def sign_in(pg):
            pg.goto(BASE)
            pg.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
            pg.fill("input[x-ref=loginUsernameInput]", "admin"); pg.fill("input[type=password]:visible", "adminpassword123"); pg.keyboard.press("Enter")
            pg.wait_for_function("() => { const d = Alpine.$data(document.body); return d.isAuthenticated && !d.showLoginModal; }", timeout=60000)

        def open_nb(pg):
            # sign-in loads the tree and opens the user's scratchpad on its own: select ours until that has settled
            pg.evaluate("() => { Alpine.$data(document.body).currentView = 'workspace'; }")
            for _ in range(20):
                pg.evaluate("(rel) => Alpine.$data(document.body).selectWorkspaceFileByPath(rel)", NB)
                try:
                    pg.wait_for_function("(rel) => { const d = Alpine.$data(document.body); return d.workspaceFileDetail?.rel_path === rel && (d.workspaceFileDetail.cells || []).length >= 3; }", arg=NB, timeout=15000)
                except Exception:
                    continue
                pg.wait_for_timeout(1500)
                if pg.evaluate("(rel) => Alpine.$data(document.body).selectedWorkspaceItem?.rel_path === rel && Alpine.$data(document.body).workspaceFileDetail?.rel_path === rel", NB):
                    break
            check("the selected notebook's cells are shown",
                  pg.evaluate("(rel) => Alpine.$data(document.body).workspaceFileDetail?.rel_path === rel", NB))

        def saved_sources(pg):
            r = pg.request.get(f"{BASE}/api/workspace/file?path={NB}")
            return [c.get("source") for c in r.json().get("cells", [])]

        ctx = b.new_context(viewport={"width": 1500, "height": 1100}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("framenavigated", lambda f: f == page.main_frame and print("  navigated to", f.url))   # a reload mid-test explains a lost context
        data = lambda expr: page.evaluate("() => { const d = Alpine.$data(document.body); return " + expr + "; }")
        box = lambda idx: page.locator(f"[data-testid=nb-cell-monaco][data-cell='{idx}']")
        ed = lambda idx, expr: page.evaluate(f"() => {{ const b = document.querySelector(\"[data-testid=nb-cell-monaco][data-cell='{idx}']\"); const e = b && b.__dkwEditor; return e ? {expr} : null; }}")
        sign_in(page)
        open_nb(page)

        print("code cells")
        try:
            box(2).locator(".monaco-editor").wait_for(state="visible", timeout=30000); has = True
        except Exception:
            has = False
        check("a code cell is a code editor (Monaco)", has)
        check("...as Python", ed(2, "e.getModel().getLanguageId()") == "python", ed(2, "e.getModel().getLanguageId()"))
        check("...with the cell's text", "return a + b" in (ed(2, "e.getValue()") or ""), ed(2, "e.getValue()"))
        check("...and no plain text box is shown", not page.locator("#cell-textarea-2").is_visible())
        check("a %sql cell is SQL", ed(3, "e.getModel().getLanguageId()") == "sql", ed(3, "e.getModel().getLanguageId()"))
        page.wait_for_timeout(500)
        colours = page.evaluate("""() => { const s = new Set();
            document.querySelectorAll("[data-testid=nb-cell-monaco][data-cell='2'] .view-line span span").forEach(x => x.className.split(' ').forEach(c => c.startsWith('mtk') && s.add(c)));
            return s.size; }""")
        check("...with syntax colours", colours >= 2, colours)
        h = box(2).bounding_box()["height"]
        check("the editor is as tall as its code (3 lines, no inner scrolling)", 55 <= h <= 140, h)
        page.screenshot(path=f"{ART}/notebook_editor.png")

        box(2).locator("textarea").focus()
        page.keyboard.press("Control+End"); page.keyboard.press("Enter")
        page.keyboard.type("print('typed', 40 + 2)")
        check("typed text reaches the page state", "print('typed', 40 + 2)" in (data("d.workspaceFileDetail.cells.find(c => c.index === 2).source") or ""))
        page.keyboard.press("Shift+Enter")
        page.locator("text=typed 42").first.wait_for(state="visible", timeout=180000)
        check("Shift+Enter runs the cell and shows its output", page.locator("text=sum 5").first.is_visible())
        box(3).locator("textarea").focus()                     # leaving cell 2 saves it
        page.wait_for_timeout(1500)
        check("leaving the cell saves it", "print('typed', 40 + 2)" in (saved_sources(page)[1] or ""), saved_sources(page))
        check("...and the editor kept its text after the run", "print('typed', 40 + 2)" in (ed(2, "e.getValue()") or ""))

        print("markdown cell")
        check("a markdown cell starts rendered", page.locator(".notebook-markdown-rendered h1", has_text="Title here").is_visible())
        page.locator(".notebook-markdown-rendered", has_text="Title here").dblclick()
        page.wait_for_function("() => { const b = document.querySelector(\"[data-testid=nb-cell-monaco][data-cell='1']\"); return b && b.offsetHeight > 0 && b.__dkwEditor; }", timeout=15000)
        check("double-click opens it in the editor as Markdown", ed(1, "e.getModel().getLanguageId()") == "markdown", ed(1, "e.getModel().getLanguageId()"))
        check("...with the focus in it", ed(1, "e.hasTextFocus()") is True)
        page.keyboard.press("Control+End"); page.keyboard.type(" and more")
        page.keyboard.press("Shift+Enter")
        page.locator(".notebook-markdown-rendered h1", has_text="Title here and more").wait_for(state="visible", timeout=10000)
        check("Shift+Enter renders it", True)
        page.wait_for_timeout(1000)
        check("...and saves it", (saved_sources(page)[0] or "").endswith("and more"), saved_sources(page))

        print("adding and deleting cells")
        page.evaluate("() => Alpine.$data(document.body).addNotebookCell(1, 'code')")
        page.wait_for_function("() => Alpine.$data(document.body).workspaceFileDetail.cells.length === 4", timeout=15000)
        page.wait_for_function("() => { const b = document.querySelector(\"[data-testid=nb-cell-monaco][data-cell='4']\"); return b && b.__dkwEditor; }", timeout=15000)
        texts = {i: ed(i, "e.getValue()") for i in (2, 3, 4)}
        check("a new cell after the first has an empty editor", texts[2] == "", texts)
        check("...and the cells below it moved down with their own text", "return a + b" in (texts[3] or "") and (texts[4] or "").startswith("%sql"), texts)
        check("...in the right language", ed(4, "e.getModel().getLanguageId()") == "sql" and ed(3, "e.getModel().getLanguageId()") == "python")
        page.once("dialog", lambda dlg: dlg.accept())
        page.evaluate("() => Alpine.$data(document.body).deleteNotebookCell(2)")
        page.wait_for_function("() => Alpine.$data(document.body).workspaceFileDetail.cells.length === 3", timeout=15000)
        page.wait_for_timeout(500)
        texts = {i: ed(i, "e.getValue()") for i in (2, 3)}
        check("after deleting it, every cell shows its own text again", "return a + b" in (texts[2] or "") and (texts[3] or "").startswith("%sql"), texts)
        check("editors of removed cells are disposed", page.evaluate("() => [...(window.__dkwCellEditors || [])].every(e => e.getContainerDomNode().isConnected)"))
        print("Jupyter keys")
        def focused(idx):
            return ed(idx, "e.hasTextFocus()") is True
        def wait_focus(idx, t=15000):
            try:
                page.wait_for_function(f"() => {{ const b = document.querySelector(\"[data-testid=nb-cell-monaco][data-cell='{idx}']\"); return !!(b && b.__dkwEditor && b.__dkwEditor.hasTextFocus()); }}", timeout=t)
                return True
            except Exception:
                return False
        n_cells = lambda: data("d.workspaceFileDetail.cells.length")
        hint = page.locator("[data-testid=nb-keys-hint]")
        check("the hint names the three keys", hint.count() == 1 and "Alt+Enter" in hint.inner_text())
        box(2).locator("textarea").focus()
        page.keyboard.press("Shift+Enter")
        check("Shift+Enter moves the cursor to the next cell", wait_focus(3), [focused(i) for i in (2, 3)])
        check("...without adding a cell when there is one", n_cells() == 3, n_cells())
        page.keyboard.press("Shift+Enter")                     # cell 3 is the last one
        page.wait_for_function("() => Alpine.$data(document.body).workspaceFileDetail.cells.length === 4", timeout=15000)
        check("Shift+Enter in the last cell adds a code cell and moves into it", wait_focus(4), [focused(i) for i in (3, 4)])
        check("...which is empty Python", ed(4, "e.getValue()") == "" and ed(4, "e.getModel().getLanguageId()") == "python")
        page.locator("[data-nb-cell='3'] >> text=one").first.wait_for(state="visible", timeout=60000)
        check("...and the cell that ran shows its output", True)
        page.keyboard.type("import time; time.sleep(4); print('slow out')")
        page.keyboard.press("Control+Enter")
        page.wait_for_timeout(500)
        check("Ctrl+Enter runs and keeps the cursor in the cell", focused(4) and n_cells() == 4, (focused(4), n_cells()))
        page.locator("text=slow out").first.wait_for(state="visible", timeout=60000)
        box(2).locator("textarea").focus()
        page.keyboard.press("Alt+Enter")
        page.wait_for_function("() => Alpine.$data(document.body).workspaceFileDetail.cells.length === 5", timeout=15000)
        check("Alt+Enter inserts a cell right below and moves into it", wait_focus(3) and ed(3, "e.getValue()") == "", (focused(3), ed(3, "e.getValue()")))
        check("...the cells below keep their text", (ed(4, "e.getValue()") or "").startswith("%sql") and "slow out" in (ed(5, "e.getValue()") or ""), (ed(4, "e.getValue()"), ed(5, "e.getValue()")))

        print("typing on while a cell runs")
        box(5).locator("textarea").focus()
        page.keyboard.press("Shift+Enter")                     # the slow last cell: runs, a new cell 6 at once
        page.wait_for_function("() => Alpine.$data(document.body).workspaceFileDetail.cells.length === 6", timeout=15000)
        check("the new cell comes while the cell still runs", wait_focus(6) and data("d.runningCellIdx") == 5, (focused(6), data("d.runningCellIdx")))
        page.keyboard.type("typed_during_run = 1")
        box(2).locator("textarea").focus()                     # leaving cell 6 saves it, still during the run
        page.wait_for_function("() => Alpine.$data(document.body).runningCellIdx === null", timeout=60000)
        page.wait_for_timeout(1000)
        nb = page.request.get(f"{BASE}/api/workspace/file?path={NB}").json().get("cells", [])
        check("the run's output is shown on its cell", "slow out" in str(data("d.workspaceFileDetail.cells.find(c => c.index === 5).outputs")))
        check("...and saved on its cell", "slow out" in str(nb[4].get("outputs") if len(nb) > 4 else None), nb[4:5])
        check("the text typed in the next cell during the run is saved", len(nb) == 6 and nb[5].get("source") == "typed_during_run = 1", [c.get("source") for c in nb])

        print("markdown and Shift+Enter")
        page.locator(".notebook-markdown-rendered", has_text="Title here").dblclick()
        wait_focus(1)
        page.keyboard.press("Shift+Enter")
        check("Shift+Enter renders the markdown cell and moves to the next one", wait_focus(2) and page.locator(".notebook-markdown-rendered h1", has_text="Title here").is_visible())
        check("no JavaScript errors", not errors, errors)

        print("without Monaco")
        ctx2 = b.new_context(viewport={"width": 1500, "height": 1100})
        ctx2.route("**/cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = _ui_slow.apply(ctx2.new_page()); errors2 = []
        page.on("pageerror", lambda e: errors2.append(str(e)))
        sign_in(page)
        open_nb(page)
        ta = page.locator("#cell-textarea-2")
        ta.wait_for(state="visible", timeout=15000)
        page.wait_for_timeout(1500)
        check("the plain text box is used when Monaco cannot load", ta.is_visible() and page.locator("[data-testid=nb-cell-monaco] .monaco-editor").count() == 0)
        ta.fill("print('plain')")
        page.locator("#cell-textarea-3").focus()
        page.wait_for_timeout(1500)
        check("...and leaving it saves", saved_sources(page)[1] == "print('plain')", saved_sources(page))
        ta.focus(); page.keyboard.press("Shift+Enter")
        try:
            page.wait_for_function("() => document.activeElement && document.activeElement.id === 'cell-textarea-3'", timeout=10000); moved = True
        except Exception:
            moved = False
        check("...and Shift+Enter there moves to the next text box", moved, page.evaluate("() => document.activeElement && document.activeElement.id"))
        check("no JavaScript errors without Monaco", not errors2, errors2)
        b.close()
finally:
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "nbui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
