#!/usr/bin/env python3
"""The supplier portal's attack surface (web/portal.py), against a throwaway WAREHOUSE_DIR:
  * the portal mounts exactly `PORTAL_ROUTES` and none of the studio's routes, and importing it never imports web.app;
  * an external (supplier) session is refused by every studio /api operation, an internal session by the portal;
  * the portal page carries its own CSP (script-src 'self', no eval), a body cap, and PORTAL=off switches it off;
  * a supplier enrols through the link and signs in with a passkey on the portal (software authenticator), signs out for real.
    ci/run_test.sh portal_surface"""
import json, os, re, subprocess, sys, tempfile
TMP = tempfile.mkdtemp(prefix="psurf_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR",
          "WEBAUTHN_RP_ID", "WEBAUTHN_ORIGINS", "PORTAL"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


try:
    print("no_web_app_import")
    p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import web.portal; print('web.app' in sys.modules)", ROOT],
                       capture_output=True, text=True, env=dict(os.environ))
    check("importing web.portal leaves web.app unimported", p.returncode == 0 and p.stdout.strip().splitlines()[-1:] == ["False"], (p.stdout + p.stderr)[-800:])

    from fastapi.testclient import TestClient
    from web import auth, portal as portal_module, webauthn_auth
    from web import app as app_module
    from _soft_passkey import Authenticator
    portal = portal_module.portal
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    ext = auth.create_passwordless_user("supplier1", "Supplier One", role="external")
    H = {"Origin": "http://testserver"}

    print("exact_route_list")
    got = set()
    for r in portal.routes:
        methods = getattr(r, "methods", None)
        if methods:
            got |= {(m, r.path) for m in methods if m != "HEAD"}
        else:
            got.add(("MOUNT", r.path))
    check("the portal mounts exactly PORTAL_ROUTES", got == set(portal_module.PORTAL_ROUTES), sorted(got ^ set(portal_module.PORTAL_ROUTES)))
    check("PORTAL_ROUTES is the complete list of the design (sign-in, me, page, released apps)", set(portal_module.PORTAL_ROUTES) == {
        ("POST", "/portal/api/auth/passkey/options"), ("POST", "/portal/api/auth/passkey/login"), ("POST", "/portal/api/auth/enroll/options"),
        ("POST", "/portal/api/auth/enroll/verify"), ("POST", "/portal/api/auth/logout"), ("GET", "/portal/api/me"), ("GET", "/"),
        ("GET", "/portal/api/apps"), ("GET", "/portal/api/apps/{app_id}"), ("POST", "/portal/api/apps/{app_id}/widgets/{widget_id}/query"),
        ("GET", "/portal/api/apps/{app_id}/widgets/{widget_id}/export"),
        ("MOUNT", "/static/portal")}, sorted(portal_module.PORTAL_ROUTES))
    check("no OpenAPI, docs or redoc on the portal", portal.openapi_url is None and portal.docs_url is None and portal.redoc_url is None)
    check("the cookie name is the portal's own", portal_module.PORTAL_COOKIE == "dkw_portal_session" != auth.COOKIE_NAME)

    print("no_studio_route")
    pc = TestClient(portal, client=("203.0.113.20", 4000))
    studio_ops = [(m.upper(), path) for path, ops in app_module.app.openapi()["paths"].items() for m in ops if m in ("get", "post", "put", "patch", "delete")]
    bad = []
    for m, path in studio_ops:
        if (m, path) in portal_module.PORTAL_ROUTES:          # GET / : both apps have a page there, each its own
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        st = pc.request(m, url).status_code
        if st not in (404, 405):
            bad.append((m, path, st))
    check(f"every one of the studio's {len(studio_ops)} operations answers 404/405 on the portal", not bad and len(studio_ops) > 300, bad[:10])
    for path in ("/docs/", "/api/docs", "/openapi.json", "/static/app.js", "/static/chart.min.js", "/share/x", "/embed/dashboard/x", "/apps/x/index.html", "/scim/v2/Users", "/delta-sharing/shares", "/healthz"):
        st = pc.get(path).status_code
        check(f"GET {path} is 404 on the portal", st == 404, st)

    print("external_refused_everywhere_in_studio")
    st_client = TestClient(app_module.app, client=("203.0.113.21", 4000))
    st_client.cookies.set(auth.COOKIE_NAME, auth.create_access_token(ext))
    bad = []
    for m, path in studio_ops:
        if not path.startswith("/api/") or app_module.is_public_api(m, path):
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        st = st_client.request(m, url).status_code
        if st != 401:
            bad.append((m, path, st))
    check("every non-public studio /api operation answers 401 to an external session", not bad, bad[:10])
    r = st_client.get("/api/auth/me")
    check("GET /api/auth/me answers 200 with authenticated false", r.status_code == 200 and r.json().get("authenticated") is False, r.text[:200])
    enr = webauthn_auth.issue_enrollment(ext["id"], "admin")
    r = TestClient(app_module.app).post("/api/auth/enroll/options", json={"token": enr["token"]}, headers=H)
    check("the studio refuses to enrol an external account (its passkey belongs to the portal)", r.status_code == 400, (r.status_code, r.text[:200]))

    print("internal_refused_on_portal")
    for who in (admin, auth.create_user("appr1", "approverpw1", "Appr", role="release_approver"), auth.create_user("plain1", "plainpw123", "P")):
        c = TestClient(portal, client=("203.0.113.22", 4000)); c.cookies.set(portal_module.PORTAL_COOKIE, auth.create_access_token(who))
        r = c.get("/portal/api/me")
        check(f"a {who['role']} session gets 401 on /portal/api/me", r.status_code == 401, (r.status_code, r.text[:200]))
    c = TestClient(portal, client=("203.0.113.22", 4000)); c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(ext))
    check("the studio's cookie name is not read by the portal", c.get("/portal/api/me").status_code == 401)
    r = TestClient(portal).get("/portal/api/me", headers={"Authorization": "Bearer " + auth.create_access_token(ext)})
    check("a bearer token is not a portal session", r.status_code == 401, r.status_code)
    c = TestClient(portal, client=("203.0.113.22", 4000)); c.cookies.set(portal_module.PORTAL_COOKIE, auth.create_access_token(ext))
    r = c.get("/portal/api/me")
    check("an external session cookie gets the user", r.status_code == 200 and r.json()["user"]["username"] == "supplier1", r.text[:200])
    check("...without secrets in the answer", not any(k in json.dumps(r.json()) for k in ("password_hash", "totp_", "sid")), r.text[:300])

    print("enrolment and passkey sign-in on the portal")
    anon = TestClient(portal)
    r = anon.post("/portal/api/auth/enroll/options", json={"token": enr["token"]}, headers=H)
    o = r.json() if r.status_code == 200 else {}
    check("an external account's link gives registration options on the portal", r.status_code == 200 and o.get("username") == "supplier1", r.text[:300])
    pk = Authenticator()
    if o:
        r = anon.post("/portal/api/auth/enroll/verify", json={"token": enr["token"], "challenge_id": o["challenge_id"], "credential": Authenticator().create(o, uv=False), "name": "key"}, headers=H)
        check("enrolling a security key without a PIN is refused, and the answer says to set one", r.status_code == 400 and "PIN" in r.text, (r.status_code, r.text[:300]))
        o = anon.post("/portal/api/auth/enroll/options", json={"token": enr["token"]}, headers=H).json()
        r = anon.post("/portal/api/auth/enroll/verify", json={"token": enr["token"], "challenge_id": o["challenge_id"], "credential": pk.create(o), "name": "laptop"}, headers=H)
        check("enrolment registers the passkey and signs the supplier in", r.status_code == 200 and anon.cookies.get(portal_module.PORTAL_COOKIE), (r.status_code, r.text[:300]))
        check("...setting only the portal cookie", anon.cookies.get(auth.COOKIE_NAME) is None)
        check("...and the session works", anon.get("/portal/api/me").status_code == 200)
        check("the link works once", anon.post("/portal/api/auth/enroll/options", json={"token": enr["token"]}, headers=H).status_code == 400)
    internal_tok = webauthn_auth.issue_enrollment(auth.create_passwordless_user("intpk", "Internal PK")["id"], "admin")["token"]
    r = anon.post("/portal/api/auth/enroll/options", json={"token": internal_tok}, headers=H)
    check("an internal account's enrolment link is refused on the portal", r.status_code == 400, (r.status_code, r.text[:200]))
    tok_before = anon.cookies.get(portal_module.PORTAL_COOKIE)
    r = anon.post("/portal/api/auth/logout", headers=H)
    check("logout answers 200 and clears the cookie", r.status_code == 200 and not anon.cookies.get(portal_module.PORTAL_COOKIE), r.status_code)
    if tok_before:
        c = TestClient(portal); c.cookies.set(portal_module.PORTAL_COOKIE, tok_before)
        check("a copy of the signed-out token no longer works", c.get("/portal/api/me").status_code == 401)
    c2 = TestClient(portal)
    op = c2.post("/portal/api/auth/passkey/options", headers=H).json()
    r = c2.post("/portal/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": pk.get(op, uv=False)}, headers=H)
    check("signing in without the PIN is refused, and the answer names it", r.status_code == 401 and "PIN" in r.text, (r.status_code, r.text[:300]))
    op = c2.post("/portal/api/auth/passkey/options", headers=H).json()
    r = c2.post("/portal/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": pk.get(op)}, headers=H)
    check("the supplier signs in again with the passkey", r.status_code == 200 and r.json()["user"]["username"] == "supplier1" and c2.get("/portal/api/me").status_code == 200, r.text[:300])
    # an internal passkey-only account with a registered passkey cannot sign in on the portal
    intu = auth.create_passwordless_user("intpk2", "Internal 2")
    ipk = Authenticator()
    ienr = webauthn_auth.issue_enrollment(intu["id"], "admin")["token"]
    io = TestClient(app_module.app).post("/api/auth/enroll/options", json={"token": ienr}, headers=H).json()
    r = TestClient(app_module.app).post("/api/auth/enroll/verify", json={"token": ienr, "challenge_id": io["challenge_id"], "credential": ipk.create(io), "name": "x"}, headers=H)
    check("(an internal passkey-only account enrols in the studio)", r.status_code == 200, r.text[:200])
    c3 = TestClient(portal); op = c3.post("/portal/api/auth/passkey/options", headers=H).json()
    r = c3.post("/portal/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": ipk.get(op)}, headers=H)
    check("its passkey is refused on the portal, no cookie set", r.status_code == 401 and not c3.cookies.get(portal_module.PORTAL_COOKIE), (r.status_code, r.text[:200]))
    sc = TestClient(app_module.app); op = sc.post("/api/auth/passkey/options", headers=H).json()
    r = sc.post("/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": pk.get(op)}, headers=H)
    check("the supplier's passkey is refused by the studio's sign-in", r.status_code == 401 and not sc.cookies.get(auth.COOKIE_NAME), (r.status_code, r.text[:200]))

    print("headers")
    r = TestClient(portal).get("/")
    csp = r.headers.get("content-security-policy", "")
    check("GET / serves the portal page", r.status_code == 200 and r.headers.get("content-type", "").startswith("text/html"), r.status_code)
    check("with the portal CSP", "script-src 'self'" in csp and "unsafe-eval" not in csp and "nonce-" not in csp and "unsafe-inline" not in csp
          and "frame-ancestors 'none'" in csp, csp)
    check("nosniff and X-Frame-Options", r.headers.get("x-content-type-options") == "nosniff" and r.headers.get("x-frame-options"), dict(r.headers))
    check("the page has no inline script or style", not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text) and "<style" not in r.text.lower()
          and not re.search(r"\son[a-z]+\s*=", r.text, re.I) and "style=" not in r.text.lower(), r.text[:400])
    check("its script loads from /static/portal", TestClient(portal).get("/static/portal/portal.js").status_code == 200)
    r = TestClient(portal).get("/portal/api/nothing")
    check("an unknown /portal/api path without a session is 401 (default deny)", r.status_code == 401, r.status_code)
    c = TestClient(portal); c.cookies.set(portal_module.PORTAL_COOKIE, auth.create_access_token(ext))
    check("...and 404 with one", c.get("/portal/api/nothing").status_code == 404)

    print("body_cap")
    big = "x" * (65 * 1024)
    for path in ("/portal/api/auth/passkey/login", "/portal/api/auth/enroll/verify", "/portal/api/auth/logout"):
        r = TestClient(portal).post(path, content=big, headers={"Content-Type": "application/json", **H})
        check(f"a 65 KB POST to {path} is 413", r.status_code == 413, r.status_code)
    r = TestClient(portal).post("/portal/api/auth/passkey/options", content=big, headers={"Content-Type": "application/json", "Content-Length": "999999999", **H})
    check("a lying Content-Length above the cap is 413", r.status_code == 413, r.status_code)

    print("csrf")
    c = TestClient(portal); c.cookies.set(portal_module.PORTAL_COOKIE, auth.create_access_token(ext))
    r = c.post("/portal/api/auth/logout", headers={"Origin": "https://evil.example"})
    check("a cross-site POST with the portal cookie is refused", r.status_code == 403 and r.json().get("csrf"), r.status_code)

    print("security check P1: sign-in flooding")
    def clear_challenges():      # the portal's challenges are in its own store (web/portal_state.py), the studio's in auth.db
        for st in ("studio", "portal"):
            with webauthn_auth._conn(st) as c:
                c.execute("DELETE FROM webauthn_challenges")
    def from_addr(ip):
        return TestClient(portal, client=(ip, 40000))
    clear_challenges()
    portal_module.SIGNIN_LIMITER.reset()
    os.environ["PORTAL_SIGNIN_PER_MINUTE"] = "5"
    a = from_addr("198.51.100.1")
    codes = [a.post("/portal/api/auth/passkey/options", headers=H).status_code for _ in range(5)]
    codes.append(a.post("/portal/api/auth/passkey/login", json={"challenge_id": "x", "credential": {}}, headers=H).status_code)
    check("one address gets 5 sign-in steps a minute, then 429 (all sign-in routes count)", codes[:5] == [200] * 5 and codes[5] == 429, codes)
    check("...another address is not affected", from_addr("198.51.100.2").post("/portal/api/auth/passkey/options", headers=H).status_code == 200)
    os.environ.pop("PORTAL_SIGNIN_PER_MINUTE")
    portal_module.SIGNIN_LIMITER.reset()
    clear_challenges()
    os.environ["WEBAUTHN_MAX_OPEN_PER_ADDRESS"] = "3"
    b = from_addr("198.51.100.3")
    codes = [b.post("/portal/api/auth/passkey/options", headers=H).status_code for _ in range(4)]
    check("one address holds at most 3 open sign-ins", codes == [200, 200, 200, 429], codes)
    check("...others still sign in", from_addr("198.51.100.4").post("/portal/api/auth/passkey/options", headers=H).status_code == 200)
    os.environ.pop("WEBAUTHN_MAX_OPEN_PER_ADDRESS")
    clear_challenges()
    saved = webauthn_auth.MAX_OPEN_CHALLENGES
    webauthn_auth.MAX_OPEN_CHALLENGES = 5
    try:
        codes = [from_addr(f"203.0.113.{i}").post("/portal/api/auth/passkey/options", headers=H).status_code for i in range(1, 7)]
        check("the portal's open sign-ins have their own budget (full = 429)", codes[:5] == [200] * 5 and codes[5] == 429, codes)
        r = TestClient(app_module.app).post("/api/auth/passkey/options", headers=H)
        check("...a full portal budget never blocks the studio's sign-in", r.status_code == 200 and r.json().get("challenge_id"), (r.status_code, r.text[:200]))
    finally:
        webauthn_auth.MAX_OPEN_CHALLENGES = saved
        portal_module.SIGNIN_LIMITER.reset()
        clear_challenges()

    print("security check P4: an enrolment link is used up before the passkey is stored")
    seen = []
    real_finish = webauthn_auth.finish_registration
    def spy(u, *a, **k):
        if u.get("role") == "external":          # a supplier's claim is recorded in the portal store (the portal cannot write auth.db)
            with webauthn_auth._conn("portal") as c:
                seen.append((c.execute("SELECT claimed_at FROM enrollment_claims WHERE user_id = ? ORDER BY claimed_at DESC LIMIT 1", (u["id"],)).fetchone() or [None])[0])
            return real_finish(u, *a, **k)
        with webauthn_auth._conn() as c:
            seen.append(c.execute("SELECT used_at FROM webauthn_enrollments WHERE user_id = ? ORDER BY expires DESC LIMIT 1", (u["id"],)).fetchone()[0])
        return real_finish(u, *a, **k)
    webauthn_auth.finish_registration = spy
    try:
        for label, client, base, uname in (("portal", TestClient(portal), "/portal/api/auth/enroll", "supplier_race"), ("studio", TestClient(app_module.app), "/api/auth/enroll", "internal_race")):
            uu = auth.create_passwordless_user(uname, uname, role="external" if label == "portal" else "user")
            tok = webauthn_auth.issue_enrollment(uu["id"], "admin")["token"]
            o = client.post(f"{base}/options", json={"token": tok}, headers=H).json()
            seen.clear()
            r = client.post(f"{base}/verify", json={"token": tok, "challenge_id": o["challenge_id"], "credential": Authenticator().create(o), "name": "k"}, headers=H)
            check(f"{label}: the link is marked used before the passkey is registered", r.status_code == 200 and seen and seen[0], (r.status_code, seen))
            tok2 = webauthn_auth.issue_enrollment(uu["id"], "admin")["token"]
            o = client.post(f"{base}/options", json={"token": tok2}, headers=H).json()
            r = client.post(f"{base}/verify", json={"token": tok2, "challenge_id": o["challenge_id"], "credential": Authenticator().create(o, uv=False), "name": "k"}, headers=H)
            check(f"{label}: a failed registration gives the link back", r.status_code == 400 and client.post(f"{base}/options", json={"token": tok2}, headers=H).status_code == 200,
                  (r.status_code, r.text[:200]))
    finally:
        webauthn_auth.finish_registration = real_finish

    print("security check P6: the refusal page escapes the address")
    from web import ip_allowlist
    real_check = ip_allowlist.check_request
    ip_allowlist.check_request = lambda *a, **k: ("block", {"text": "<script>alert(1)</script>", "ip": None}, "test")
    try:
        r = TestClient(portal).get("/")
        check("the access-denied page shows the address as text", r.status_code == 403 and "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text, r.text[:300])
    finally:
        ip_allowlist.check_request = real_check

    print("portal_off")
    os.environ["PORTAL"] = "off"
    try:
        for path in ("/", "/portal/api/me", "/static/portal/portal.js", "/portal/api/auth/passkey/options"):
            r = TestClient(portal).request("POST" if "options" in path else "GET", path, headers=H)
            check(f"PORTAL=off: {path} answers 503", r.status_code == 503, r.status_code)
    finally:
        os.environ.pop("PORTAL", None)
    check("PORTAL unset again: the page is served", TestClient(portal).get("/").status_code == 200)
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
