#!/usr/bin/env python3
"""Identities of the supplier portal (web/portal_admin.py, web/groups.py `kind`), against a throwaway WAREHOUSE_DIR:
part 1 = audiences (one IAM group per supplier organisation), the approver team, invitations of supplier accounts;
part 2 = idle timeout and expiry of supplier sessions, the approver's confinement in the studio.
    ci/run_test.sh portal_identities"""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="pident_")
os.environ["WAREHOUSE_DIR"] = os.path.join(TMP, "warehouse"); os.makedirs(os.environ["WAREHOUSE_DIR"])
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_SECRETS_DIR",
          "WEBAUTHN_RP_ID", "WEBAUTHN_ORIGINS", "PORTAL", "PORTAL_IDLE_MINUTES", "PORTAL_ACCOUNT_MONTHS"):
    os.environ.pop(v, None)
os.environ["LOGIN_THROTTLE"] = "off"
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
os.environ["PORTAL_PUBLIC_URL"] = "https://portal.example.test"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, ".."))); sys.path.insert(0, HERE)
from fastapi.testclient import TestClient  # noqa: E402
from web import app as app_module, auth, groups  # noqa: E402

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d and not c else ""))
    if not c:
        FAIL.append(n)


def client(user):
    c = TestClient(app_module.app, client=("203.0.113.30", 4000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(user))
    return c


def raises(fn, exc=ValueError):
    try:
        fn()
    except exc:
        return True
    return False


try:
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    A = client(admin)
    power = auth.create_user("pow1", "powerpw123", "Power", role="power_user")
    plain = auth.create_user("plain1", "plainpw123", "Plain", role="user")

    print("part 1: audiences, approver team, invitations")
    r = A.post("/api/portal/audiences", json={"name": "supplier_acme", "description": "ACME Ltd"})
    acme = r.json().get("audience", {}) if r.status_code == 200 else {}
    check("an admin creates an audience", r.status_code == 200 and acme.get("kind") == "audience", (r.status_code, r.text[:300]))
    beta = A.post("/api/portal/audiences", json={"name": "supplier_beta"}).json().get("audience", {})
    r = A.get("/api/portal/audiences")
    check("the audiences are listed", r.status_code == 200 and {a["name"] for a in r.json().get("audiences", [])} == {"supplier_acme", "supplier_beta"}, r.text[:300])

    print("compose gives the studio the public addresses its links are built from")
    import yaml
    with open(os.path.join(HERE, "..", "docker-compose.yml")) as f:
        services = yaml.safe_load(f)["services"]
    env = {n: dict(e.split("=", 1) for e in services[n]["environment"]) for n in ("datakilnworks-studio", "datakilnworks-portal")}
    studio_env, portal_env = env["datakilnworks-studio"], env["datakilnworks-portal"]
    check("the studio (it issues the enrolment links) gets the portal's own PORTAL_PUBLIC_URL",
          studio_env.get("PORTAL_PUBLIC_URL") == portal_env["PORTAL_PUBLIC_URL"], studio_env.get("PORTAL_PUBLIC_URL"))
    check("the studio gets STUDIO_PUBLIC_URL (review links in notifications)", "${STUDIO_PUBLIC_URL" in studio_env.get("STUDIO_PUBLIC_URL", ""), studio_env.get("STUDIO_PUBLIC_URL"))

    print("invite_creates_external")
    r = A.post(f"/api/portal/audiences/{acme.get('id')}/invite", json={"username": "jan.acme", "display_name": "Jan (ACME)"})
    j = r.json() if r.status_code == 200 else {}
    u = j.get("user") or {}
    check("the invitation answers 200", r.status_code == 200, (r.status_code, r.text[:300]))
    check("...with an external, passkey-only account", u.get("role") == "external" and u.get("passwordless") in (True, 1), u)
    check("...member of exactly that audience", groups.groups_of_user(u.get("id", "")) == [{"id": acme.get("id"), "name": "supplier_acme"}], groups.groups_of_user(u.get("id", "")))
    check("...and an enrolment link on the PORTAL's address", str(j.get("enroll_url", "")).startswith("https://portal.example.test/?enroll="), j.get("enroll_url"))
    check("audience_of names it", groups.audience_of(auth.get_user_by_id(u.get("id", "")) or {}) == acme.get("id"))
    check("an internal account has no audience", groups.audience_of(plain) is None)
    r = A.post(f"/api/portal/audiences/{acme.get('id')}/invite", json={"username": "jan.acme"})
    check("inviting a taken username is refused", r.status_code in (400, 409), r.status_code)
    r = A.post(f"/api/portal/audiences/{plain['id']}/invite", json={"username": "x.y"})
    check("inviting into something that is not an audience is 404", r.status_code == 404, r.status_code)
    check("...and created no account", auth.get_user_by_username("x.y") is None)

    print("one_audience_only")
    check("adding the supplier to a second audience raises", raises(lambda: groups.add_members(beta["id"], [u["id"]], "admin")))
    r = A.post(f"/api/groups/{beta['id']}/members", json={"user_ids": [u["id"]]})
    check("...and the API answers 409", r.status_code == 409, (r.status_code, r.text[:200]))
    plain_group = groups.create_group("analysts", "", "admin")
    check("adding the supplier to a plain group is refused too", raises(lambda: groups.add_members(plain_group["id"], [u["id"]], "admin")))
    check("...so the supplier is still in exactly one group", len(groups.groups_of_user(u["id"])) == 1)

    print("internal_not_in_audience")
    check("adding a user-role account to an audience is refused", raises(lambda: groups.add_members(acme["id"], [plain["id"]], "admin")))
    check("...an admin too", raises(lambda: groups.add_members(acme["id"], [admin["id"]], "admin")))
    check("an audience cannot get a directory mapping", raises(lambda: groups.set_mapping(acme["id"], "ldap", "cn=x,dc=y", "admin")))
    check("a plain group with internal members cannot become an audience",
          raises(lambda: (groups.add_members(plain_group["id"], [plain["id"]], "admin"), groups.set_kind(plain_group["id"], "audience", "admin"))))
    check("an unknown kind is refused", raises(lambda: groups.set_kind(plain_group["id"], "suppliers", "admin")))

    print("one_approver_team")
    team1 = groups.create_group("approvers", "", "admin")
    team2 = groups.create_group("approvers2", "", "admin")
    r = A.put("/api/portal/approver-team", json={"group_id": team1["id"]})
    check("an admin sets the approver team", r.status_code == 200 and groups.approver_team_id() == team1["id"], (r.status_code, r.text[:200]))
    A.put("/api/portal/approver-team", json={"group_id": team2["id"]})
    check("setting a second one replaces the first", groups.approver_team_id() == team2["id"] and groups.get_group(team1["id"]).get("kind") == "")
    check("a supplier cannot join the approver team", raises(lambda: groups.add_members(team2["id"], [u["id"]], "admin")))
    check("an audience cannot be the approver team", A.put("/api/portal/approver-team", json={"group_id": acme["id"]}).status_code in (400, 409))
    check("...and the team is unchanged", groups.approver_team_id() == team2["id"])

    print("enrolment links")
    r = A.post(f"/api/portal/users/{u['id']}/link")
    check("an admin issues a new enrolment link for a supplier", r.status_code == 200 and r.json().get("enroll_url", "").startswith("https://portal.example.test/?enroll="), r.text[:200])
    check("...but not for an internal account", A.post(f"/api/portal/users/{plain['id']}/link").status_code in (400, 404))

    print("non_admin_refused")
    P = client(power)
    for m, path, body in (("POST", "/api/portal/audiences", {"name": "x"}), ("GET", "/api/portal/audiences", None),
                          ("POST", f"/api/portal/audiences/{acme['id']}/invite", {"username": "z"}), ("POST", f"/api/portal/users/{u['id']}/link", None),
                          ("PUT", "/api/portal/approver-team", {"group_id": team1["id"]})):
        r = P.request(m, path, json=body)
        check(f"a power user gets 403 on {m} {path}", r.status_code == 403, r.status_code)

    print("part 2: idle timeout, expiry, approver gate")
    import sqlite3, time
    from web import portal_admin, sessions
    from web.portal import portal as portal_app, PORTAL_COOKIE
    ext = auth.get_user_by_id(u["id"])
    r = A.post(f"/api/portal/audiences/{acme['id']}/invite", json={"username": "kim.acme"})
    kim = auth.get_user_by_id(r.json()["user"]["id"])
    kim_link = r.json()["enroll_url"].split("enroll=", 1)[1]           # not used yet: kim has not enrolled
    year = 365 * 86400
    check("the invitation sets the account expiry about 12 months ahead", kim.get("expires_at") and abs(int(kim["expires_at"]) - (time.time() + year)) < 3 * 86400, kim.get("expires_at"))

    def store_of(tok):          # a supplier's session is in the portal's own store (web/portal_state.py), everyone else's in auth.db
        import jwt as _jwt
        return "portal" if _jwt.decode(tok, options={"verify_signature": False}).get("role") == "external" else "studio"

    def sid_row(tok):
        import jwt as _jwt
        sid = _jwt.decode(tok, options={"verify_signature": False})["sid"]
        with sessions._conn(store_of(tok)) as c:
            return c.execute("SELECT * FROM sessions WHERE secret_hash = ?", (sessions._hash(sid),)).fetchone()

    def age(tok, minutes):
        row = sid_row(tok)
        with sessions._conn(store_of(tok)) as c:
            c.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (int(time.time()) - minutes * 60, row["id"]))
        sessions._last_touch.clear()

    print("external_idle_30_min")
    etok = auth.create_access_token(ext)
    check("an external session records a 30 minute idle limit", sid_row(etok)["idle_limit"] == 1800, dict(sid_row(etok)))
    atok = auth.create_access_token(admin)
    check("an admin session has none", sid_row(atok)["idle_limit"] == 0)
    age(etok, 29)
    check("29 minutes idle: still live", auth.session_user(etok, surface="portal") is not None)
    age(etok, 31); age(atok, 31)
    check("31 minutes idle: refused", auth.session_user(etok, surface="portal") is None)
    check("...and revoked (not only refused)", sid_row(etok)["revoked_at"] and sid_row(etok)["revoked_reason"] == "idle", dict(sid_row(etok)))
    check("an admin session idle as long is still live (SESSION_IDLE_MINUTES=0)", auth.session_user(atok) is not None)
    os.environ["SESSION_IDLE_MINUTES"] = "10"
    try:
        t2 = auth.create_access_token(ext); age(t2, 11)
        check("the stricter of SESSION_IDLE_MINUTES and the role limit applies", auth.session_user(t2, surface="portal") is None)
    finally:
        os.environ.pop("SESSION_IDLE_MINUTES", None)

    print("expiry_ends_open_session")
    ktok = auth.create_access_token(kim)
    pc = TestClient(portal_app); pc.cookies.set(PORTAL_COOKIE, ktok)
    check("kim's portal session works", pc.get("/portal/api/me").status_code == 200)
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET expires_at = ? WHERE id = ?", (int(time.time()) - 1, kim["id"]))
    check("account_expired is true", auth.account_expired(auth.get_user_by_id(kim["id"])))
    check("the next request on the open session is 401", pc.get("/portal/api/me").status_code == 401)
    check("session_user refuses it", auth.session_user(ktok, surface="portal") is None)
    check("a new session is refused too", auth.session_user(auth.create_access_token(auth.get_user_by_id(kim["id"])), surface="portal") is None)
    r = TestClient(portal_app).post("/portal/api/auth/enroll/options", json={"token": kim_link})
    check("an unused enrolment link of an expired account is refused", r.status_code == 400 and "not valid" in r.text, (r.status_code, r.text[:200]))
    from web import webauthn_auth
    try:
        webauthn_auth.enrollment_user(kim_link); refused = False
    except webauthn_auth.WebAuthnError:
        refused = True
    check("...also by enrollment_user itself (so registration cannot finish either)", refused)
    r = A.post(f"/api/portal/users/{kim['id']}/renew")
    check("an admin renews the account", r.status_code == 200 and abs(int(r.json().get("expires_at", 0)) - (time.time() + year)) < 3 * 86400, r.text[:200])
    check("a new sign-in works after the renewal", auth.session_user(auth.create_access_token(auth.get_user_by_id(kim["id"])), surface="portal") is not None)
    check("...and the unused link is valid again", webauthn_auth.enrollment_user(kim_link)["id"] == kim["id"])
    check("renew is only for supplier accounts", A.post(f"/api/portal/users/{plain['id']}/renew").status_code in (400, 404))
    check("renew is admin-only", P.post(f"/api/portal/users/{kim['id']}/renew").status_code == 403)
    check("internal accounts never expire this way", not auth.account_expired({**plain, "expires_at": 1}))

    print("lifecycle_loop_audits_once")
    t3 = auth.create_access_token(auth.get_user_by_id(kim["id"]))
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET expires_at = ?, expiry_noted_at = NULL WHERE id = ?", (int(time.time()) - 1, kim["id"]))
    portal_admin.portal_lifecycle_tick(); portal_admin.portal_lifecycle_tick()
    row = sid_row(t3)
    check("the expired account's sessions are revoked", row["revoked_at"] is not None, dict(row))
    gdb = sqlite3.connect(os.path.join(os.environ["WAREHOUSE_DIR"], ".metadata", "governance.db"))
    n = gdb.execute("SELECT COUNT(*) FROM governance_audit WHERE action = 'PORTAL_ACCOUNT_EXPIRED' AND object = ?", (f"user:{kim['username']}",)).fetchone()[0]
    check("exactly one account_expired audit row after two ticks", n == 1, n)
    check("the account is kept (not deleted, not deactivated)", (auth.get_user_by_id(kim["id"]) or {}).get("is_active") == 1)

    print("approver_confined")
    appr = auth.create_user("appr1", "approverpw1", "Approver", role="release_approver")
    groups.add_members(team2["id"], [appr["id"]], "admin")
    AP = client(appr)
    r = AP.get("/api/auth/me")
    check("an approver reaches /api/auth/me", r.status_code == 200 and r.json().get("authenticated") is True, r.text[:200])
    r = AP.get("/api/portal/review")
    check("...and GET /api/portal/review", r.status_code == 200, (r.status_code, r.text[:200]))
    for m, path in (("GET", "/api/catalogs"), ("POST", "/api/sql/execute"), ("GET", "/api/users"), ("GET", "/api/portal/audiences"),
                    ("GET", "/api/notebooks/access"), ("GET", "/api/jobs"), ("GET", "/api/portal/reviewers")):
        st = AP.request(m, path, json={} if m == "POST" else None).status_code
        check(f"an approver gets 403 on {m} {path}", st == 403, st)
    check("an approver still reaches the sessions list and two-factor status", AP.get("/api/auth/sessions").status_code == 200 and AP.get("/api/auth/mfa/status").status_code == 200)
    check("the page shell stays reachable", AP.get("/").status_code == 200)
    check("an admin is not confined by that gate", A.get("/api/catalogs").status_code == 200)
    outsider = auth.create_user("appr2", "approverpw2", "Not in team", role="release_approver")
    check("an approver outside the team gets 403 on the review list", client(outsider).get("/api/portal/review").status_code == 403)
except BaseException:                       # a crash is a failure, never a silent pass
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
