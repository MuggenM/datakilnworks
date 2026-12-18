#!/usr/bin/env python3
"""Email settings form (Playwright, host /usr/bin/python3): encryption choice, optional login, login name and CA certificate are
saved and shown again; a login without encryption is flagged in the form and refused on save with the reason; a bad CA
certificate is refused with the reason; the password is never shown back. Throwaway studio `emui` on port 8131.
ARTIFACT_DIR receives screenshots."""
import json, os, subprocess, sys, time
from playwright.sync_api import sync_playwright
import _ui_slow
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); BASE = "http://localhost:8131"
ART = os.getenv("ARTIFACT_DIR", "/tmp/dkw_shots"); os.makedirs(ART, exist_ok=True)
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c: FAIL.append(n)
sh = lambda *a: subprocess.run(a, capture_output=True, text=True)
sh("docker", "rm", "-f", "emui")
sh("docker", "run", "-d", *(["--network", os.environ["DOCKER_NETWORK"]] if os.getenv("DOCKER_NETWORK") else []), "--name", "emui", "-p", "127.0.0.1:8131:8891",
   "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace", "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "CONTROLLER_URL=",
   "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}", "localspark-lakehouse-notebook",
   "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
try:
    for _ in range(90):
        if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0: break
        time.sleep(1)
    r = sh("docker", "exec", "emui", "python", "-c",
           "import sys;sys.path.insert(0,'/workspace');from web import auth;c=auth.get_db_connection();c.execute('UPDATE users SET must_change_password=0');c.commit()")
    check("admin is ready", r.returncode == 0, r.stderr[-300:])
    r = sh("docker", "exec", "emui", "python", "-c",          # a real self-signed CA certificate, made in the image
           "import datetime as d;from cryptography import x509;from cryptography.x509.oid import NameOID as N;"
           "from cryptography.hazmat.primitives import hashes,serialization as s;from cryptography.hazmat.primitives.asymmetric import ec;"
           "k=ec.generate_private_key(ec.SECP256R1());n=x509.Name([x509.NameAttribute(N.COMMON_NAME,'Home mail CA')]);t=d.datetime.now(d.timezone.utc);"
           "c=x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key()).serial_number(1).not_valid_before(t)"
           ".not_valid_after(t+d.timedelta(days=9)).add_extension(x509.BasicConstraints(ca=True,path_length=None),critical=True).sign(k,hashes.SHA256());"
           "print(c.public_bytes(s.Encoding.PEM).decode(),end='')")
    CA = r.stdout
    check("a CA certificate for the form", "BEGIN CERTIFICATE" in CA, r.stderr[-300:])
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1500, "height": 1100}); page = _ui_slow.apply(ctx.new_page()); errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text[:300]) if m.type == "error" and "Failed to load resource" not in m.text else None)
        page.goto(BASE)
        page.wait_for_selector("input[x-ref=loginUsernameInput]", state="visible", timeout=30000)
        page.fill("input[x-ref=loginUsernameInput]", "admin"); page.fill("input[type=password]:visible", "adminpassword123"); page.keyboard.press("Enter")
        page.wait_for_function("() => Alpine.$data(document.body).isAuthenticated", timeout=60000)

        def open_email_tab():
            page.evaluate("() => Alpine.$data(document.body).openSettingsModal()")
            page.locator("button:visible", has_text="Email").first.click()
            page.wait_for_selector("#emailSecurity", state="visible", timeout=10000)

        def stored():
            return page.evaluate("async () => (await (await fetch('/api/email/config')).json()).config")

        print("the form")
        open_email_tab()
        check("encryption is a choice, STARTTLS first", page.eval_on_selector("#emailSecurity", "e => [...e.options].map(o => o.value).join(',')") == "starttls,ssl,none")
        page.select_option("#emailSecurity", "none")
        page.set_checked("#emailLogin", True)
        def shows(sel, state):                                   # x-show applies on the next tick
            try:
                page.locator(sel).first.wait_for(state=state, timeout=5000)
                return True
            except Exception:  # noqa: BLE001
                return False
        warn = "text=A login needs STARTTLS or SSL"
        check("a login without encryption is flagged", shows(warn, "visible"))
        page.set_checked("#emailLogin", False)
        check("...not without a login", shows(warn, "hidden"))
        check("no password field without a login", shows("input[x-model='emailConfig.sender_password']", "hidden"))

        print("saving")
        page.fill("input[x-model='emailConfig.smtp_server']", "mail.home.example")
        page.fill("input[x-model\\.number='emailConfig.smtp_port']", "465")
        page.select_option("#emailSecurity", "ssl")
        page.set_checked("#emailLogin", True)
        page.fill("input[x-model='emailConfig.smtp_username']", "dkw-relay")
        page.fill("input[x-model='emailConfig.sender_email']", "dkw@home.example")
        page.fill("input[x-model='emailConfig.sender_password']", "s3cret-ui")
        page.fill("textarea[x-model='emailConfig.ca_cert_pem']", CA)
        page.set_checked("#emailEnabled", True)
        page.locator("button[type=submit]:visible", has_text="Save").first.click()
        page.wait_for_function("() => !Alpine.$data(document.body).showSettingsModal", timeout=15000)
        c = stored()
        check("everything is saved", c.get("security") == "ssl" and c.get("smtp_login") is True and c.get("smtp_username") == "dkw-relay"
              and c.get("smtp_port") == 465 and c.get("ca_cert_pem") == CA.strip() and c.get("enabled") is True, c)
        check("the password is not sent back", "s3cret-ui" not in json.dumps(c))

        open_email_tab()
        check("the form shows it again", page.input_value("#emailSecurity") == "ssl" and page.input_value("input[x-model='emailConfig.smtp_username']") == "dkw-relay"
              and "Home mail CA" not in page.input_value("textarea[x-model='emailConfig.ca_cert_pem']") and "BEGIN CERTIFICATE" in page.input_value("textarea[x-model='emailConfig.ca_cert_pem']"))
        page.screenshot(path=f"{ART}/email_settings.png")

        print("refusals")
        # every toast is recorded: one is shown for 2.6 s and the next one replaces it, so a busy machine could miss it on screen
        page.evaluate("""() => { window.__toasts = []; Alpine.effect(() => { const m = Alpine.$data(document.body).toast.message;
                                                                       if (m) window.__toasts.push(m); }); }""")
        def toast(rx):
            try:
                page.wait_for_function("(rx) => (window.__toasts || []).some(m => new RegExp(rx).test(m))", arg=rx, timeout=30000)
                return True
            except Exception:
                check(f"a toast matching {rx!r} appears", False, {"toasts": page.evaluate("() => window.__toasts"),
                      "security": page.input_value("#emailSecurity"), "login": page.is_checked("#emailLogin"), "stored": stored()})
                return False
        page.select_option("#emailSecurity", "none")
        page.locator("button[type=submit]:visible", has_text="Save").first.click()
        toast("could not be saved.*unencrypted")
        check("a login without encryption is refused with the reason", True)
        check("...the stored settings are unchanged", stored().get("security") == "ssl")
        page.select_option("#emailSecurity", "starttls")
        page.fill("textarea[x-model='emailConfig.ca_cert_pem']", "not a certificate")
        page.locator("button[type=submit]:visible", has_text="Save").first.click()
        toast("could not be saved.*PEM")
        check("a bad CA certificate is refused with the reason", stored().get("security") == "ssl")
        page.screenshot(path=f"{ART}/email_settings_refused.png")
        check("no JavaScript errors", not errors, errors)
        b.close()
finally:
    if FAIL or sys.exc_info()[0] is not None:   # the studio's side of a failure (a request the browser saw fail, for one)
        print("--- the studio's log (last 60 lines) ---")
        lg = sh("docker", "logs", "--tail", "60", "emui")
        print((lg.stdout + lg.stderr)[-8000:])
    if os.getenv("KEEP") != "1":
        sh("docker", "rm", "-f", "emui")
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
