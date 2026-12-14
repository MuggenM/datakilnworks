#!/usr/bin/env python3
"""The supplier portal has its own session key and store (design docs/superpowers/specs/2026-12-07-portal-own-session-store-design.md):
a code-execution bug in the portal must not become the studio's. Throwaway dirs only.
  * auth.db moves from DKW_SECRETS_DIR into DKW_ACCOUNTS_DIR (once, marker left);
  * supplier tokens are signed with the portal's key (DKW_PORTAL_STATE_DIR/portal_jwt_secret), studio tokens with jwt_secret, and
    each surface accepts only its own;
  * supplier sessions, challenges and passkeys live in portal_auth.db, studio ones in auth.db; the studio ends supplier sessions;
  * the portal's audit events, PASSKEY_ENROLL_USED and sign-in times go to an outbox that the studio moves in once, keeping the time;
  * an old install's supplier passkeys move into the portal store and still sign in;
  * with DKW_STUDIO_DATA_READONLY a portal sign-in changes no studio file, and a portal process never creates a studio key.
    ci/run_test.sh portal_state"""
import hashlib, json, os, sqlite3, subprocess, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="pstate_")
WH = os.path.join(TMP, "warehouse"); os.makedirs(WH)
SEC = os.path.join(TMP, "secrets"); ACC = os.path.join(SEC, "accounts"); PST = os.path.join(TMP, "portal-state"); CMP = os.path.join(TMP, "compute-secrets")
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR", "DKW_COMPUTE_SECRETS_DIR",
          "DKW_ACCOUNTS_DIR", "DKW_PORTAL_STATE_DIR", "DKW_STUDIO_DATA_READONLY", "WEBAUTHN_RP_ID", "WEBAUTHN_ORIGINS", "PORTAL"):
    os.environ.pop(v, None)
os.environ.update({"WAREHOUSE_DIR": WH, "INIT_ADMIN_USERNAME": "admin", "INIT_ADMIN_PASSWORD_HASH": HASH, "LOGIN_THROTTLE": "off",
                   "GOVERNANCE_REQUIRE_AUTH": "true", "DKW_SECRETS_DIR": SEC, "DKW_COMPUTE_SECRETS_DIR": CMP})
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def rows(db, sql, args=()):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def digest(paths):
    out = {}
    for p in paths:
        for root, _, files in os.walk(p):
            for f in files:
                fp = os.path.join(root, f)
                with open(fp, "rb") as fh:
                    out[fp] = hashlib.sha256(fh.read()).hexdigest()
    return out


try:
    print("an install of the old layout: auth.db in DKW_SECRETS_DIR")
    p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from web import auth; "
                        "auth.create_passwordless_user('oldsupplier', 'Old Supplier', role='external'); print('ok')", ROOT],
                       capture_output=True, text=True, env=dict(os.environ))
    check("(old layout prepared)", p.returncode == 0 and os.path.exists(os.path.join(SEC, "auth.db")), (p.stdout + p.stderr)[-600:])

    os.environ.update({"DKW_ACCOUNTS_DIR": ACC, "DKW_PORTAL_STATE_DIR": PST})
    from fastapi.testclient import TestClient
    from web import auth, portal as portal_module, webauthn_auth, portal_store, sessions
    from web import app as app_module
    from web import portal_state
    from _soft_passkey import Authenticator
    import jwt
    portal, studio = portal_module.portal, app_module.app
    H = {"Origin": "http://testserver"}
    AUTH_DB, PORTAL_DB = os.path.join(ACC, "auth.db"), os.path.join(PST, "portal_auth.db")

    print("auth.db moves into DKW_ACCOUNTS_DIR")
    check("auth.db is in the accounts dir", os.path.exists(AUTH_DB) and auth.AUTH_DB_FILE == AUTH_DB, auth.AUTH_DB_FILE)
    check("...and no longer in the secrets dir, which keeps a marker", not os.path.exists(os.path.join(SEC, "auth.db"))
          and open(os.path.join(SEC, "auth.db.moved")).read().strip() == ACC)
    check("the accounts were kept", auth.get_user_by_username("oldsupplier") is not None and auth.get_user_by_username("admin") is not None)
    check("jwt_secret stays in the secrets dir, not next to auth.db", os.path.exists(os.path.join(SEC, "jwt_secret")) and not os.path.exists(os.path.join(ACC, "jwt_secret")))
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")

    print("keys apart")
    ext = auth.create_passwordless_user("supplier1", "Supplier One", role="external")
    enr = webauthn_auth.issue_enrollment(ext["id"], "admin")
    anon = TestClient(portal); pk = Authenticator()
    o = anon.post("/portal/api/auth/enroll/options", json={"token": enr["token"]}, headers=H).json()
    r = anon.post("/portal/api/auth/enroll/verify", json={"token": enr["token"], "challenge_id": o.get("challenge_id"), "credential": pk.create(o), "name": "laptop"}, headers=H)
    check("a supplier enrols on the portal", r.status_code == 200 and anon.get("/portal/api/me").status_code == 200, (r.status_code, r.text[:300]))
    tok = anon.cookies.get(portal_module.PORTAL_COOKIE) or ""
    pkey_file = os.path.join(PST, "portal_jwt_secret")
    check("the portal key is its own file in the portal state dir, for root and the portal's group only", os.path.exists(pkey_file) and (os.stat(pkey_file).st_mode & 0o777) == (0o640 if os.geteuid() == 0 else 0o600))
    studio_key = open(os.path.join(SEC, "jwt_secret")).read().strip()
    portal_key = open(pkey_file).read().strip()
    check("...different from the studio's", portal_key and portal_key != studio_key)
    def decodes(t, k):
        try:
            jwt.decode(t, k, algorithms=["HS256"]); return True
        except Exception:
            return False
    check("the supplier's token is signed with the portal key, not the studio's", decodes(tok, portal_key) and not decodes(tok, studio_key))
    payload = jwt.decode(tok, portal_key, algorithms=["HS256"])
    forged = jwt.encode(payload, studio_key, algorithm="HS256")
    c = TestClient(portal); c.cookies.set(portal_module.PORTAL_COOKIE, forged)
    check("the same claims signed with the studio key are refused by the portal", c.get("/portal/api/me").status_code == 401)
    check("the studio refuses the portal's token (cookie and bearer)", auth.session_user(tok, "studio") is None
          and TestClient(studio).get("/api/catalogs", headers={"Authorization": "Bearer " + tok}).status_code == 401)
    atok = auth.create_access_token(admin)
    check("an admin token is signed with the studio key", decodes(atok, studio_key) and not decodes(atok, portal_key))
    c = TestClient(portal); c.cookies.set(portal_module.PORTAL_COOKIE, atok)
    check("...and refused by the portal", c.get("/portal/api/me").status_code == 401)

    print("rows in the right store")
    check("the supplier's session is in portal_auth.db", rows(PORTAL_DB, "SELECT count(*) FROM sessions WHERE user_id = ?", (ext["id"],))[0][0] == 1)
    check("...and not in auth.db", rows(AUTH_DB, "SELECT count(*) FROM sessions WHERE user_id = ?", (ext["id"],))[0][0] == 0)
    check("the admin's session is in auth.db", rows(AUTH_DB, "SELECT count(*) FROM sessions WHERE user_id = ?", (admin["id"],))[0][0] >= 1
          and rows(PORTAL_DB, "SELECT count(*) FROM sessions WHERE user_id = ?", (admin["id"],))[0][0] == 0)
    check("the supplier's passkey is in portal_auth.db, not in auth.db",
          rows(PORTAL_DB, "SELECT count(*) FROM webauthn_credentials WHERE user_id = ?", (ext["id"],))[0][0] == 1
          and rows(AUTH_DB, "SELECT count(*) FROM webauthn_credentials WHERE user_id = ?", (ext["id"],))[0][0] == 0)
    check("the studio still counts it (IAM)", webauthn_auth.count(ext["id"]) == 1 and (auth.get_user_by_id(ext["id"]) or {}).get("mfa_enabled"),
          auth.get_user_by_id(ext["id"]))
    TestClient(portal).post("/portal/api/auth/passkey/options", headers=H)
    TestClient(studio).post("/api/auth/passkey/options", headers=H)
    check("portal challenges are in portal_auth.db", rows(PORTAL_DB, "SELECT count(*) FROM webauthn_challenges")[0][0] >= 1
          and rows(AUTH_DB, "SELECT count(*) FROM webauthn_challenges WHERE surface = 'portal'")[0][0] == 0)
    check("studio challenges stay in auth.db", rows(AUTH_DB, "SELECT count(*) FROM webauthn_challenges WHERE surface = 'studio'")[0][0] >= 1)
    check("the link's claim is recorded in the portal store", rows(PORTAL_DB, "SELECT count(*) FROM enrollment_claims")[0][0] == 1)
    check("the link works once", anon.post("/portal/api/auth/enroll/options", json={"token": enr["token"]}, headers=H).status_code == 400)
    c2 = TestClient(portal); op = c2.post("/portal/api/auth/passkey/options", headers=H).json()
    r = c2.post("/portal/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": pk.get(op)}, headers=H)
    check("the supplier signs in again", r.status_code == 200 and c2.get("/portal/api/me").status_code == 200, (r.status_code, r.text[:200]))
    check("...the passkey's counter is updated in the portal store",
          rows(PORTAL_DB, "SELECT last_used_at FROM webauthn_credentials WHERE user_id = ?", (ext["id"],))[0][0] is not None)
    sc = TestClient(studio); op = sc.post("/api/auth/passkey/options", headers=H).json()
    r = sc.post("/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": pk.get(op)}, headers=H)
    check("the studio's passkey sign-in does not find the supplier's passkey", r.status_code == 401, (r.status_code, r.text[:200]))

    print("the studio ends supplier sessions")
    auth.update_user(ext["id"], is_active=False)
    check("deactivating the account ends its portal sessions", c2.get("/portal/api/me").status_code == 401
          and rows(PORTAL_DB, "SELECT count(*) FROM sessions WHERE user_id = ? AND revoked_at IS NULL", (ext["id"],))[0][0] == 0)
    auth.update_user(ext["id"], is_active=True)
    check("...and reactivating does not bring them back", c2.get("/portal/api/me").status_code == 401)
    c3 = TestClient(portal); op = c3.post("/portal/api/auth/passkey/options", headers=H).json()
    c3.post("/portal/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": pk.get(op)}, headers=H)
    n = auth.revoke_user_sessions(ext["id"], "test")
    check("revoke_user_sessions reaches the portal store", n >= 1 and c3.get("/portal/api/me").status_code == 401, n)
    check("the studio's MFA reset removes the supplier's passkeys", webauthn_auth.delete_all(ext["id"]) == 1 and webauthn_auth.count(ext["id"]) == 0
          and rows(PORTAL_DB, "SELECT count(*) FROM webauthn_credentials WHERE user_id = ?", (ext["id"],))[0][0] == 0)

    print("outbox")
    portal_state.ingest()
    before = rows(portal_store.db_path(), "SELECT count(*) FROM portal_audit")[0][0]
    ev_ts = int(time.time()) - 100
    portal_store.audit({"id": ext["id"], "username": "supplier1", "role": "external"}, "app_view", audience="g1", detail={"app": "a1"}, ts=ev_ts)
    check("a supplier's audit event goes to the outbox, not to portal.db", rows(PORTAL_DB, "SELECT count(*) FROM outbox")[0][0] >= 1
          and rows(portal_store.db_path(), "SELECT count(*) FROM portal_audit")[0][0] == before)
    portal_store.audit("admin", "app_released", audience="g1", detail={"app": "a1"})
    check("a studio event is written directly", rows(portal_store.db_path(), "SELECT count(*) FROM portal_audit WHERE event = 'app_released'")[0][0] == 1)
    moved = portal_state.ingest()
    got = rows(portal_store.db_path(), "SELECT ts, actor_name, audience, detail FROM portal_audit WHERE event = 'app_view'")
    check("ingest moves it into portal_audit with its own time", moved >= 1 and got and got[-1][0] == ev_ts and got[-1][1] == "supplier1"
          and json.loads(got[-1][3]) == {"app": "a1"}, (moved, got))
    gov = os.path.join(WH, ".metadata", "governance.db")
    check("...mirrored into governance_audit", rows(gov, "SELECT count(*) FROM governance_audit WHERE action = 'PORTAL_APP_VIEW'")[0][0] == 1)
    check("...the outbox is empty, and a second ingest adds nothing", rows(PORTAL_DB, "SELECT count(*) FROM outbox")[0][0] == 0
          and portal_state.ingest() == 0 and len(rows(portal_store.db_path(), "SELECT 1 FROM portal_audit WHERE event = 'app_view'")) == 1)
    check("the enrolment and the sign-ins arrived as well", rows(gov, "SELECT count(*) FROM governance_audit WHERE action = 'PASSKEY_ENROLL_USED'")[0][0] == 1
          and (auth.get_user_by_id(ext["id"]) or {}).get("last_login_at"), auth.get_user_by_id(ext["id"]))

    print("upgrade: an old install's supplier passkey and sessions in auth.db")
    old = auth.get_user_by_username("oldsupplier")
    oenr = webauthn_auth.issue_enrollment(old["id"], "admin")
    opk = Authenticator(); oc = TestClient(portal)
    o = oc.post("/portal/api/auth/enroll/options", json={"token": oenr["token"]}, headers=H).json()
    oc.post("/portal/api/auth/enroll/verify", json={"token": oenr["token"], "challenge_id": o.get("challenge_id"), "credential": opk.create(o), "name": "old"}, headers=H)
    # put the credential and a session row where an older version kept them
    pc = sqlite3.connect(PORTAL_DB); pc.row_factory = sqlite3.Row
    cred = dict(pc.execute("SELECT * FROM webauthn_credentials WHERE user_id = ?", (old["id"],)).fetchone())
    pc.execute("DELETE FROM webauthn_credentials WHERE user_id = ?", (old["id"],)); pc.commit(); pc.close()
    ac = sqlite3.connect(AUTH_DB)
    ac.execute(f"INSERT INTO webauthn_credentials ({','.join(cred)}) VALUES ({','.join('?' * len(cred))})", list(cred.values()))
    ac.execute("INSERT INTO sessions (id, secret_hash, user_id, created_at, expires_at, last_seen_at) VALUES ('s_old', 'h_old', ?, 1, 9999999999, 1)", (old["id"],))
    ac.commit(); ac.close()
    portal_state.migrate()
    check("the supplier passkey moved into the portal store", rows(PORTAL_DB, "SELECT count(*) FROM webauthn_credentials WHERE user_id = ?", (old["id"],))[0][0] == 1
          and rows(AUTH_DB, "SELECT count(*) FROM webauthn_credentials WHERE user_id = ?", (old["id"],))[0][0] == 0)
    check("the old supplier session rows left auth.db", rows(AUTH_DB, "SELECT count(*) FROM sessions WHERE user_id = ?", (old["id"],))[0][0] == 0)
    check("studio rows were not touched", rows(AUTH_DB, "SELECT count(*) FROM sessions WHERE user_id = ?", (admin["id"],))[0][0] >= 1)
    portal_state.migrate()
    check("migrating again changes nothing", rows(PORTAL_DB, "SELECT count(*) FROM webauthn_credentials WHERE user_id = ?", (old["id"],))[0][0] == 1)
    oc2 = TestClient(portal); op = oc2.post("/portal/api/auth/passkey/options", headers=H).json()
    r = oc2.post("/portal/api/auth/passkey/login", json={"challenge_id": op["challenge_id"], "credential": opk.get(op)}, headers=H)
    check("the old supplier signs in with the passkey they had", r.status_code == 200, (r.status_code, r.text[:200]))

    print("read-only studio data")
    import logging
    class Grab(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG); self.lines = []
        def emit(self, rec):
            self.lines.append(rec.getMessage() + ("\n" + logging.Formatter().formatException(rec.exc_info) if rec.exc_info else ""))
    grab = Grab(); logging.getLogger().addHandler(grab); logging.getLogger().setLevel(logging.DEBUG)
    os.environ["DKW_STUDIO_DATA_READONLY"] = "true"
    def stamp():                                            # here the whole warehouse stands in for the published folder (test_portal_publish.py has the real one)
        with open(os.path.join(WH, "published.json"), "w") as f:
            json.dump({"at": time.time()}, f)
    stamp()
    try:
        snap = digest([ACC, os.path.join(WH, ".metadata"), SEC])
        rc = TestClient(portal); op = rc.post("/portal/api/auth/passkey/options", headers=H).json()
        r = rc.post("/portal/api/auth/passkey/login", json={"challenge_id": op.get("challenge_id"), "credential": opk.get(op)}, headers=H)
        ok = r.status_code == 200 and rc.get("/portal/api/me").status_code == 200 and rc.get("/portal/api/apps").status_code == 200
        lo = rc.post("/portal/api/auth/logout", headers=H).status_code
        check("sign-in, me, apps and logout work with the studio's data read-only", ok and lo == 200, (r.status_code, r.text[:300], lo))
        after = digest([ACC, os.path.join(WH, ".metadata"), SEC])
        changed = sorted(k for k in set(snap) | set(after) if snap.get(k) != after.get(k))
        check("...and changed no file of the studio's", not changed, changed)
        try:
            with auth.get_db_connection() as c:
                c.execute("UPDATE users SET display_name = 'x' WHERE id = ?", (admin["id"],))
            wrote = True
        except sqlite3.OperationalError:
            wrote = False
        check("in read-only mode a write to auth.db fails loudly", not wrote)
        bad = [l for l in grab.lines if "readonly" in l.lower() or "read-only" in l.lower()]
        check("...and nothing on the way tried to write and was swallowed (logged)", not bad, bad[:3])
    finally:
        os.environ.pop("DKW_STUDIO_DATA_READONLY", None)
        logging.getLogger().removeHandler(grab)

    print("the portal gets governance_salt, never the compute keys")
    from web.governance import macros
    from web.compute_auth import get_compute_token
    get_compute_token()                                     # the compute dir has its token, as in compose
    portal_state.migrate()
    shared = os.path.join(PST, "shared")
    check("governance_salt is copied into the portal store's shared/ (for root and the portal's group only)", open(os.path.join(shared, "governance_salt")).read().strip()
          == open(os.path.join(CMP, "governance_salt")).read().strip() and (os.stat(os.path.join(shared, "governance_salt")).st_mode & 0o777) == (0o640 if os.geteuid() == 0 else 0o600))
    check("...and nothing else (no compute_token, no mounts.key)", sorted(os.listdir(shared)) == ["governance_salt"], os.listdir(shared))

    print("a portal process never touches a studio key")
    env = {k: v for k, v in os.environ.items() if k not in ("DKW_SECRETS_DIR",)}
    env.update({"DKW_STUDIO_DATA_READONLY": "true", "DKW_ACCOUNTS_DIR": ACC, "DKW_PORTAL_STATE_DIR": PST, "DKW_COMPUTE_SECRETS_DIR": shared})
    meta_before = set(os.listdir(os.path.join(WH, ".metadata")))
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from fastapi.testclient import TestClient; import web.portal as p; "
            "c = TestClient(p.portal); print(c.get('/portal/api/me').status_code, c.post('/portal/api/auth/passkey/options', headers={'Origin': 'http://testserver'}).status_code); "
            "print('web.app' in sys.modules); from web.governance import macros; print(macros._hash_key().hex())")
    stamp()
    pr = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True, env=env)
    out = pr.stdout.strip().splitlines()
    check("...without errors on its way (nothing tried to write the studio's data)", "Traceback" not in pr.stderr and "readonly" not in pr.stderr, pr.stderr[-1500:])
    check("a process with only the portal's dirs answers (401 to me, 200 to sign-in options)", pr.returncode == 0 and out[:1] == ["401 200"], (pr.stdout + pr.stderr)[-800:])
    new = set(os.listdir(os.path.join(WH, ".metadata"))) - meta_before
    check("...and created no key or database in .metadata", not new, sorted(new))
    check("...and hashes with the studio's salt", out[2:3] == [macros._hash_key().hex()], out)
    check("...and created nothing in its shared dir", sorted(os.listdir(shared)) == ["governance_salt"], os.listdir(shared))
finally:
    pass

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
