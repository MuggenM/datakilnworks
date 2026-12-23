#!/usr/bin/env python3
"""Download a volume file, and the Delete volume button (Playwright, host /usr/bin/python3): only admins and power users have it; the question names the volume and how
many files go with it; "no" changes nothing; a volume a pipeline reads is refused with the pipeline's name, without a question; the last
volume can go too. Throwaway studio `vdui` on 8143 (locally with DOCKER_NETWORK=datakilnworks_default).
ARTIFACT_DIR receives screenshots."""
import os, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
SETUP = """
from web import auth, volumes, autoloader
auth.create_user("alice", "userpass1234", "Alice", role="user")
auth.create_user("pat", "userpass1234", "Pat", role="power_user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
for n in ("hand", "used"):
    volumes.create_volume("warehouse", "dbo", n)
volumes.upload_file_to_volume("warehouse", "dbo", "hand", "a.csv", b"a\\n1\\n")
volumes.upload_file_to_volume("warehouse", "dbo", "hand", "b.csv", b"a\\n2\\n")
autoloader.create_pipeline({"name": "Nightly load", "source_volume_path": "/Volumes/warehouse/dbo/used", "target_table": "t", "enabled": False})
"""
BASE, STUDIO = _ui_studio.self_started("vdui", 8143, SETUP)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""), flush=True)
    if not c: FAIL.append(n)
BTN = "[data-testid=volume-delete]"
with sync_playwright() as p:
    b = p.chromium.launch(); errs = []; asked = []; answer = {"yes": False}
    def on_dialog(d):
        asked.append(d.message)
        d.accept() if answer["yes"] else d.dismiss()
    def volumes_page(user, pw, **vp):
        c = b.new_context(viewport=vp or {"width": 1500, "height": 1000}); assert c.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": pw}).ok
        pg = _ui_slow.apply(c.new_page()); pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("dialog", on_dialog)
        pg.goto(BASE); pg.wait_for_function("() => window.Alpine && Alpine.$data(document.body).isAuthenticated", timeout=60000)
        pg.evaluate("() => { const d = Alpine.$data(document.body); d.currentView = 'autoloader'; d.autoloaderTab = 'volumes'; d.fetchVolumes(); }")
        pg.wait_for_function("() => Alpine.$data(document.body).selectedVolume", timeout=20000)
        return pg
    pick = lambda pg, name: (pg.evaluate("n => { const d = Alpine.$data(document.body); d.selectVolume(d.volumesList.find(v => v.name === n)); }", name),
                             pg.locator(f"h3:text-is('/Volumes/warehouse/{'raw' if name == 'iot_stream' else 'dbo'}/{name}')").wait_for(timeout=10000))
    listed = lambda pg: sorted(pg.evaluate("async () => (await (await fetch('/api/volumes')).json()).volumes.map(v => v.name)"))

    alice = volumes_page("alice", "userpass1234")
    check("a plain user has no button", alice.locator(BTN + ":visible").count() == 0)
    pick(alice, "hand")
    row = alice.locator("tr:has-text('a.csv')").first; row.wait_for(timeout=10000)
    with alice.expect_download(timeout=15000) as dl:
        row.locator("[data-testid=volume-file-download]").click()
    check("a reader downloads a volume file with its own name and bytes",
          dl.value.suggested_filename == "a.csv" and open(dl.value.path(), "rb").read() == b"a\n1\n", dl.value.suggested_filename)
    page = volumes_page("pat", "userpass1234")
    pick(page, "hand"); page.locator(BTN).wait_for(state="visible", timeout=10000)
    page.screenshot(path=f"{ART}/volume_delete.png")

    page.locator(BTN).click(); page.wait_for_function("() => !Alpine.$data(document.body).deletingVolume")
    for _ in range(40):
        if asked: break
        page.wait_for_timeout(100)
    check("the question names the volume and its files", len(asked) == 1 and "warehouse.dbo.hand" in asked[0] and "2 files" in asked[0], asked)
    check("answering no changes nothing", listed(page) == ["hand", "iot_stream", "used"], listed(page))

    asked.clear(); answer["yes"] = True
    pick(page, "used"); page.locator(BTN).click()
    page.locator("text=Nightly load").locator("visible=true").first.wait_for(timeout=10000)
    check("a volume a pipeline reads is refused with its name, without a question", not asked and "used" in listed(page), asked)

    pick(page, "hand"); page.locator(BTN).click()
    page.wait_for_function("() => !Alpine.$data(document.body).volumesList.some(v => v.name === 'hand')", timeout=10000)
    check("yes deletes it, another volume is shown", listed(page) == ["iot_stream", "used"] and page.evaluate("() => Alpine.$data(document.body).selectedVolume?.name") in ("iot_stream", "used"))

    admin = volumes_page("admin", "adminpassword123", width=390, height=844)
    check("the button fits a phone", admin.locator(BTN).bounding_box()["x"] + admin.locator(BTN).bounding_box()["width"] <= 390, admin.locator(BTN).bounding_box())
    admin.evaluate("async () => { for (const p of (await (await fetch('/api/autoloader/pipelines')).json()).pipelines) await fetch('/api/autoloader/pipelines/' + p.id, {method: 'DELETE'}); }")
    for _ in range(2):
        n = admin.evaluate("() => Alpine.$data(document.body).volumesList.length")
        admin.locator(BTN).click()
        admin.wait_for_function("n => Alpine.$data(document.body).volumesList.length < n", arg=n, timeout=10000)
    check("the last volume can go too", listed(admin) == [] and admin.evaluate("() => Alpine.$data(document.body).selectedVolume") is None)
    admin.wait_for_timeout(500)
    check("no JavaScript errors", not errs, errs)
    b.close()
print("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}")
sys.exit(1 if FAIL else 0)
