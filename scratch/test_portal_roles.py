#!/usr/bin/env python3
"""Roles `external` (supplier accounts of the portal) and `release_approver`, and the two session surfaces (web/auth.py
`session_user(token, surface=)`), against a throwaway WAREHOUSE_DIR:
  * an auth.db made before these roles existed (old CHECK on `users.role`) is migrated with every row and column intact;
  * the studio refuses an external session (401, /api/auth/me says not signed in), the portal surface refuses an internal one;
  * a role switch to or from `external` is refused;
  * for an external account the default `warehouse` catalog is NOT implicitly open (an audience reads only what it was granted).
    ci/run_test.sh portal_roles"""
import os, sqlite3, subprocess, sys, tempfile
TMP = tempfile.mkdtemp(prefix="proles_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
from web import auth, permissions  # noqa: E402

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


try:
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")

    print("old_db_migrates")
    old_dir = os.path.join(TMP, "old", ".metadata"); os.makedirs(old_dir)
    cur = sqlite3.connect(auth.secret_path("auth.db") if hasattr(auth, "secret_path") else os.path.join(os.environ["WAREHOUSE_DIR"], ".metadata", "auth.db"))
    ddl = cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
    cols = [r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()]
    cur.close()
    import re
    old_ddl = re.sub(r"CHECK\s*\(\s*role IN \([^)]*\)\s*\)", "CHECK(role IN ('admin', 'power_user', 'user'))", ddl)
    old = sqlite3.connect(os.path.join(old_dir, "auth.db"))
    old.execute(old_ddl)
    old.execute("CREATE INDEX idx_users_probe ON users(display_name)")
    rows = []
    for i, role in enumerate(("admin", "power_user", "user")):
        vals = {c: None for c in cols}
        vals.update(id=f"u{i}", username=f"old{i}", password_hash=f"h{i}", display_name=f"Old {i}", role=role, is_active=1,
                    created_at="2025-01-01 00:00:00", auth_source="local", totp_enabled=0, totp_last_step=0, totp_failures=0,
                    totp_locked_until=0, mfa_exempt=0, scim_managed=0, passwordless=0, must_change_password=0,
                    scim_extra=f"extra{i}", last_login_at=f"2025-02-0{i+1} 00:00:00")
        vals = {k: v for k, v in vals.items() if k in cols}
        old.execute(f"INSERT INTO users ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})", list(vals.values()))
        rows.append(vals)
    old.commit(); old.close()
    script = r"""
import json, os, sys, sqlite3
sys.path.insert(0, sys.argv[1])
from web import auth
auth.init_auth_db()
db = sqlite3.connect(os.path.join(os.environ['WAREHOUSE_DIR'], '.metadata', 'auth.db')); db.row_factory = sqlite3.Row
rows = [dict(r) for r in db.execute("SELECT * FROM users WHERE id LIKE 'u_' ORDER BY id")]
idx = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='users'")]
ok = db.execute('PRAGMA integrity_check').fetchone()[0]
u = auth.create_user('ext1', 'externalpw1', 'Ext', role='external')
print(json.dumps({'rows': rows, 'idx': idx, 'integrity': ok, 'ext_role': u['role']}))
"""
    env = dict(os.environ, WAREHOUSE_DIR=os.path.join(TMP, "old"))
    p = subprocess.run([sys.executable, "-c", script, ROOT], env=env, capture_output=True, text=True)
    import json
    out = json.loads(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 and p.stdout.strip() else None
    check("the migration ran", out is not None, (p.stdout + p.stderr)[-1500:])
    if out:
        check("all 3 rows survive with every column value", [{k: r[k] for k in rows[0]} for r in out["rows"]] == rows, out["rows"])
        check("the table's own index is recreated", "idx_users_probe" in out["idx"], out["idx"])
        check("integrity check ok", out["integrity"] == "ok", out["integrity"])
        check("an external account can be created afterwards", out["ext_role"] == "external", out)

    print("roles")
    check("auth.ROLES lists the five roles", getattr(auth, "ROLES", None) == ("admin", "power_user", "user", "release_approver", "external"),
          getattr(auth, "ROLES", None))
    check("auth.INTERNAL_ROLES is every role but external", getattr(auth, "INTERNAL_ROLES", None) == ("admin", "power_user", "user", "release_approver"),
          getattr(auth, "INTERNAL_ROLES", None))
    ext = auth.create_passwordless_user("supplier1", "Supplier One", role="external")
    appr = auth.create_user("approver1", "approverpw1", "Approver", role="release_approver")
    plain = auth.create_user("plain1", "plainpw123", "Plain", role="user")
    admin = auth.get_user_by_username("admin")
    check("an external passkey-only account can be created", ext["role"] == "external")
    check("a release_approver account can be created", appr["role"] == "release_approver")

    print("studio_refuses_external")
    tok = auth.create_access_token(ext)
    check("session_user(tok) is None on the studio surface", auth.session_user(tok) is None)
    try:
        pu = auth.session_user(tok, surface="portal")
    except TypeError as e:
        pu = None
    check("session_user(tok, surface='portal') is the user", (pu or {}).get("id") == ext["id"], pu)
    from fastapi.testclient import TestClient
    from web import app as app_module
    tc = TestClient(app_module.app, client=("203.0.113.9", 5000))
    tc.cookies.set(auth.COOKIE_NAME, tok)
    r = tc.get("/api/catalogs")
    check("GET /api/catalogs with an external cookie is 401", r.status_code == 401, (r.status_code, r.text[:200]))
    r = tc.get("/api/auth/me")
    check("GET /api/auth/me says not signed in", r.status_code == 200 and r.json().get("authenticated") is False, r.text[:200])
    r = TestClient(app_module.app).get("/api/catalogs", headers={"Authorization": f"Bearer {tok}"})
    check("...and as a bearer token too", r.status_code == 401, r.status_code)

    print("external accounts only come from a portal invitation")
    adm = TestClient(app_module.app, client=("203.0.113.9", 5000)); adm.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
    r = adm.post("/api/users", json={"username": "viaapi", "password": "viaapipw123", "role": "external"})
    check("POST /api/users with role external is 400", r.status_code == 400 and auth.get_user_by_username("viaapi") is None, (r.status_code, r.text[:200]))
    r = adm.post("/api/users/passkey-only", json={"username": "viaapi2", "role": "external"})
    check("POST /api/users/passkey-only with role external is 400", r.status_code == 400 and auth.get_user_by_username("viaapi2") is None, (r.status_code, r.text[:200]))

    print("portal_refuses_internal")
    atok = auth.create_access_token(admin)
    try:
        check("an admin session is None on the portal surface", auth.session_user(atok, surface="portal") is None)
        check("an approver session is None on the portal surface", auth.session_user(auth.create_access_token(appr), surface="portal") is None)
    except TypeError as e:
        check("session_user takes a surface", False, e)
    check("the admin session still works in the studio", (auth.session_user(atok) or {}).get("id") == admin["id"])
    check("an approver session works in the studio surface", (auth.session_user(auth.create_access_token(appr)) or {}).get("id") == appr["id"])
    try:
        auth.session_user(atok, surface="elsewhere"); bad = False
    except ValueError:
        bad = True
    except TypeError:
        bad = False
    check("an unknown surface is an error, not a pass", bad)

    print("role_switch_refused")
    for uid, role, what in ((plain["id"], "external", "user -> external"), (ext["id"], "user", "external -> user"),
                            (ext["id"], "admin", "external -> admin"), (appr["id"], "external", "release_approver -> external")):
        try:
            auth.update_user(uid, role=role); raised = False
        except ValueError:
            raised = True
        check(f"{what} is refused", raised)
        check(f"...and the role is unchanged ({what})", auth.get_user_by_id(uid)["role"] != role)
    check("user -> release_approver is allowed", (auth.update_user(plain["id"], role="release_approver") or {}).get("role") == "release_approver")
    auth.update_user(plain["id"], role="user")
    try:
        auth.create_user("bad1", "badpassword1", "Bad", role="superuser"); raised = False
    except ValueError:
        raised = True
    check("an unknown role is still refused", raised)

    print("audience_without_grant_cannot_read_warehouse")
    check("an external account does not get the warehouse catalog implicitly",
          permissions.can_user_access_catalog(dict(ext), "warehouse") is False)
    check("a release_approver does not either", permissions.can_user_access_catalog(dict(appr), "warehouse") is False)
    check("a plain user still does", permissions.can_user_access_catalog(dict(plain), "warehouse") is True)
    check("a power user still does", permissions.can_user_access_catalog({"id": "p", "username": "p", "role": "power_user"}, "warehouse") is True)
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
