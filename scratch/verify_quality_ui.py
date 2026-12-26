#!/usr/bin/env python3
"""The Quality tab of a table (Playwright, /usr/bin/python3): an admin adds two rules, runs them now and sees the results and their
history, the table gets a red dot in the catalog tree, the schedule is saved and survives a reload, a masked viewer sees pass / fail
without the measured value, the text is readable in light and dark mode, and the page throws no errors. Starts its own throwaway
studio `qcui` on 8151 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_quality_ui.py"""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
from web import auth
from web.governance import policies, tags
auth.create_user("bob", "userpass1234", "Bob", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
r = api("POST", "/api/sql/execute", {"query": "CREATE TABLE warehouse.dbo.orders AS SELECT * FROM (VALUES (1, 10), (2, NULL), (3, 11), (4, 12), (5, 13)) t(order_id, customer_id)"})
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="customer_id", tag_key="pii", tag_value="name")
policies.create_policy({"name": "Mask ids", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
from web import autoloader, volumes
volumes.create_volume("warehouse", "dbo", "landing")
autoloader.create_pipeline({"name": "orders_feed", "source_volume_path": "/Volumes/warehouse/dbo/landing", "file_pattern": "*.csv",
                            "target_table": "orders", "ingest_mode": "append", "schema_evolution": "addNewColumns"})
"""
BASE, STUDIO = _ui_studio.self_started("qcui", 8151, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)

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


def open_quality(page, user, password):
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.selectTable('dbo', 'orders', 'warehouse'); }")
    page.locator("[data-testid=tab-quality]").click()
    page.locator("[data-testid=quality-panel]").wait_for(timeout=20000)


with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1400, "height": 1000})
    page = ctx.new_page(); errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    open_quality(page, "admin", "adminpassword123")

    print("adding rules and running them")
    page.locator("[data-testid=qc-kind]").select_option("not_null")
    page.locator("[data-testid=qc-column]").select_option("customer_id")
    page.locator("[data-testid=qc-add]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 1", timeout=20000)
    page.locator("[data-testid=qc-kind]").select_option("row_count")
    page.locator("[data-testid=qc-min]").fill("1")
    page.locator("[data-testid=qc-add]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 2", timeout=20000)
    rules = page.locator("[data-testid=qc-rule]").all_inner_texts()
    check("both rules are listed in words", "customer_id is never empty" in rules[0] and "At least 1 rows" in rules[1], rules)
    page.locator("[data-testid=qc-run]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=qc-state]')?.innerText.includes('FAILING')", timeout=60000)
    rules = page.locator("[data-testid=qc-rule]").all_inner_texts()
    check("Run now: the empty-value rule fails with 20 %", "FAIL" in rules[0] and "20" in rules[0], rules)
    check("...the row count passes with 5", "PASS" in rules[1] and "5" in rules[1], rules)
    check("...each rule shows its history", page.locator("[data-testid=qc-history-mark]").count() >= 2)
    check("the table's header gets a red dot", "rose" in (page.locator("[data-testid=quality-header-dot]:visible").first.get_attribute("class") or ""))
    page.evaluate("() => { const d = Alpine.$data(document.body); d.expandedCatalogs = { ...(d.expandedCatalogs || {}), warehouse: true }; if (!d.isSchemaExpanded('warehouse', 'dbo')) d.toggleSchema('warehouse', 'dbo'); }")
    try:
        page.wait_for_function("() => [...document.querySelectorAll('[data-testid=quality-dot]')].some(e => e.offsetParent)", timeout=20000)
        dot = True
    except Exception:
        dot = False
    check("the table gets a quality dot in the catalog", dot)
    check("...red for a failing table", dot and "rose" in (page.locator("[data-testid=quality-dot]:visible").first.get_attribute("class") or ""))

    print("schedule")
    page.locator("[data-testid=qc-schedule]").select_option("daily")
    page.locator("[data-testid=qc-time]").fill("06:00")
    page.locator("[data-testid=qc-save-schedule]").click()
    page.wait_for_function("() => document.querySelector('[data-testid=qc-schedule-saved]')?.offsetParent", timeout=20000)
    page.reload(wait_until="networkidle")
    page.wait_for_function("() => Alpine.$data(document.body).currentUser?.username === 'admin'", timeout=30000)
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'catalog'; await d.selectTable('dbo', 'orders', 'warehouse'); }")
    page.locator("[data-testid=tab-quality]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 2", timeout=20000)
    check("the schedule survives a reload", page.locator("[data-testid=qc-schedule]").input_value() == "daily"
          and page.locator("[data-testid=qc-time]").input_value() == "06:00",
          (page.locator("[data-testid=qc-schedule]").input_value(), page.locator("[data-testid=qc-time]").input_value()))

    print("checking while loading")
    page.locator("[data-testid=qc-kind]").select_option("row_count")
    check("the when-loading choice is hidden for a table-level rule", page.locator("[data-testid=qc-on-load]:visible").count() == 0)
    page.locator("[data-testid=qc-kind]").select_option("range")
    page.locator("[data-testid=qc-column]").select_option("order_id")
    page.locator("[data-testid=qc-min]").fill("1")
    check("...shown for a row-level rule", page.locator("[data-testid=qc-on-load]:visible").count() == 1)
    page.locator("[data-testid=qc-on-load]").select_option("skip")
    page.locator("[data-testid=qc-add]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 3", timeout=20000)
    badge = page.locator("[data-testid=qc-rule]").nth(2).locator("[data-testid=qc-on-load-badge]")
    check("the new rule says it checks while loading", badge.count() == 1 and "skip" in badge.inner_text().lower(),
          page.locator("[data-testid=qc-rule]").nth(2).inner_text())
    sel = page.locator("[data-testid=qc-rule]").first.locator("[data-testid=qc-rule-on-load]")
    sel.select_option("skip")
    try:
        page.wait_for_function("() => [...document.querySelectorAll('[data-testid=qc-on-load-badge]')].filter(e => e.offsetParent).length === 2", timeout=20000)
        changed = True
    except Exception:
        changed = False
    check("an existing rule's when-loading setting can be changed", changed and sel.input_value() == "skip",
          page.evaluate("() => { const d = Alpine.$data(document.body); return {error: d.qc.error, rules: d.qc.data.rules.map(r => [r.kind, r.on_load])}; }"))
    pid = page.evaluate("async () => (await (await fetch('/api/autoloader/pipelines')).json()).pipelines.find(x => x.name === 'orders_feed').id")
    up = page.context.request.post(f"{BASE}/api/volumes/warehouse/dbo/landing/upload",
                                   multipart={"file": {"name": "feed1.csv", "mimeType": "text/csv", "buffer": b"order_id,customer_id\n6,\n7,14\n"}})
    check("(the feed file is uploaded)", up.ok, up.text()[:200])
    run = page.context.request.post(f"{BASE}/api/autoloader/pipelines/{pid}/run-now")
    check("(the pipeline ran)", run.ok, run.text()[:300])
    page.evaluate("async (id) => { const d = Alpine.$data(document.body); d.currentView = 'autoloader'; await d.fetchAutoloaderPipelines?.(); "
                  "const p = (d.autoloaderPipelines || []).find(x => x.id === id) || { id, name: 'orders_feed' }; await d.openPipelineHistory(p); }", pid)
    page.wait_for_function("() => document.querySelector('[data-testid=history-skipped]')", timeout=20000)
    check("the file history shows the skipped row", page.locator("[data-testid=history-skipped]").first.inner_text().strip() == "1",
          page.locator("[data-testid=history-skipped]").first.inner_text())
    print("the volume's file list follows a quarantine (hand test N59, step 5)")
    page.evaluate("() => { window.__dkwVolumeRefreshMs = 0; Alpine.$data(document.body).pipelineHistoryModalOpen = false; }")   # no timed refresh yet
    rules = page.evaluate("async () => (await (await fetch('/api/quality/tables/warehouse/dbo/orders')).json()).rules")
    nn = next(r for r in rules if r["kind"] == "not_null")
    put = page.context.request.put(f"{BASE}/api/quality/tables/warehouse/dbo/orders/rules/{nn['id']}",
                                   data={"kind": nn["kind"], "column": nn["column"], "params": nn["params"], "on_load": "stop"})
    check("(the empty-value rule now stops a load)", put.ok, put.text()[:200])

    def open_landing():
        page.evaluate("async () => { const d = Alpine.$data(document.body); d.currentView = 'autoloader'; d.autoloaderTab = 'volumes'; await d.fetchVolumes(); "
                      "const v = d.volumesList.find(x => x.name === 'landing'); if (v) await d.selectVolume(v); }")

    def names():
        return page.evaluate("() => [...document.querySelectorAll('[data-testid=volume-file-row]')].filter(e => e.offsetParent).map(e => e.dataset.name)")

    def upload_and_stop(name, row):
        up = page.context.request.post(f"{BASE}/api/volumes/warehouse/dbo/landing/upload",
                                       multipart={"file": {"name": name, "mimeType": "text/csv", "buffer": row}})
        check(f"({name} is uploaded)", up.ok, up.text()[:200])
        open_landing()
        page.wait_for_function(f"() => [...document.querySelectorAll('[data-testid=volume-file-row]')].some(e => e.dataset.name === '{name}')", timeout=20000)
        run = page.context.request.post(f"{BASE}/api/autoloader/pipelines/{pid}/run-now")    # outside the page, like the daemon
        check(f"({name} is quarantined)", run.ok and run.json().get("files_quarantined") == 1, run.text()[:300])

    upload_and_stop("stop1.csv", b"order_id,customer_id\n8,\n")
    page.locator("[data-testid=autoloader-tab-pipelines]").click()
    page.locator("[data-testid=autoloader-tab-volumes]").click()
    try:
        page.wait_for_function("() => { const n = [...document.querySelectorAll('[data-testid=volume-file-row]')].filter(e => e.offsetParent).map(e => e.dataset.name); "
                               "return !n.includes('stop1.csv') && n.includes('_quarantine'); }", timeout=10000)
        ok = True
    except Exception:
        ok = False
    check("back on the Volumes tab: the quarantined file is gone, the _quarantine folder is listed", ok, names())
    counts = page.evaluate("() => { const d = Alpine.$data(document.body); const v = d.volumesList.find(x => x.name === 'landing'); "
                           "return [v && v.file_count, d.volumeFiles.filter(f => !f.is_directory).length]; }")
    check("...the volume's file count and its list agree", counts[0] == counts[1], counts)

    page.evaluate("() => { window.__dkwVolumeRefreshMs = 1500; }")                       # the list left open
    upload_and_stop("stop2.csv", b"order_id,customer_id\n9,\n")
    try:
        page.wait_for_function("() => ![...document.querySelectorAll('[data-testid=volume-file-row]')].some(e => e.dataset.name === 'stop2.csv')", timeout=15000)
        ok = True
    except Exception:
        ok = False
    check("with the list left open, a file the pipeline quarantines disappears on its own", ok, names())
    page.evaluate("() => { window.__dkwVolumeRefreshMs = 0; }")

    print("browsing into a volume's folders")
    page.locator("[data-testid=volume-file-row][data-name=_quarantine] [data-testid=volume-folder-open]").click()
    try:
        page.wait_for_function("() => [...document.querySelectorAll('[data-testid=volume-file-row]')].some(e => /^stop1\\.csv\\.\\d+\\.bad$/.test(e.dataset.name))", timeout=15000)
        inside = True
    except Exception:
        inside = False
    check("opening _quarantine lists the quarantined files", inside, names())
    crumbs = page.locator("[data-testid=volume-crumb]").all_inner_texts()
    check("...the path above the list says where you are", [c.strip() for c in crumbs][-1:] == ["_quarantine"], crumbs)
    page.locator("[data-testid=volume-file-row]").filter(has_text="stop1.csv").locator("[data-testid=volume-file-preview]").click()
    try:
        page.wait_for_function("() => { const d = Alpine.$data(document.body); return d.volumeFilePreviewModalOpen && d.volumeFilePreviewData; }", timeout=15000)
        previewed = page.evaluate("() => JSON.stringify(Alpine.$data(document.body).volumeFilePreviewData)")
    except Exception:
        previewed = ""
    check("...a quarantined CSV can be previewed", "customer_id" in previewed, previewed[:300])
    page.evaluate("() => { Alpine.$data(document.body).volumeFilePreviewModalOpen = false; }")
    page.locator("[data-testid=volume-file-input]").set_input_files({"name": "note.csv", "mimeType": "text/csv", "buffer": b"a\n1\n"})
    try:
        page.wait_for_function("() => [...document.querySelectorAll('[data-testid=volume-file-row]')].some(e => e.dataset.name === 'note.csv')", timeout=15000)
        up_in = True
    except Exception:
        up_in = False
    check("...an upload lands in the open folder", up_in, names())
    page.locator("[data-testid=volume-crumb]").first.click()
    try:
        page.wait_for_function("() => { const n = [...document.querySelectorAll('[data-testid=volume-file-row]')].map(e => e.dataset.name); "
                               "return n.includes('_quarantine') && n.includes('feed1.csv') && !n.includes('note.csv'); }", timeout=15000)
        back = True
    except Exception:
        back = False
    check("the first part of the path goes back to the volume's top", back, names())
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.autoloaderTab = 'volumes'; const v = d.volumesList.find(x => x.name === 'landing'); "
                  "d.volumeFolder = '_quarantine'; await d.fetchVolumeFiles(d.selectedVolume); await d.selectVolume(d.volumesList.find(x => x.name !== 'landing') || v); await d.selectVolume(v); }")
    check("choosing a volume again starts at its top", page.evaluate("() => Alpine.$data(document.body).volumeFolder") == "",
          page.evaluate("() => Alpine.$data(document.body).volumeFolder"))
    page.evaluate("async () => { const d = Alpine.$data(document.body); d.pipelineHistoryModalOpen = false; d.currentView = 'catalog'; await d.selectTable('dbo', 'orders', 'warehouse'); }")
    page.locator("[data-testid=tab-quality]").click()
    page.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 3", timeout=20000)
    try:                                  # the tab shows the cached rules first and refreshes them
        page.wait_for_function("() => document.querySelector('[data-testid=qc-rule] [data-testid=qc-history-mark][title*=\"while loading\"]')", timeout=20000)
        marked = True
    except Exception:
        marked = False
    check("the load check shows in the rule's history, marked as such", marked,
          [m.get_attribute("title") for m in page.locator("[data-testid=qc-rule]").first.locator("[data-testid=qc-history-mark]").all()])
    check("...but the rule's own status stays the last scheduled run", "FAIL" in page.locator("[data-testid=qc-rule]").first.inner_text())

    for mode in ("light", "dark"):
        page.evaluate("(m) => { const d = Alpine.$data(document.body); if ((m === 'dark') !== !!d.isDarkMode) d.toggleTheme(); }", mode)
        page.wait_for_timeout(400)
        ratios = page.evaluate(CONTRAST, "[data-testid=qc-rule] [data-testid=qc-status], [data-testid=qc-rule] [data-testid=qc-text]")
        check(f"{mode} mode: the results are readable (contrast >= 4.5)", ratios and min(ratios) >= 4.5, ratios)
    check("no page errors (admin)", not errs, errs)

    print("a masked viewer")
    ctx2 = b.new_context(viewport={"width": 1400, "height": 1000})
    page2 = ctx2.new_page(); errs2 = []; page2.on("pageerror", lambda e: errs2.append(str(e)))
    open_quality(page2, "bob", "userpass1234")
    page2.wait_for_function("() => document.querySelectorAll('[data-testid=qc-rule]').length === 3", timeout=20000)
    rules = page2.locator("[data-testid=qc-rule]").all_inner_texts()
    check("bob sees FAIL but not the 20 %", "FAIL" in rules[0] and "20" not in rules[0], rules)
    check("...and no editing tools", page2.locator("[data-testid=qc-add]:visible").count() == 0
          and page2.locator("[data-testid=qc-run]:visible").count() == 0)
    check("no page errors (bob)", not errs2, errs2)
    b.close()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS"); sys.exit(1 if FAIL else 0)
