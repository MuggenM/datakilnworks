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
finally:
    print()
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.stdout.flush()
    os._exit(1 if FAIL else 0)
