#!/usr/bin/env python3
"""SMTP security of web/email_reports.py against an in-process SMTP server with its own throwaway CA (no services needed).
    ci/run_test.sh email_smtp_tls
Checks: STARTTLS and SSL (465-style) verify the server's certificate (an unknown CA and a wrong host name are refused, a
pasted CA is trusted), login is optional (no AUTH without it), a login over an unencrypted connection is refused on save
and on send, the connection has a time limit, older settings (use_tls) still mean what they meant, a bad CA is refused,
the settings route takes the new fields and never sends the password back."""
import datetime
import os
import socket
import socketserver
import ssl
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix="smtptls_")
os.environ["WAREHOUSE_DIR"] = TMP
os.makedirs(os.path.join(TMP, ".metadata"))
os.environ["SMTP_TIMEOUT"] = "2"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

from web import email_reports  # noqa: E402

FAIL = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:400]}" if detail != "" and not cond else ""))
    if not cond:
        FAIL.append(name)


# ---------------------------------------------------------------- a throwaway CA and a certificate for "localhost"
def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_ca(cn):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn)).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False, key_agreement=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def make_leaf(ca_key, ca_cert, host):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(_name(host)).issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert


def pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


CA_KEY, CA = make_ca("DKW test mail CA")
_, OTHER_CA = make_ca("Some other CA")
LEAF_KEY, LEAF = make_leaf(CA_KEY, CA, "localhost")
crt, key = os.path.join(TMP, "srv.crt"), os.path.join(TMP, "srv.key")
open(crt, "w").write(pem(LEAF))
open(key, "wb").write(LEAF_KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
SERVER_CTX = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
SERVER_CTX.load_cert_chain(crt, key)


# ---------------------------------------------------------------- a small SMTP server
class Box:
    def __init__(self):
        self.sessions = []        # per connection: {"cmds": [...], "tls": bool, "auth": str|None}
        self.messages = []


class Handler(socketserver.StreamRequestHandler):
    timeout = 10

    def setup(self):
        self.dead = False
        if self.server.mode == "ssl":
            try:
                self.request = SERVER_CTX.wrap_socket(self.request, server_side=True)
            except (ssl.SSLError, OSError):            # the client refused our certificate
                self.server.box.sessions.append({"cmds": [], "tls": False, "auth": None})
                self.dead = True
                return
        super().setup()

    def finish(self):
        if not self.dead:
            super().finish()

    def say(self, line):
        self.wfile.write((line + "\r\n").encode())
        self.wfile.flush()

    def handle(self):
        if self.dead:
            return
        box, mode = self.server.box, self.server.mode
        s = {"cmds": [], "tls": mode == "ssl", "auth": None}
        box.sessions.append(s)
        if mode == "silent":                       # accepts the connection, never answers
            time.sleep(8)
            return
        self.say("220 localhost ESMTP test")
        mail = None
        while True:
            try:
                raw = self.rfile.readline()
            except (ssl.SSLError, OSError):
                return
            if not raw:
                return
            line = raw.decode(errors="replace").rstrip("\r\n")
            verb = line.split(" ", 1)[0].upper()
            s["cmds"].append(verb)
            if verb in ("EHLO", "HELO"):
                ext = ["250-localhost"]
                if mode == "starttls" and not s["tls"]:
                    ext.append("250-STARTTLS")
                ext.append("250 AUTH PLAIN LOGIN")
                for x in ext:
                    self.say(x)
            elif verb == "STARTTLS" and mode == "starttls" and not s["tls"]:
                self.say("220 go ahead")
                try:
                    self.request = SERVER_CTX.wrap_socket(self.request, server_side=True)
                except (ssl.SSLError, OSError):
                    return                              # the client refused our certificate
                self.rfile = self.request.makefile("rb")
                self.wfile = self.request.makefile("wb")
                s["tls"] = True
            elif verb == "AUTH":
                s["auth"] = line
                self.say("235 ok")
            elif verb == "MAIL":
                mail = {"from": line, "rcpt": [], "data": ""}
                self.say("250 ok")
            elif verb == "RCPT":
                mail["rcpt"].append(line)
                self.say("250 ok")
            elif verb == "DATA":
                self.say("354 go")
                buf = []
                while True:
                    d = self.rfile.readline().decode(errors="replace")
                    if d in (".\r\n", ""):
                        break
                    buf.append(d)
                mail["data"] = "".join(buf)
                box.messages.append(mail)
                self.say("250 queued")
            elif verb == "NOOP":
                self.say("250 ok")
            elif verb == "QUIT":
                self.say("221 bye")
                return
            else:
                self.say("502 no")


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(mode):
    srv = Server(("127.0.0.1", 0), Handler)
    srv.mode, srv.box = mode, Box()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


STARTTLS, SSLSRV, PLAIN, SILENT = start("starttls"), start("ssl"), start("plain"), start("silent")


def configure(srv, **kw):
    """A fresh config file each time (no leftovers from the case before)."""
    if os.path.exists(email_reports.EMAIL_CONFIG_FILE):
        os.remove(email_reports.EMAIL_CONFIG_FILE)
    base = dict(smtp_server="localhost", smtp_port=srv.server_address[1], sender_email="dkw@example.org",
                sender_name="DKW", enabled=True)
    base.update(kw)
    return email_reports.update_email_config(**base)


def send(subject="hello"):
    return email_reports.send_email(["someone@example.org"], subject, "<p>hi</p>", "hi")


def raises(fn):
    try:
        fn()
    except ValueError as e:
        return str(e)
    return None


print("STARTTLS verifies the certificate")
configure(STARTTLS, security="starttls", smtp_login=True, sender_password="secret-pw")
r = send()
check("a certificate from an unknown CA is refused", r.get("success") is False and "certificate" in (r.get("error") or "").lower(), r)
check("...and no password was sent", all(s["auth"] is None for s in STARTTLS.box.sessions), STARTTLS.box.sessions)
check("...and no mail arrived", STARTTLS.box.messages == [])

configure(STARTTLS, security="starttls", smtp_login=True, sender_password="secret-pw", ca_cert_pem=pem(CA))
r = send("via starttls")
check("with the pasted CA it is sent", r.get("success") is True, r)
sess = STARTTLS.box.sessions[-1]
check("...over TLS, logged in after STARTTLS", sess["tls"] and sess["auth"] and sess["cmds"].index("STARTTLS") < sess["cmds"].index("AUTH"), sess)
check("...and the mail arrived", len(STARTTLS.box.messages) == 1 and "via starttls" in STARTTLS.box.messages[0]["data"])

configure(STARTTLS, security="starttls", smtp_login=True, sender_password="secret-pw", ca_cert_pem=pem(OTHER_CA))
r = send()
check("another CA does not vouch for it", r.get("success") is False and "certificate" in (r.get("error") or "").lower(), r)

configure(STARTTLS, smtp_server="127.0.0.1", security="starttls", smtp_login=True, sender_password="secret-pw", ca_cert_pem=pem(CA))
r = send()
check("a host name the certificate does not name is refused", r.get("success") is False, r)

configure(PLAIN, security="starttls", smtp_login=False, ca_cert_pem=pem(CA))
r = send()
check("a server without STARTTLS is an error, never plain text", r.get("success") is False, r)
check("...and nothing was delivered", PLAIN.box.messages == [])

print("SSL from the first byte (port 465 style)")
configure(SSLSRV, security="ssl", smtp_login=True, sender_password="secret-pw", ca_cert_pem=pem(CA))
r = send("via ssl")
check("sent over SSL", r.get("success") is True and len(SSLSRV.box.messages) == 1, r)
check("...logged in", SSLSRV.box.sessions[-1]["auth"] is not None)
configure(SSLSRV, security="ssl", smtp_login=False)
r = send()
check("SSL with an unknown CA is refused", r.get("success") is False and "certificate" in (r.get("error") or "").lower(), r)

print("login is optional")
configure(STARTTLS, security="starttls", smtp_login=False, ca_cert_pem=pem(CA))
n = len(STARTTLS.box.messages)
r = send("no login")
check("sent without a login", r.get("success") is True and len(STARTTLS.box.messages) == n + 1, r)
check("...no AUTH command", "AUTH" not in STARTTLS.box.sessions[-1]["cmds"], STARTTLS.box.sessions[-1])
configure(PLAIN, security="none", smtp_login=False)
r = send("plain relay")
check("an unencrypted relay without a login works", r.get("success") is True and len(PLAIN.box.messages) == 1, r)
check("...no AUTH command", "AUTH" not in PLAIN.box.sessions[-1]["cmds"])
t = email_reports.test_email_connection()
check("the connection test works without a login", t.get("success") is True, t)

print("a login over an unencrypted connection is refused")
err = raises(lambda: configure(PLAIN, security="none", smtp_login=True, sender_password="pw"))
check("on save", err and "unencrypted" in err, err)
cfg = dict(smtp_server="localhost", smtp_port=PLAIN.server_address[1], use_tls=False, sender_email="a@example.org",
           sender_password="pw", sender_name="x", enabled=True)            # an older file, written before this rule
with open(email_reports.EMAIL_CONFIG_FILE, "w") as f:
    import json
    json.dump(cfg, f)
PLAIN.box.sessions.clear()
r = send()
check("on send (an older settings file)", r.get("success") is False and "unencrypted" in (r.get("error") or ""), r)
check("...without even connecting", PLAIN.box.sessions == [], PLAIN.box.sessions)
check("the connection test says the same", "unencrypted" in (email_reports.test_email_connection().get("error") or ""))

print("older settings keep their meaning")
with open(email_reports.EMAIL_CONFIG_FILE, "w") as f:
    json.dump({**cfg, "use_tls": True, "smtp_port": STARTTLS.server_address[1]}, f)
v = email_reports.get_email_config()
check("use_tls true = STARTTLS with a login", v.get("security") == "starttls" and v.get("smtp_login") is True, v)
with open(email_reports.EMAIL_CONFIG_FILE, "w") as f:
    json.dump({**cfg, "sender_password": ""}, f)
v = email_reports.get_email_config()
check("use_tls false without a password = none, no login", v.get("security") == "none" and v.get("smtp_login") is False, v)

print("time limit")
configure(SILENT, security="starttls", smtp_login=False, ca_cert_pem=pem(CA))
t0 = time.time()
r = send()
check("a server that never answers is an error", r.get("success") is False, r)
check("...within the time limit (SMTP_TIMEOUT=2)", time.time() - t0 < 6, time.time() - t0)

print("validation")
check("an unknown security mode is refused", raises(lambda: configure(STARTTLS, security="tls13")) is not None)
check("text that is no certificate is refused", raises(lambda: configure(STARTTLS, ca_cert_pem="hello")) is not None)
check("a broken certificate is refused",
      raises(lambda: configure(STARTTLS, ca_cert_pem="-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")) is not None)
check("an oversized CA is refused", raises(lambda: configure(STARTTLS, ca_cert_pem=pem(CA) * 200)) is not None)
configure(STARTTLS, security="starttls", smtp_login=True, sender_password="pw")
email_reports.update_email_config(smtp_login=False)
check("switching the login off forgets the password", email_reports.load_email_config().get("sender_password") == "")
configure(STARTTLS, security="starttls", smtp_login=True, smtp_username="relay-user", sender_password="pw", ca_cert_pem=pem(CA))
r = send()
import base64  # noqa: E402
auth_line = STARTTLS.box.sessions[-1]["auth"] or ""
decoded = ""
try:
    decoded = base64.b64decode(auth_line.split()[-1]).decode(errors="replace")
except Exception:  # noqa: BLE001
    pass
check("a separate login name is used", r.get("success") is True and "relay-user" in decoded, (r, auth_line))

print("the settings route")
os.environ.update(INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v_ in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v_, None)
from fastapi.testclient import TestClient  # noqa: E402
from web import auth  # noqa: E402
import web.app as app_module  # noqa: E402
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
ADMIN = TestClient(app_module.app, client=("203.0.113.7", 50000))
ADMIN.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
body = dict(smtp_server="localhost", smtp_port=SSLSRV.server_address[1], security="ssl", smtp_login=True,
            smtp_username="u1", sender_email="dkw@example.org", sender_password="route-pw", ca_cert_pem=pem(CA),
            sender_name="DKW", enabled=True)
r = ADMIN.post("/api/email/config", json=body)
check("the new fields are saved", r.status_code == 200 and all(email_reports.load_email_config().get(k) == (v_.strip() if isinstance(v_, str) else v_) for k, v_ in body.items()),
      (r.status_code, r.text[:200]))
got = ADMIN.get("/api/email/config").json()["config"]
check("the password is never sent back", "route-pw" not in str(got) and got.get("security") == "ssl", got)
r = ADMIN.post("/api/email/config", json={**body, "security": "none"})
check("a login without encryption is a 400 with the reason", r.status_code == 400 and "unencrypted" in r.text, (r.status_code, r.text[:200]))
r = ADMIN.post("/api/email/config", json={**body, "ca_cert_pem": "nope"})
check("a bad CA is a 400", r.status_code == 400, (r.status_code, r.text[:200]))
check("...and the stored settings are unchanged", email_reports.load_email_config().get("security") == "ssl")

print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
