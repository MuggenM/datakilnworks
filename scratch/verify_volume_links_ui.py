#!/usr/bin/env python3
"""Temporary download links in the page (Playwright, /usr/bin/python3): a power user picks a lifetime in a file's *Copy link*
dialog, the link is shown once with a Copy button, a browser WITHOUT any cookie downloads the exact bytes from it, the *Links* list
shows it with its download count, *Revoke* (asks first) makes it answer "does not work", and a plain user sees neither button; zero
page errors. Starts its own throwaway studio `vlui` on 8162 (locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_volume_links_ui.py"""
import os, sys, urllib.request, urllib.error
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SETUP = """
api("POST", "/api/volumes", {"catalog": "warehouse", "schema": "landing", "name": "drops"})
import os
from web.volumes import get_volume_physical_path
d = get_volume_physical_path("warehouse", "landing", "drops"); os.makedirs(d, exist_ok=True)
open(os.path.join(d, "report.csv"), "wb").write(b"id,amount\\n1,10\\n2,20\\n")
from web import auth
auth.create_user("pat", "patpass12345", "Pat", role="power_user")
auth.create_user("plain", "plainpass1234", "Plain", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
"""
BASE, STUDIO = _ui_studio.self_started("vlui", 8162, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""))
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"
SHOTS = os.environ.get("ARTIFACT_DIR", "")


def sign_in(page, user, password):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.evaluate(f"{J}.showSettingsModal = false")
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)


def open_volume(page):
    page.evaluate(f"async () => {{ const d = {J}; d.currentView = 'autoloader'; d.autoloaderTab = 'volumes'; await d.fetchVolumes(); "
                  "const v = d.volumesList.find(x => x.name === 'drops'); if (d.selectVolume) await d.selectVolume(v); else d.selectedVolume = v; }")
    page.wait_for_selector("[data-testid=volume-file-download]", timeout=30000)
    page.wait_for_timeout(500)


with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1500, "height": 1000})
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
    page = ctx.new_page()
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    sign_in(page, "pat", "patpass12345")
    open_volume(page)

    print("making a link")
    btn = page.locator("[data-testid=volume-file-link]").first
    check("a power user sees Copy link on the file", btn.is_visible())
    btn.click()
    page.wait_for_selector("[data-testid=vlink-dialog]:visible", timeout=10000)
    opts = page.locator("[data-testid=vlink-hours] option").all_inner_texts()
    check("lifetimes offered up to the maximum (1 hour .. 1 day)", opts[0] == "1 hour" and opts[-1] == "1 day", opts)
    page.locator("[data-testid=vlink-hours]").select_option(label="4 hours")
    page.locator("[data-testid=vlink-create]").click()
    page.wait_for_selector("[data-testid=vlink-link]", timeout=20000)
    link = page.locator("[data-testid=vlink-link]").inner_text().strip()
    check("the link is shown, with no path in it", "/files/" in link and "report" not in link and "drops" not in link, link)
    page.locator("[data-testid=vlink-copy]").click()
    page.wait_for_timeout(300)
    clip = page.evaluate("() => navigator.clipboard.readText()")
    check("Copy puts it on the clipboard", clip.strip() == link, clip)
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, "vlui-link.png"))
    page.locator("[data-testid=vlink-dialog] >> text=Done").click()

    print("using it without any cookie")
    anon = b.new_context()
    r = anon.request.get(link)
    check("a browser without a session downloads the exact bytes", r.status == 200 and r.body() == b"id,amount\n1,10\n2,20\n", (r.status, r.body()[:80]))
    check("...as an attachment named report.csv", "attachment" in r.headers.get("content-disposition", "") and "report.csv" in r.headers.get("content-disposition", ""),
          r.headers.get("content-disposition"))

    print("the Links list and Revoke")
    page.evaluate("() => { const d = Alpine.$data(document.body); d.vlink.list = [{id: 'stale', catalog: 'x', schema: 'x', volume: 'x', path: 'old', "
                  "created_at: '', expires_at: '', uses: 0, max_uses: 100, state: 'live', creator: 'pat'}]; }")
    page.evaluate("() => { window.__f = window.fetch; window.fetch = (u, o) => String(u).includes('/api/volume-links') "
                  "? new Promise(r => setTimeout(() => r(window.__f(u, o)), 1500)) : window.__f(u, o); }")
    page.locator("[data-testid=volume-links-open]").click()
    page.wait_for_timeout(300)
    check("while the list loads it shows no earlier rows, and says it is loading",
          page.locator("[data-testid=vlinks-row]").count() == 0 and page.locator("[data-testid=vlinks-loading]").is_visible())
    page.evaluate("() => { window.fetch = window.__f; }")
    row = page.locator("[data-testid=vlinks-row]").first
    row.wait_for(state="visible", timeout=20000)
    check("the list shows the link: live, 1 download", "live" in row.inner_text() and "1 / 100" in row.inner_text(), row.inner_text())
    check("...a power user has no Everyone's switch", not page.locator("[data-testid=vlinks-all]").is_visible())
    page.once("dialog", lambda d: d.dismiss())
    page.locator("[data-testid=vlinks-revoke]").first.click()
    page.wait_for_timeout(600)
    check("Revoke asks first; Cancel keeps it live", "live" in page.locator("[data-testid=vlinks-state]").first.inner_text())
    page.once("dialog", lambda d: d.accept())
    page.locator("[data-testid=vlinks-revoke]").first.click()
    page.wait_for_function("() => (document.querySelector('[data-testid=vlinks-state]') || {}).innerText === 'revoked'", timeout=20000)
    r = anon.request.get(link)
    check("the revoked link answers 'does not work'", r.status == 404 and "does not work" in r.text(), (r.status, r.text()[:100]))
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, "vlui-list.png"))
    anon.close()

    print("an admin and a plain user")
    sign_in(page, "admin", "adminpassword123")
    open_volume(page)
    page.locator("[data-testid=volume-links-open]").click()
    page.locator("[data-testid=vlinks-all]").check()
    page.wait_for_function("() => [...document.querySelectorAll('[data-testid=vlinks-row]')].some(r => r.innerText.includes('pat'))", timeout=20000)
    check("an admin's Everyone's list shows pat's link", True)
    page.keyboard.press("Escape")
    page.evaluate("() => { const d = Alpine.$data(document.body); d.currentView = 'governance'; d.govTab = 'audit'; d.fetchGovAudit(); }")
    sel = page.locator("select[x-model=govAuditFilter]")
    sel.wait_for(state="visible", timeout=20000)
    opts = sel.locator("option").all_inner_texts()
    check("the Audit filter offers the volume events", all(x in opts for x in ("VOLUME_DOWNLOAD", "VOLUME_LINK_CREATE", "VOLUME_LINK_USE", "VOLUME_LINK_REVOKE")), opts[-8:])
    for ev, n in (("VOLUME_LINK_CREATE", 1), ("VOLUME_LINK_USE", 1), ("VOLUME_LINK_REVOKE", 1)):
        if ev in opts:
            sel.select_option(ev)
            page.wait_for_function(f"() => {{ const d = Alpine.$data(document.body); return d.govAudit.length >= {n} && d.govAudit.every(e => e.action === '{ev}'); }}", timeout=20000)
            check(f"choosing {ev} lists only those events", True)
    sign_in(page, "plain", "plainpass1234")
    open_volume(page)
    check("a plain user sees no Copy link and no Links button", not page.locator("[data-testid=volume-file-link]").first.is_visible()
          and not page.locator("[data-testid=volume-links-open]").is_visible())
    check("no page errors", not errs, errs[:3])
    b.close()

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
sys.exit(1 if FAIL else 0)
