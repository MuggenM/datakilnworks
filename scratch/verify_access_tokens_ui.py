"""Access tokens and Postgres access in the browser (Playwright, /usr/bin/python3). Starts its own throwaway studio `atui` on 8144 with
PG_WIRE=on (locally with DOCKER_NETWORK=datakilnworks_default): admin/adminpassword123 and bob (role user, password userpass1234). The
gateway itself is not started: the test announces a certificate fingerprint to the studio as the gateway would, and signs in through
the studio's gateway route (/api/pgwire/login, with the gateway's token, from inside the container) to prove a token made in the
dialog works. GIT_UI_URL=<url> uses a studio prepared that way by hand.  python scratch/verify_access_tokens_ui.py"""
import json, os, sys, time
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow  # noqa: F401  (UI_SLOW scales the fixed sleeps on a CI runner)

FP = "5e" * 32
SETUP = """
from web import auth, pg_wire
auth.create_user("bob", "userpass1234", "Bob", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
req = urllib.request.Request("http://127.0.0.1:8891/api/pgwire/hello", method="POST", headers={"Content-Type": "application/json",
      pg_wire.TOKEN_HEADER: pg_wire.gateway_token()}, data=json.dumps({"fingerprint": "%s", "tls_names": ["pg.example.org"], "port": 5433}).encode())
urllib.request.urlopen(req, timeout=30).read()
""" % FP
if os.getenv("GIT_UI_URL"):
    BASE, STUDIO = _ui_studio.self_started("atui", 8144)
else:
    st = _ui_studio.Studio("atui", env={"PG_WIRE": "on"}, port=8144, network=os.getenv("DOCKER_NETWORK") or None)
    if not st.start():
        print("the throwaway studio did not start:\n" + st.logs()); st.stop(); sys.exit(1)
    import atexit
    atexit.register(st.stop)
    r = st.py(_ui_studio._PRELUDE + SETUP)
    if r.returncode != 0:
        print("preparing the studio failed:\n" + (r.stdout + r.stderr)[-2500:]); st.stop(); sys.exit(1)
    BASE, STUDIO = st.base, st
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def gateway_login(user, token):
    """What the gateway does when psql signs in: POST /api/pgwire/login with its own token (inside the studio's container)."""
    code = ("import json, urllib.request; from web import pg_wire\n"
            "req = urllib.request.Request('http://127.0.0.1:8891/api/pgwire/login', method='POST', headers={'Content-Type': 'application/json', "
            "pg_wire.TOKEN_HEADER: pg_wire.gateway_token()}, data=json.dumps({'user': %r, 'token': %r, 'catalog': 'warehouse', "
            "'application_name': 'psql', 'address': '198.51.100.20'}).encode())\n"
            "print(urllib.request.urlopen(req, timeout=30).read().decode())") % (user, token)
    r = STUDIO.py(code)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return {"ok": False, "raw": (r.stdout + r.stderr)[-400:]}


with sync_playwright() as p:
    b = p.chromium.launch()

    def session(user, pw):
        c = b.new_context(viewport={"width": 1500, "height": 1100})
        assert c.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": pw}).ok
        return c

    errs = []
    bctx = session("bob", "userpass1234")
    page = bctx.new_page()
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    page.goto(BASE, wait_until="networkidle")
    time.sleep(1)

    print("a user makes, sees and revokes their own tokens")
    page.locator("button[\\@click='userMenuOpen = !userMenuOpen']").first.click()
    page.locator("[data-testid=menu-tokens]:visible").click()
    dlg = page.locator("[data-testid=tokens-modal]")
    dlg.wait_for(state="visible", timeout=8000)
    page.wait_for_function("() => Alpine.$data(document.body).atok.loaded", timeout=8000)
    conn = dlg.locator("[data-testid=tokens-connection]")
    try:   # `loaded` is set before Alpine has written the values into the box: wait for them, not for the flag alone
        page.wait_for_function("(fp) => (document.querySelector('[data-testid=tokens-connection]')?.innerText || '').includes(fp)", arg=FP, timeout=10000)
    except Exception:
        pass
    check("connection details: host from the certificate, the user's name, the fingerprint",
          conn.is_visible() and "pg.example.org" in conn.inner_text() and "bob" in conn.inner_text() and FP in conn.inner_text(), conn.inner_text()[:400])
    check("...and a psql line with sslmode=require", 'psql "host=pg.example.org port=5433 dbname=warehouse user=bob sslmode=require"' in conn.inner_text())
    check("no tokens yet", "No tokens yet." in dlg.inner_text())

    dlg.locator("[data-testid=token-name]").fill("DBeaver")
    dlg.locator("[data-testid=token-days]").fill("30")
    dlg.locator("[data-testid=token-password]").fill("wrong-password")
    dlg.locator("[data-testid=token-create]").click()
    page.wait_for_function("() => !Alpine.$data(document.body).atok.busy && Alpine.$data(document.body).atok.error", timeout=8000)
    check("a wrong password: an error, no token", dlg.locator("[data-testid=tokens-error]").is_visible()
          and not dlg.locator("[data-testid=token-created]").is_visible(), dlg.locator("[data-testid=tokens-error]").inner_text())

    dlg.locator("[data-testid=token-password]").fill("userpass1234")
    dlg.locator("[data-testid=token-create]").click()
    dlg.locator("[data-testid=token-created]").wait_for(state="visible", timeout=8000)
    token = dlg.locator("[data-testid=token-value]").inner_text().strip()
    check("the new token is shown once", token.startswith("dkw_pat_") and len(token) > 40, token[:12])
    page.wait_for_function("() => Alpine.$data(document.body).atok.rows.length === 1", timeout=8000)
    row = dlg.locator("[data-testid=token-row]").first
    check("it is listed by name and hint, never in full", "DBeaver" in row.inner_text() and token[:12] in row.inner_text() and token not in row.inner_text(),
          row.inner_text())
    check("the password field is empty again", dlg.locator("[data-testid=token-password]").input_value() == "")
    r = gateway_login("bob", token)
    check("the token signs bob in on the gateway", r.get("ok") is True and r.get("user") == "bob", r)
    check("...but not as somebody else", gateway_login("admin", token).get("ok") is False)

    page.keyboard.press("Escape")
    time.sleep(0.4)
    check("closing the dialog forgets the token", page.evaluate("() => Alpine.$data(document.body).atok.created") == ""
          and token not in page.content())
    page.locator("button[\\@click='userMenuOpen = !userMenuOpen']").first.click()
    page.locator("[data-testid=menu-tokens]:visible").click()
    page.wait_for_function("() => Alpine.$data(document.body).atok.loaded && Alpine.$data(document.body).atok.rows.length === 1", timeout=8000)
    check("reopened: the token is not shown again", not dlg.locator("[data-testid=token-created]").is_visible() and token not in page.content())

    dlg.locator("[data-testid=token-name]").fill("script")
    dlg.locator("[data-testid=token-password]").fill("userpass1234")
    dlg.locator("[data-testid=token-create]").click()
    dlg.locator("[data-testid=token-created]").wait_for(state="visible", timeout=8000)
    token2 = dlg.locator("[data-testid=token-value]").inner_text().strip()
    page.wait_for_function("() => Alpine.$data(document.body).atok.rows.length === 2", timeout=8000)
    dlg.locator("[data-testid=token-row]:has-text('script') [data-testid=token-revoke]").click()
    page.wait_for_function("() => Alpine.$data(document.body).atok.rows.some(t => t.name === 'script' && t.state === 'revoked')", timeout=8000)
    check("bob revokes a token: listed as revoked", "revoked" in dlg.locator("[data-testid=token-row]:has-text('script')").inner_text())
    check("...and it no longer signs in", gateway_login("bob", token2).get("ok") is False)
    check("the other one still does", gateway_login("bob", token).get("ok") is True)

    print("an administrator: one account's tokens, the gateway's state and sessions")
    actx = session("admin", "adminpassword123")
    apage = actx.new_page()
    apage.on("pageerror", lambda e: errs.append(str(e)))
    apage.on("dialog", lambda d: d.accept())
    apage.goto(BASE, wait_until="networkidle")
    time.sleep(1)
    apage.evaluate("async () => { await Alpine.$data(document.body).openSettingsModal(); }")
    apage.locator("[data-testid=settings-tab-pg]").click()
    apage.wait_for_function("() => Alpine.$data(document.body).pgAdm.data", timeout=8000)
    pg = apage.locator("[data-testid=settings-pg]")
    check("Settings > Postgres access: on, reporting, with the fingerprint",
          "on, the gateway is reporting" in pg.inner_text() and FP in pg.locator("[data-testid=pg-fingerprint]").inner_text(), pg.inner_text()[:400])
    rows = pg.locator("[data-testid=pg-session-row]")
    check("the open sessions are listed, with a masked address", rows.count() >= 1 and "bob" in rows.first.inner_text()
          and "198.51.100.20" not in pg.inner_text(), pg.inner_text()[:500])
    n_before = rows.count()
    rows.first.locator("[data-testid=pg-session-end]").click()
    apage.wait_for_function(f"() => !Alpine.$data(document.body).pgAdm.busy && Alpine.$data(document.body).pgAdm.data.sessions.length === {n_before - 1}",
                            timeout=8000)
    check("ending a session removes it", pg.locator("[data-testid=pg-session-row]").count() == n_before - 1)
    apage.evaluate("() => { Alpine.$data(document.body).showSettingsModal = false; }")

    apage.evaluate("async () => { await Alpine.$data(document.body).openIamModal(); }")
    apage.locator("tr:has-text('bob') [data-testid=user-tokens]:visible").first.click()
    udlg = apage.locator("[data-testid=user-tokens-modal]")
    udlg.wait_for(state="visible", timeout=8000)
    apage.wait_for_function("() => Alpine.$data(document.body).utok.rows.length === 2", timeout=8000)
    check("IAM: bob's tokens with their state and last use, never the token", "DBeaver" in udlg.inner_text() and "script" in udlg.inner_text()
          and "last used" in udlg.inner_text() and token not in apage.content(), udlg.inner_text()[:400])
    udlg.locator("[data-testid=user-tokens-revoke]").click()
    apage.wait_for_function("() => !Alpine.$data(document.body).utok.busy && Alpine.$data(document.body).utok.rows.every(t => t.state !== 'active')",
                            timeout=8000)
    check("revoke every token: none active", all("revoked" in udlg.locator("[data-testid=user-token-row]").nth(i).inner_text()
                                                 for i in range(udlg.locator("[data-testid=user-token-row]").count())))
    check("...and bob's token no longer signs in", gateway_login("bob", token).get("ok") is False)

    print("roles without tokens")
    check("a user cannot list another's tokens", bctx.request.get(f"{BASE}/api/users/1/tokens").status in (401, 403))
    check("no JavaScript errors", not errs, errs[:3])
    b.close()

if FAIL and STUDIO:
    print(STUDIO.logs())
print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
