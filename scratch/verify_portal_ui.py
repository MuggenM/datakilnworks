#!/usr/bin/env python3
"""The supplier portal end to end (Playwright, host /usr/bin/python3): a throwaway studio (`puistudio`, localhost:8123) and portal
(`puiportal`, localhost:8124) on one shared warehouse volume. An admin creates an audience, invites a supplier and prepares a dataset
in the studio and releases an app with the "Release to audience" button; an approver (a second account, release_approver) approves it in the studio with a GDPR reference; the supplier enrols
through the link on the portal with Chromium's virtual authenticator, sees only the released app, changes a parameter, sees the as-of
time and downloads a CSV whose formula-like cell is escaped; an HTML payload in a title and a cell renders as text (no dialog, no
element, no CSP violation); after the admin withdraws the release the app is gone and its query refused; the supplier's session is
nobody on the studio. Removes its containers and volume. DOCKER_NETWORK is honoured (locally: datakilnworks_default)."""
import json, os, re, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUDIO, PORTAL = "http://localhost:8123", "http://localhost:8124"
IMAGE = os.getenv("CI_IMAGE", "localspark-lakehouse-notebook")
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
XSS = "<img src=x onerror=alert(1)>"
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
NET = os.getenv("DOCKER_NETWORK") or "pui_net"


def cleanup():
    for c in ("puistudio", "puiportal"):
        sh("docker", "rm", "-f", c)
    sh("docker", "volume", "rm", "-f", "pui_wh", "pui_sec", "pui_cmp", "pui_pst", "pui_pub")
    if not os.getenv("DOCKER_NETWORK"):
        sh("docker", "network", "rm", "pui_net")


def py(code):
    r = sh("docker", "exec", "-w", "/workspace", "puistudio", "python", "-c", "import sys; sys.path.insert(0, '/workspace')\n" + code)
    if r.returncode != 0:
        print("    exec failed:", (r.stdout + r.stderr)[-1500:])
    return r


cleanup()
if not os.getenv("DOCKER_NETWORK"):
    sh("docker", "network", "create", "pui_net")
common = ["--network", NET, "-v", "pui_wh:/workspace/warehouse", "-v", f"{ROOT}/web:/workspace/web", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse",
          "-v", "pui_pst:/workspace/portal-state", "-e", "DKW_PORTAL_STATE_DIR=/workspace/portal-state",
          "-e", f"PORTAL_PUBLIC_URL={PORTAL}", "-e", f"STUDIO_PUBLIC_URL={STUDIO}", "-e", "WH_STARTER_ENDPOINT=http://127.0.0.1:9", "-e", "WH_ANALYTICS_ENDPOINT=http://127.0.0.1:9",
          "-e", "WH_ETL_ENDPOINT=http://127.0.0.1:9", "-e", "CONTROLLER_URL=http://127.0.0.1:9"]
# the compose layout: keys in pui_sec with auth.db in its accounts/ subfolder, compute keys in pui_cmp, the portal's store in pui_pst, what the
# studio publishes for the portal in pui_pub
studio_only = ["-v", "pui_sec:/workspace/secrets", "-e", "DKW_SECRETS_DIR=/workspace/secrets", "-e", "DKW_ACCOUNTS_DIR=/workspace/secrets/accounts",
               "-v", "pui_cmp:/workspace/compute-secrets", "-e", "DKW_COMPUTE_SECRETS_DIR=/workspace/compute-secrets",
               "-v", "pui_pub:/workspace/portal-data", "-e", "DKW_PORTAL_DATA_DIR=/workspace/portal-data"]
r = sh("docker", "run", "--rm", "--name", "puistudio", *common, *studio_only, "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", IMAGE, "python", "-m", "web.init")
check("the init container succeeds, as in compose", r.returncode == 0, (r.stdout + r.stderr)[-1500:])
r = sh("docker", "run", "-d", "--name", "puistudio", "-p", "127.0.0.1:8123:8891", *common, *studio_only, "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}",
       IMAGE, "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
check("the studio container starts", r.returncode == 0, r.stderr[-300:])
try:
    for _ in range(120):
        if sh("curl", "-s", "-o", "/dev/null", "-f", f"{STUDIO}/healthz").returncode == 0 and \
                sh("docker", "exec", "puistudio", "python", "-c", "import sqlite3;sqlite3.connect('/workspace/secrets/accounts/auth.db').execute('select 1 from users')").returncode == 0 and \
                sh("docker", "exec", "puistudio", "test", "-f", "/workspace/portal-data/published.json").returncode == 0:
            break
        time.sleep(1)
    time.sleep(2)
    # The portal runs locked down like the compose service (security check P2 + its own store, 2026-12-07): no capabilities, no new
    # privileges, a read-only root (temp files and DuckDB's downloaded extensions in tmpfs), its own user, its code read-only, as warehouse only
    # the folder the studio publishes and the released copies (both read-only), its own store writable, governance_salt from its shared/.
    portal_common = [a.replace("pui_wh:/workspace/warehouse", "pui_pub:/workspace/warehouse:ro").replace(f"{ROOT}/web:/workspace/web", f"{ROOT}/web:/workspace/web:ro")
                     for a in common]
    r = sh("docker", "run", "-d", "--name", "puiportal", "-p", "127.0.0.1:8124:8000", *portal_common,
           "--mount", "type=volume,src=pui_wh,dst=/workspace/warehouse/.portal,volume-subpath=.portal,readonly", "--user", "29998:29998", "-e", "HOME=/home/portal", "-e", "DKW_COMPUTE_SECRETS_DIR=/workspace/portal-state/shared", "-e", "DKW_STUDIO_DATA_READONLY=true",
           "--read-only", "--tmpfs", "/tmp:size=256m", "--tmpfs", "/home/portal:size=512m,exec,uid=29998,gid=29998,mode=0700", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges:true", "--pids-limit", "1024",
           "-e", "WEBAUTHN_RP_ID=localhost", "-e", f"WEBAUTHN_ORIGINS={PORTAL}",
           IMAGE, "python", "-m", "uvicorn", "web.portal:portal", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-server-header")
    check("the portal container starts", r.returncode == 0, r.stderr[-300:])
    for _ in range(60):
        if sh("curl", "-s", "-o", "/dev/null", "-f", f"{PORTAL}/").returncode == 0:
            break
        time.sleep(1)
    w = lambda path: sh("docker", "exec", "puiportal", "sh", "-c", f"touch {path} && rm -f {path}").returncode == 0
    check("the portal cannot change its code", not w("/workspace/web/.probe"))
    check("...nor the warehouse's tables", not w("/workspace/warehouse/.probe"))
    check("...nor its own root file system", not w("/usr/local/.probe"))
    check("...nor .metadata (jobs, dashboards, masks)", not w("/workspace/warehouse/.metadata/.probe"))
    inside = sh("docker", "exec", "puiportal", "sh", "-c", "id -u; ls -A /workspace /workspace/warehouse /workspace/warehouse/.metadata /workspace/portal-state/shared 2>&1").stdout
    check("...it runs as its own user and sees no table, key or database of the studio's", inside.startswith("29998") and "secrets" not in inside and "accounts" not in inside
          and "dbo" not in inside and "history.db" not in inside and "published.json" in inside and "governance_salt" in inside, inside)
    check("...and writes only its own store", w("/workspace/portal-state/.probe"))
    hdr = sh("curl", "-s", "-D", "-", "-o", "/dev/null", f"{PORTAL}/").stdout.lower()
    check("no Server header names the software", "\nserver:" not in hdr, hdr[:300])
    r = py(f"""
import os, sqlite3, pyarrow as pa
from deltalake import write_deltalake
from web import auth, groups, portal_admin
c = auth.get_db_connection(); c.execute('UPDATE users SET must_change_password = 0'); c.commit(); c.close()
auth.create_user('appr', 'approverpw1', 'Approver', role='release_approver')
t = groups.create_group('release approvers', '', 'admin'); portal_admin.set_approver_team(t['id'], 'admin')
groups.add_members(t['id'], [auth.get_user_by_username('appr')['id']], 'admin')
from web.governance import policies
policies.create_policy({{'name': 'some other column', 'tag_key': 'pii', 'mask_type': 'null'}}, 'admin')    # any policy makes every supplier's query a governed one
os.makedirs('/workspace/warehouse/dbo', exist_ok=True)
write_deltalake('/workspace/warehouse/dbo/orders', pa.table({{'id': [1, 2, 3, 4], 'amount': [10.0, 20.0, 30.0, 40.0], 'note': ['=1+1', {XSS!r}, 'plain', 'other']}}))
""")
    check("seeded an approver, the approver team and a source table", r.returncode == 0)

    with sync_playwright() as p:
        b = p.chromium.launch()
        DIALOGS, CSP = [], []

        def context(dialog_answer=None):
            ctx = b.new_context(viewport={"width": 1500, "height": 1000}, accept_downloads=True)
            page = _ui_slow.apply(ctx.new_page())
            page.on("console", lambda m: CSP.append(m.text[:200]) if "Content Security Policy" in m.text or "Refused to" in m.text else None)
            if dialog_answer is None:
                page.on("dialog", lambda d: (DIALOGS.append(d.message), d.dismiss()))
            else:
                page.on("dialog", lambda d: d.accept(dialog_answer) if d.type == "prompt" else d.accept())
            return ctx, page

        # ---------------- the admin prepares
        print("the admin prepares the release in the studio")
        actx, ap = context(dialog_answer="contract ended")
        check("the admin signs in", actx.request.post(f"{STUDIO}/api/auth/login", data={"username": "admin", "password": "adminpassword123"}).ok)
        ap.goto(STUDIO, wait_until="networkidle")
        ap.click("[data-testid=nav-portal]"); ap.wait_for_selector("[data-testid=portal-admin-view]", state="visible")
        ap.fill("[data-testid=portal-new-audience]", "supplier_acme"); ap.click("[data-testid=portal-create-audience]")
        ap.wait_for_selector("[data-audience=supplier_acme]", timeout=15000)
        check("the audience appears", ap.locator("[data-audience=supplier_acme]").count() == 1)
        r = py("from web import groups\ng = next(x for x in groups.list_groups() if x['name'] == 'supplier_acme')\ngroups.grant('table', 'warehouse.dbo.orders', 'group:' + g['id'], 'SELECT', 'admin')")
        check("(granted the audience SELECT on the source table)", r.returncode == 0)
        ap.fill("[data-testid=portal-invite-input-supplier_acme]", "jan.acme"); ap.click("[data-testid=portal-invite-supplier_acme]")
        ap.wait_for_selector("[data-testid=portal-link]", state="visible", timeout=15000)
        link = ap.inner_text("[data-testid=portal-link]").strip()
        check("the invitation shows a one-time link on the portal's address", link.startswith(PORTAL + "/?enroll="), link)
        ap.fill("[data-testid=portal-ds-name]", "orders")
        ap.fill("[data-testid=portal-ds-sql]", "SELECT id, amount, note FROM warehouse.dbo.orders")
        ap.fill("[data-testid=portal-ds-columns]", "id, amount, note")
        ap.check("[data-testid=portal-ds-downloadable]"); ap.click("[data-testid=portal-ds-save]")
        ap.wait_for_selector("[data-dataset=orders]", timeout=15000)
        ap.click("[data-dataset=orders] [data-testid=portal-ds-submit]")
        ap.wait_for_function("() => { const e = document.querySelector('[data-dataset=orders] [data-testid=portal-ds-state]'); return e && e.textContent.trim() === 'pending_review'; }", timeout=30000)
        check("the dataset is submitted for review", ap.inner_text("[data-dataset=orders] [data-testid=portal-ds-state]").strip() == "pending_review")
        r = py(f"""
from web import dashboard_apps
spec = {{'parameters': [{{'id': 'min_amount', 'type': 'number', 'label': 'Minimum amount'}}], 'pages': [{{'id': 'p1', 'title': 'Orders'}}],
        'widgets': [{{'type': 'kpi', 'title': 'Orders', 'page': 'p1', 'query': 'SELECT count(*) AS n FROM ds.orders WHERE (:min_amount IS NULL OR amount >= :min_amount)'}},
                    {{'type': 'table', 'title': 'Lines ' + {XSS!r}, 'page': 'p1', 'query': 'SELECT id, amount, note FROM ds.orders WHERE (:min_amount IS NULL OR amount >= :min_amount) ORDER BY id'}},
                    {{'type': 'text', 'title': 'About', 'page': 'p1', 'markdown': '**Weekly** figures ' + {XSS!r}}}]}}
d = dashboard_apps.materialize(spec, 'ACME orders ' + {XSS!r}, 'For ACME', 'admin'); dashboard_apps._save_new(d, 'admin')
print(d['id'])
""")
        app_id = r.stdout.strip().splitlines()[-1] if r.returncode == 0 else ""
        check("(an app over ds.orders exists, not released yet)", app_id.startswith("dash_"), r.stdout[-200:])
        row = f"[data-portal-app={app_id}]"
        status = lambda: ap.inner_text(f"{row} [data-testid=portal-app-status]")
        dlg = "[data-testid=app-release-dlg]"

        def save_release():
            ap.click("[data-testid=app-release-save]"); ap.wait_for_selector(dlg, state="hidden", timeout=15000)

        # the button on the app's card under Apps (admins)
        ap.evaluate("() => { const d = Alpine.$data(document.querySelector('[x-data]')); d.currentView = 'apps'; d.loadApps(); }")
        card = ap.locator("[data-testid=dash-app-card]", has_text="ACME orders")
        card.wait_for(state="visible", timeout=15000)
        card.locator("[data-testid=dash-app-release]").click()
        ap.wait_for_selector(dlg, state="visible", timeout=15000)
        box = ap.locator(f"{dlg} [data-release-audience=supplier_acme]")
        box.wait_for(state="visible", timeout=15000)
        check("the dialog offers the audience, not ticked, and the name's HTML stays text", not box.is_checked() and XSS in ap.inner_text(dlg) and ap.locator(f"{dlg} img").count() == 0)
        ap.route("**/api/portal/apps/*", lambda rt: rt.fulfill(status=400, content_type="application/json", body='{"detail": "refused because"}') if rt.request.method == "PUT" else rt.continue_())
        box.check(); ap.click("[data-testid=app-release-save]")
        ap.wait_for_function("() => document.querySelector('[data-testid=app-release-error]')?.textContent.includes('refused because')", timeout=8000)
        check("a refused release keeps the dialog open with the reason", ap.locator(dlg).is_visible())
        ap.unroute("**/api/portal/apps/*")
        save_release()
        ap.click("[data-testid=nav-portal]"); ap.wait_for_selector(row, state="visible", timeout=15000)
        ap.wait_for_function("(s) => document.querySelector(s)?.textContent.includes('orders')", arg=f"{row} [data-testid=portal-app-status]", timeout=15000)
        check("the Supplier portal page lists the app, and says it waits for the dataset", "supplier_acme" in status() and "pending_review" in status(), status())

        # ---------------- the user list shows every role as it is (it showed a supplier and an approver as "Admin")
        print("the user list shows the portal's roles")
        ap.evaluate("() => { Alpine.$data(document.querySelector('[x-data]')).openIamModal(); }")
        role = lambda u: ap.evaluate("(u) => { const e = [...document.querySelectorAll('tr')].find(r => r.textContent.includes('@' + u))?.querySelector('select'); "
                                     "return e ? {value: e.value, text: (e.selectedOptions[0] || {}).textContent || '', disabled: e.disabled} : null; }", u)
        ap.wait_for_function("() => [...document.querySelectorAll('tr')].some(r => r.textContent.includes('@jan.acme') && r.querySelector('select'))", timeout=15000)
        got = role("appr")
        check("an approver is shown as an approver", got and got["value"] == "release_approver" and "Approver" in got["text"], got)
        got = role("jan.acme")
        check("a supplier is shown as a supplier, and its role cannot be changed", got and got["value"] == "external" and "Supplier" in got["text"] and got["disabled"], got)
        check("the create-user form offers the approver role, never the supplier role", ap.evaluate(
            "() => { const o = [...document.querySelectorAll('select[x-model=\"newUserData.role\"] option')].map(x => x.value); return o.includes('release_approver') && !o.includes('external'); }"))
        ap.route("**/api/users/*", lambda rt: rt.fulfill(status=400, content_type="application/json", body='{"detail": "refused"}') if rt.request.method == "PUT" else rt.continue_())
        ap.evaluate("() => { const e = [...document.querySelectorAll('tr')].find(r => r.textContent.includes('@appr')).querySelector('select'); e.value = 'user'; e.dispatchEvent(new Event('change')); }")
        try:
            ap.wait_for_function("() => [...document.querySelectorAll('tr')].find(r => r.textContent.includes('@appr')).querySelector('select').value === 'release_approver'", timeout=8000)
        except Exception:
            pass
        got = role("appr")
        check("a refused role change puts the menu back to the real role", got and got["value"] == "release_approver", got)
        ap.unroute("**/api/users/*")
        ap.evaluate("() => { const d = Alpine.$data(document.querySelector('[x-data]')); d.iamTab = 'groups'; return d.loadGroups(); }")
        def pick(name):
            ap.evaluate("(n) => { const d = Alpine.$data(document.querySelector('[x-data]')); return d.selectGroup(d.groupsList.find(g => g.name === n)); }", name)
            ap.wait_for_function("(n) => document.querySelector('[data-testid=group-name]')?.value === n", arg=name, timeout=8000)
        pick("supplier_acme")
        try:
            ap.wait_for_selector("[data-testid=group-audience-note]", state="visible", timeout=8000)
        except Exception:
            pass
        check("an audience has no Delete group button in IAM, but a pointer to the Supplier portal page",
              not ap.locator("[data-testid=group-delete]").is_visible() and ap.locator("[data-testid=group-audience-note]").is_visible())
        pick("release approvers")
        try:
            ap.wait_for_selector("[data-testid=group-delete]", state="visible", timeout=8000)      # Alpine hides at once but shows in a later task
        except Exception:
            pass
        check("an ordinary group keeps the button", ap.locator("[data-testid=group-delete]").is_visible() and not ap.locator("[data-testid=group-audience-note]").is_visible())
        ap.evaluate("() => { Alpine.$data(document.querySelector('[x-data]')).showIamModal = false; }")

        # ---------------- the approver approves
        print("the approver approves in the studio")
        rctx, rp = context(dialog_answer="")
        check("the approver signs in", rctx.request.post(f"{STUDIO}/api/auth/login", data={"username": "appr", "password": "approverpw1"}).ok)
        rp.goto(STUDIO, wait_until="networkidle")
        rp.wait_for_selector("[data-testid=portal-releases-view]", state="visible", timeout=15000)
        check("the approver lands on the Releases view with only that in the navigation",
              rp.locator("[data-testid=approver-nav]").is_visible() and not rp.locator("[data-testid=nav-portal]").is_visible())
        pill = rp.locator('button[\\@click="userMenuOpen = !userMenuOpen"]').inner_text().split()
        check("the approver's badge says APPROVER, not USER", "APPROVER" in pill and "USER" not in pill, pill)
        rp.wait_for_selector("[data-release=orders]", timeout=15000); rp.click("[data-release=orders]")
        rp.wait_for_selector("[data-testid=release-profile]", state="visible")
        prof = rp.inner_text("[data-testid=release-profile]")
        check("the review shows the profile's columns", all(c in prof for c in ("id", "amount", "note")), prof[:200])
        check("approve is disabled without a GDPR reference", rp.locator("[data-testid=release-approve]").is_disabled())
        rp.fill("[data-testid=release-gdpr]", "GDPR-2026-014"); rp.click("[data-testid=release-approve]")
        rp.wait_for_function("() => !document.querySelector('[data-release=orders]')", timeout=15000)
        check("after approving, the release leaves the review list", rp.locator("[data-release=orders]").count() == 0)
        state = ""
        for _ in range(120):
            ds = actx.request.get(f"{STUDIO}/api/portal/datasets").json().get("datasets", [])
            state = ds[0]["state"] if ds else ""
            if state == "published":
                break
            time.sleep(1)
        check("the first build publishes the copy", state == "published", state)
        rp.click("[data-testid=release-tab-reports]")
        rp.wait_for_selector("[data-testid=report-since]", timeout=15000)
        since = rp.inner_text("[data-testid=report-since]").strip()
        check("the reports show 'since' as an ISO date and time", re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", since) is not None, since)

        # ---------------- the release again, now from the Supplier portal page
        print("the admin takes the app off the portal and releases it again")
        note = "[data-dataset=orders] [data-testid=portal-ds-unshown]"
        ap.click("[data-testid=portal-refresh]")
        ap.wait_for_function("(s) => document.querySelector(s)?.textContent.includes('Visible')", arg=f"{row} [data-testid=portal-app-status]", timeout=15000)
        check("once the dataset is published the app shows as visible, and the dataset has no note", "supplier_acme" in status() and not ap.locator(note).is_visible(), status())
        ap.click(f"{row} [data-testid=portal-app-release]"); box.wait_for(state="visible", timeout=15000)
        check("the dialog opens with the released audience ticked", box.is_checked())
        box.uncheck(); save_release()
        ap.wait_for_selector(note, state="visible", timeout=15000)
        check("a published dataset that no app shows says so", "supplier" in ap.inner_text(note).lower(), ap.inner_text(note))
        check("...and the app shows as not released", "Not released" in status(), status())
        ap.screenshot(path=f"{ART}/portal_admin_unreleased.png")
        ap.click(f"{row} [data-testid=portal-app-release]"); box.wait_for(state="visible", timeout=15000)
        box.check(); ap.screenshot(path=f"{ART}/portal_release_dialog.png"); save_release()
        ap.wait_for_function("(s) => document.querySelector(s)?.textContent.includes('Visible')", arg=f"{row} [data-testid=portal-app-status]", timeout=15000)
        check("released again: visible, and the note is gone", not ap.locator(note).is_visible())

        # ---------------- the studio previews the ds. widgets
        print("the admin previews the app in the studio")
        py("from web import portal_admin; portal_admin.create_audience('supplier_other', 'Other', 'admin')")
        ap.evaluate("(id) => Alpine.$data(document.querySelector('[x-data]')).openDashboardApp(id)", app_id)
        sel = "[data-testid=portal-preview-audience]"
        ap.wait_for_selector("[data-testid=portal-preview-bar]", state="visible", timeout=20000)
        ap.wait_for_function("() => [...document.querySelectorAll('td')].some(e => e.offsetParent && e.textContent.includes('onerror'))", timeout=20000)
        chosen = lambda: ap.evaluate("(s) => document.querySelector(s).selectedOptions[0].textContent", sel)
        check("the studio shows the ds. data, for the audience the app is released to", chosen() == "supplier_acme", chosen())
        check("...a cell's HTML stays text", ap.locator("td img").count() == 0)
        check("...without export buttons on those widgets", not any(e.is_visible() for e in ap.locator("[data-testid=widget-export]").all()))
        ap.screenshot(path=f"{ART}/portal_studio_preview.png")
        ap.select_option(sel, label="supplier_other")
        ap.wait_for_function("() => [...document.querySelectorAll('span')].some(e => e.offsetParent && e.textContent.includes('supplier_other has no dataset named orders'))", timeout=20000)
        check("another audience can be picked; without the dataset the widget says so", chosen() == "supplier_other", chosen())
        ap.screenshot(path=f"{ART}/portal_studio_preview_other.png")
        ap.select_option(sel, label="supplier_acme")
        ap.wait_for_function("() => [...document.querySelectorAll('td')].some(e => e.offsetParent && e.textContent.includes('onerror'))", timeout=20000)
        ap.evaluate("() => { const d = Alpine.$data(document.querySelector('[x-data]')); d.openAddWidgetModal(); d.widgetForm.type = 'table'; d.widgetForm.query = 'SELECT id, amount FROM ds.orders'; }")
        ap.get_by_text("Test & Infer Columns").click()
        ap.wait_for_function("() => { const r = Alpine.$data(document.querySelector('[x-data]')).widgetTestResult; return r && r.success && r.columns.map(c => c.name).join() === 'id,amount'; }", timeout=20000)
        check("Test & Infer Columns works on ds.", True)
        ap.evaluate("() => { Alpine.$data(document.querySelector('[x-data]')).showAddWidgetModal = false; }")
        ap.click("[data-testid=nav-portal]"); ap.wait_for_selector(row, state="visible", timeout=15000)

        # ---------------- the supplier
        print("the supplier enrols on the portal and looks at the data")
        sctx, sp = context()
        cdp = sctx.new_cdp_session(sp); cdp.send("WebAuthn.enable")
        cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {"protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True,
                                                                  "isUserVerified": True, "automaticPresenceSimulation": True}})
        sp.goto(link, wait_until="networkidle")
        sp.wait_for_selector("#enroll", state="visible", timeout=15000)
        check("the link opens the passkey set-up for the supplier", "jan.acme" in sp.inner_text("#enroll-for"))
        check("...and the token leaves the address bar", "enroll=" not in sp.url, sp.url)
        sp.click("#enroll-btn")
        sp.wait_for_selector("[data-testid=app-list] [data-app]", timeout=20000)
        check("enrolment signs the supplier in", "Signed in as" in sp.inner_text("[data-testid=who]"))
        check("the header shows the organisation", sp.inner_text("[data-testid=org]").strip() == "supplier_acme", sp.inner_text("[data-testid=org]"))
        apps = sp.locator("[data-testid=app-list] [data-app]")
        check("exactly the released app is listed", apps.count() == 1 and apps.first.get_attribute("data-app") == app_id)
        check("its name with the HTML payload shows as text", XSS in apps.first.inner_text())
        apps.first.click(); sp.wait_for_selector("[data-testid=app-view]", state="visible")
        sp.wait_for_function("() => document.querySelectorAll('[data-widget] [data-asof]').length === 2", timeout=20000)
        check("the app title is text, not markup", XSS in sp.inner_text("#app-title"))
        style = sp.evaluate(f"async () => (await (await fetch('/portal/api/apps/{app_id}')).json()).app.style")
        check("the app carries the colours published for it (today's by default)", style == {"accent": "#6366f1", "palette": [
            "#6366f1", "#38bdf8", "#34d399", "#f472b6", "#fbbf24", "#a78bfa", "#fb923c", "#2dd4bf", "#f87171", "#4ade80",
            "#818cf8", "#60a5fa", "#a3e635", "#e879f9", "#f59e0b"]}, style)
        check("each data widget shows the copy's as-of time", sp.locator("[data-widget] [data-asof]").count() == 2)
        asof = sp.locator("[data-widget] [data-asof]").first.inner_text().strip() if sp.locator("[data-widget] [data-asof]").count() else ""
        check("...as an ISO date and time", re.fullmatch(r"Data as of \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", asof) is not None, asof)
        rows = sp.locator("[data-widget] table tbody tr")
        check("the table shows the four rows", rows.count() == 4, rows.count())
        cells = sp.locator("[data-widget] table td").all_inner_texts()
        check("the HTML payload in a cell renders as text", XSS in cells, cells)
        check("no element came from a payload (no img anywhere in the app)", sp.locator("#app img").count() == 0)
        check("the text block renders bold as an element and the payload as text", sp.locator(".text-block strong").count() == 1 and XSS in sp.inner_text(".text-block"))
        sp.fill("[data-param=min_amount]", "30"); sp.dispatch_event("[data-param=min_amount]", "change")
        sp.wait_for_function("() => document.querySelectorAll('[data-widget] table tbody tr').length === 2", timeout=15000)
        check("changing the parameter re-queries the widgets", rows.count() == 2 and sp.inner_text("[data-widget] .kpi").strip() == "2")
        sp.fill("[data-param=min_amount]", ""); sp.dispatch_event("[data-param=min_amount]", "change")
        sp.wait_for_function("() => document.querySelectorAll('[data-widget] table tbody tr').length === 4", timeout=15000)
        with sp.expect_download() as dl:
            sp.locator("[data-widget]:has(table) [data-download=csv]").click()
        csv_text = open(dl.value.path(), encoding="utf-8").read()
        check("the CSV download escapes the formula-like cell", "'=1+1" in csv_text and "\n=1+1" not in csv_text, csv_text[:200])
        sp.screenshot(path=f"{ART}/portal_app.png")
        check("no dialog opened (no script ran from a payload)", not DIALOGS, DIALOGS)
        check("no Content-Security-Policy violation on the portal", not CSP, CSP)

        # ---------------- withdrawal
        print("the admin withdraws the release")
        ap.reload(wait_until="networkidle"); ap.click("[data-testid=nav-portal]")
        ap.wait_for_selector("[data-dataset=orders] [data-testid=portal-ds-withdraw]", state="visible", timeout=15000)
        ap.click("[data-dataset=orders] [data-testid=portal-ds-withdraw]")
        ap.wait_for_function("() => { const e = document.querySelector('[data-dataset=orders] [data-testid=portal-ds-state]'); return e && e.textContent.trim() === 'withdrawn'; }", timeout=15000)
        check("the admin sees the release withdrawn", ap.inner_text("[data-dataset=orders] [data-testid=portal-ds-state]").strip() == "withdrawn")
        data = sp.evaluate(f"async () => {{ const a = (await (await fetch('/portal/api/apps/{app_id}')).json()).app; if (!a) return 'gone'; const w = a.widgets.find(x => x.type === 'table'); "
                           f"return (await fetch('/portal/api/apps/{app_id}/widgets/' + w.id + '/query', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: '{{}}'}})).status; }}")
        check("from that moment no data is answered", data in ("gone", 404, 503), data)
        t0 = time.time()
        while time.time() - t0 < 10:                            # the studio publishes the change within a second or so
            sp.goto(PORTAL, wait_until="networkidle")
            sp.wait_for_selector("#home", state="visible")
            if sp.locator("[data-testid=app-list] [data-app]").count() == 0:
                break
            time.sleep(0.5)
        check("within seconds the app is gone after a reload", sp.locator("[data-testid=app-list] [data-app]").count() == 0, round(time.time() - t0, 1))
        st = sp.evaluate(f"async () => (await fetch('/portal/api/apps/{app_id}/widgets/x/query', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: '{{}}'}})).status")
        check("...and its queries are refused", st in (404, 503), st)

        # ---------------- the studio stops publishing
        print("the portal without a current publication")
        sh("docker", "pause", "puistudio")
        sh("docker", "run", "--rm", "-v", "pui_pub:/d", IMAGE, "python", "-c", "import json; p = '/d/published.json'; d = json.load(open(p)); d['at'] -= 3600; json.dump(d, open(p, 'w'))")
        sp.goto(PORTAL, wait_until="networkidle")
        sp.wait_for_function("() => { const e = document.querySelector('#error'); return e && !e.hidden && e.textContent.includes('being updated'); }", timeout=10000)
        check("with old data the page says it is being updated", "being updated" in sp.inner_text("#error"))
        sp.screenshot(path=f"{ART}/portal_being_updated.png")
        sh("docker", "unpause", "puistudio")
        for _ in range(20):
            if sp.evaluate("async () => (await fetch('/portal/api/me')).status") == 200:
                break
            time.sleep(0.5)
        check("...and works again by itself, still signed in", sp.evaluate("async () => (await fetch('/portal/api/me')).status") == 200)

        # ---------------- the supplier on the studio
        print("the supplier's session on the studio")
        sp.goto(STUDIO, wait_until="networkidle"); time.sleep(1)
        authed = sp.evaluate("() => { try { return Alpine.$data(document.body).isAuthenticated; } catch (e) { return 'n/a'; } }")
        check("the studio shows the supplier the sign-in page (not signed in)", authed is False, authed)
        codes = sp.evaluate("async () => Promise.all(['/api/catalogs', '/api/users', '/api/portal/review'].map(async (u) => (await fetch(u)).status))")
        check("every studio /api call is 401 for the supplier", codes == [401, 401, 401], codes)
        b.close()
except Exception as exc:
    import traceback
    traceback.print_exc()
    FAIL.append("the script crashed")
    for c in ("puistudio", "puiportal"):
        r = sh("docker", "logs", "--tail", "30", c); print(f"--- {c} log tail"); print((r.stdout + r.stderr)[-3000:])
finally:
    cleanup()
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
    sys.exit(1 if FAIL else 0)
