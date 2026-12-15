#!/usr/bin/env python3
"""Personal access tokens (web/access_tokens.py) against a throwaway WAREHOUSE_DIR: the only credential of the Postgres gateway.
Making one needs re-authentication (password, or for an OIDC/SAML account a provider sign-in of less than 10 minutes ago); it is shown
once and only its hash is stored; the expiry is required and capped; at most 10 live tokens. A token is usable only while the account is
active, not deleted, of a role that may have tokens, without a forced password change and not overdue on two-factor, and only while the
gateway is on. An admin password reset, an MFA reset, deactivation, deletion and a role change to a role without tokens revoke them. A
token is never a key to the HTTP API: every /api route refuses it as a bearer token."""
import os, re, sys, tempfile, time, hashlib, sqlite3
TMP = tempfile.mkdtemp(prefix="pat_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR", "PG_WIRE"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from fastapi.testclient import TestClient
from web import app as app_module, auth, sessions, mfa_policy
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def client(user):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.headers["Authorization"] = "Bearer " + auth.create_access_token(auth.get_user_by_username(user), method="password")
    return c


def db():
    return auth.get_db_connection()


try:
    from web import access_tokens
except Exception as exc:                                    # the module does not exist yet: the whole test fails
    print(f"  [FAIL] web.access_tokens imports -> {exc}")
    sys.exit(1)

try:
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0 WHERE username = 'admin'")
    for name, role in (("alice", "user"), ("bob", "power_user"), ("rita", "release_approver")):
        auth.create_user(name, f"{name}password1", name.title(), role=role)
    alice = auth.get_user_by_username("alice")
    A, B, ADMIN = client("alice"), client("bob"), client("admin")

    print("making a token")
    r = A.post("/api/auth/tokens", json={"name": "laptop"})
    check("without re-authentication: refused", r.status_code == 403, (r.status_code, r.text[:200]))
    r = A.post("/api/auth/tokens", json={"name": "laptop", "password": "wrong-password"})
    check("with a wrong password: refused", r.status_code == 403, (r.status_code, r.text[:200]))
    for days in (0, 366, -1):
        r = A.post("/api/auth/tokens", json={"name": "x", "password": "alicepassword1", "days": days})
        check(f"an expiry of {days} days is refused", r.status_code == 400, (r.status_code, r.text[:200]))
    r = A.post("/api/auth/tokens", json={"name": "x" * 101, "password": "alicepassword1"})
    check("a name over 100 characters is refused", r.status_code == 400, r.status_code)
    r = A.post("/api/auth/tokens", json={"name": "laptop", "password": "alicepassword1"})
    check("with the password: made", r.status_code == 200, (r.status_code, r.text[:200]))
    tok = r.json().get("token", "") if r.status_code == 200 else ""
    info = r.json().get("info", {}) if r.status_code == 200 else {}
    check("it starts with dkw_pat_ and is long", tok.startswith("dkw_pat_") and len(tok) >= 48, tok[:12])
    check("default expiry 90 days", abs(info.get("expires_at", 0) - (time.time() + 90 * 86400)) < 120, info)
    with db() as c:
        row = dict(c.execute("SELECT * FROM access_tokens WHERE user_id = ?", (alice["id"],)).fetchone() or {})
    check("only the SHA-256 is stored", row.get("token_hash") == hashlib.sha256(tok.encode()).hexdigest()
          and tok not in [str(v) for v in row.values()] and tok[8:] not in "".join(str(v) for v in row.values()), row)
    check("scope sql_read", row.get("scope") == "sql_read", row.get("scope"))
    lst = A.get("/api/auth/tokens")
    check("the list shows it without token or hash", lst.status_code == 200 and len(lst.json()) == 1 and tok not in lst.text
          and row.get("token_hash", "x") not in lst.text and lst.json()[0].get("name") == "laptop" and lst.json()[0].get("hint"), lst.text[:300])
    check("the list of another user does not show it", B.get("/api/auth/tokens").json() == [], B.get("/api/auth/tokens").text[:200])
    r = client("rita").post("/api/auth/tokens", json={"name": "x", "password": "ritapassword1"})
    check("a release approver may not make one", r.status_code == 403, r.status_code)

    print("at most 10 live tokens")
    for i in range(9):
        A.post("/api/auth/tokens", json={"name": f"t{i}", "password": "alicepassword1", "days": 1})
    r = A.post("/api/auth/tokens", json={"name": "eleventh", "password": "alicepassword1"})
    check("the eleventh is refused", r.status_code == 409, (r.status_code, r.text[:200]))
    for t in A.get("/api/auth/tokens").json():
        if t["name"].startswith("t"):
            A.delete(f"/api/auth/tokens/{t['id']}")
    live = [t for t in A.get("/api/auth/tokens").json() if t["state"] == "active"]
    check("revoked ones stay listed as revoked but no longer count", len(live) == 1 and len(A.get("/api/auth/tokens").json()) == 10, len(live))
    r = A.post("/api/auth/tokens", json={"name": "again", "password": "alicepassword1", "days": 1})
    check("...so a new one can be made", r.status_code == 200, r.status_code)
    A.delete(f"/api/auth/tokens/{r.json()['info']['id']}")

    print("using it (the gateway's check)")
    def use(t):
        try:
            u = access_tokens.authenticate(t)
            return "ok" if u and u.get("username") == "alice" else f"other {u}"
        except access_tokens.TokenRefused as exc:
            return f"refused:{exc.reason}"
    check("refused while the gateway is off", use(tok) == "refused:disabled", use(tok))
    os.environ["PG_WIRE"] = "on"
    check("usable while it is on", use(tok) == "ok", use(tok))
    check("a made-up token is refused", use("dkw_pat_" + "x" * 43).startswith("refused:"), use("dkw_pat_" + "x" * 43))
    check("a password is refused", use("alicepassword1").startswith("refused:"))
    with db() as c:
        used = c.execute("SELECT last_used_at FROM access_tokens WHERE token_hash = ?", (hashlib.sha256(tok.encode()).hexdigest(),)).fetchone()[0]
    check("last use is recorded", used and abs(used - time.time()) < 60, used)
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (alice["id"],))
    check("refused while a password change is forced", use(tok) == "refused:account", use(tok))
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (alice["id"],))
    check("usable again after it", use(tok) == "ok", use(tok))

    with auth.get_db_connection() as c:
        c.execute("UPDATE mfa_policy SET enabled = 1, roles = '[\"admin\",\"power_user\",\"user\"]', grace_days = 0, enabled_at = 1767225600 WHERE id = 1")
        c.execute("UPDATE users SET created_at = '2026-01-01T00:00:00' WHERE id = ?", (alice["id"],))
    mfa_policy._invalidate()
    check("refused while two-factor is overdue", use(tok) == "refused:mfa", use(tok))
    with auth.get_db_connection() as c:
        c.execute("UPDATE mfa_policy SET enabled = 0 WHERE id = 1")
    mfa_policy._invalidate()
    check("usable when the policy is off again", use(tok) == "ok", use(tok))

    with db() as c:
        c.execute("UPDATE access_tokens SET expires_at = ? WHERE token_hash = ?", (int(time.time()) - 1, hashlib.sha256(tok.encode()).hexdigest()))
    check("an expired token is refused", use(tok) == "refused:expired", use(tok))
    with db() as c:
        c.execute("UPDATE access_tokens SET expires_at = ? WHERE token_hash = ?", (int(time.time()) + 3600, hashlib.sha256(tok.encode()).hexdigest()))

    print("what revokes tokens")
    def fresh(user="alice", pw="alicepassword1"):
        return client(user).post("/api/auth/tokens", json={"name": "n", "password": pw, "days": 1}).json()["token"]
    t2 = fresh()
    auth.reset_user_password(alice["id"], "alicepassword2", chosen_by_self=True)
    check("the user's own password change keeps it", use(t2) == "ok", use(t2))
    A = client("alice")
    auth.reset_user_password(alice["id"], "alicepassword1", chosen_by_self=False)
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (alice["id"],))
    check("an admin's password reset revokes it", use(t2) == "refused:revoked", use(t2))
    check("...the first one too", use(tok) == "refused:revoked", use(tok))
    t3 = fresh()
    r = ADMIN.post(f"/api/users/{alice['id']}/mfa/reset")
    check("an admin's MFA reset revokes it", r.status_code == 200 and use(t3) == "refused:revoked", (r.status_code, use(t3)))
    t4 = fresh()
    auth.update_user(alice["id"], is_active=False)
    check("deactivation revokes it", use(t4) == "refused:revoked", use(t4))
    auth.update_user(alice["id"], is_active=True)
    check("...and it stays revoked after reactivation", use(t4) == "refused:revoked", use(t4))
    t5 = fresh()
    auth.update_user(alice["id"], role="power_user")
    check("a change to another role with tokens keeps it", use(t5) == "ok", use(t5))
    auth.update_user(alice["id"], role="release_approver")
    check("a change to a role without tokens revokes it", use(t5) == "refused:revoked", use(t5))
    auth.update_user(alice["id"], role="user")
    t6 = fresh()
    with auth.get_db_connection() as c:                      # a role change that does not go through update_user (directory sync)
        c.execute("UPDATE users SET role = 'release_approver' WHERE id = ?", (alice["id"],))
    check("a role without tokens is refused at use, whatever changed it", use(t6) == "refused:account", use(t6))
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET role = 'user' WHERE id = ?", (alice["id"],))

    print("the admin's view")
    t7 = fresh()
    r = ADMIN.get(f"/api/users/{alice['id']}/tokens")
    check("an admin lists a user's tokens", r.status_code == 200 and any(x["name"] == "n" for x in r.json()) and t7 not in r.text, r.text[:200])
    check("a non-admin may not", B.get(f"/api/users/{alice['id']}/tokens").status_code == 403)
    check("a non-admin may not revoke them", B.post(f"/api/users/{alice['id']}/tokens/revoke").status_code == 403)
    r = ADMIN.post(f"/api/users/{alice['id']}/tokens/revoke")
    check("an admin revokes them all", r.status_code == 200 and use(t7) == "refused:revoked", (r.status_code, use(t7)))
    t8 = fresh()
    other = client("bob").post("/api/auth/tokens", json={"name": "b", "password": "bobpassword1"}).json()
    r = client("alice").delete(f"/api/auth/tokens/{other['info']['id']}")
    check("a user cannot revoke another user's token", r.status_code == 404 and access_tokens.authenticate(other["token"])["username"] == "bob", r.status_code)
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET deleted_at = '2026-12-15T00:00:00' WHERE id = ?", (alice["id"],))
    check("a deleted account's token is refused", use(t8) in ("refused:account", "refused:revoked"), use(t8))
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET deleted_at = NULL WHERE id = ?", (alice["id"],))
    auth.delete_user(auth.get_user_by_username("bob")["id"])
    try:
        access_tokens.authenticate(other["token"]); gone = False
    except access_tokens.TokenRefused:
        gone = True
    check("deleting the account revokes its tokens", gone)

    print("OIDC / SAML accounts")
    auth.upsert_external_user("olga", "Olga", "user", "oidc")
    olga = auth.get_user_by_username("olga")
    for method, age, want in (("oidc", 0, 200), ("oidc", 601, 403), ("password", 0, 403)):
        jwt_tok = auth.create_access_token(olga, method=method)
        with auth.get_db_connection() as c:
            c.execute("UPDATE sessions SET created_at = created_at - ? WHERE user_id = ? AND method = ?", (age, olga["id"], method))
        O = TestClient(app_module.app, headers={"Authorization": "Bearer " + jwt_tok})
        r = O.post("/api/auth/tokens", json={"name": "o"})
        check(f"OIDC account, session by {method} {age} s old: {want}", r.status_code == want, (r.status_code, r.text[:200]))
        with auth.get_db_connection() as c:
            c.execute("DELETE FROM sessions WHERE user_id = ?", (olga["id"],))

    print("never a key to the HTTP API")
    t9 = fresh()
    P = TestClient(app_module.app, headers={"Authorization": "Bearer " + t9})
    me = P.get("/api/auth/me")
    check("/api/auth/me does not know it", me.status_code == 200 and not me.json().get("authenticated"), me.text[:200])
    schema = app_module.app.openapi()
    ops = [(m.upper(), p) for p, item in schema["paths"].items() for m in item if m.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE")]
    opened = []
    for m, p in ops:
        if not p.startswith("/api/") or p.startswith("/api/pgwire/"):
            continue
        url = re.sub(r"\{[^}]+\}", "x", p)
        if app_module.is_public_api(m, url):
            continue
        r = P.request(m, url, json={} if m in ("POST", "PUT", "PATCH") else None)
        if r.status_code != 401:
            opened.append(f"{m} {p} -> {r.status_code}")
    check(f"every non-public /api route refuses it ({len(ops)} operations)", not opened, opened[:15])

    print("audit")
    from web.governance import store
    c = store.get_db()
    rows = [dict(r) for r in c.execute("SELECT * FROM governance_audit WHERE action LIKE 'TOKEN_%'").fetchall()]
    c.close()
    text = " ".join(str(v) for r in rows for v in r.values())
    check("TOKEN_CREATE and TOKEN_REVOKE are audited", any(r["action"] == "TOKEN_CREATE" for r in rows) and any(r["action"] == "TOKEN_REVOKE" for r in rows), [r["action"] for r in rows][:10])
    check("no token in the audit", "dkw_pat_" not in text)
finally:
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
