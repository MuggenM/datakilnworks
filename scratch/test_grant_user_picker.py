#!/usr/bin/env python3
"""Picking the user of a catalog grant: `GET /api/principals` lists accounts for the grant dialogs' dropdown (admins and power users:
without typing too; everyone: at least 2 letters), never supplier (external), deactivated or deleted accounts; a catalog grant to a
username that does not exist is refused (it used to be stored as typed: 'handtes1').
    ci/run_test.sh grant_user_picker
Throwaway warehouse, in-process API."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="gpick_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from fastapi.testclient import TestClient  # noqa: E402
from web import auth  # noqa: E402
import web.app as app_module  # noqa: E402

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

for name, role in (("handtest1", "user"), ("lead_power", "power_user"), ("bob", "user"), ("gone", "user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
    c.execute("UPDATE users SET is_active = 0 WHERE username = 'gone'")
    # a supplier account, as a portal invitation makes it
    c.execute("INSERT INTO users (id, username, password_hash, display_name, role, auth_source, created_at) VALUES ('ext1', 'supplier1', 'x', 'Supplier', 'external', 'local', datetime('now'))")

def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl
ADMIN, POWER, BOB = client("admin"), client("lead_power"), client("bob")
names = lambda r: [u["name"] for u in r.json().get("users", [])]

print("the dropdown's list")
r = ADMIN.get("/api/principals?q=")
check("an admin gets the accounts without typing", {"admin", "handtest1", "lead_power", "bob"} <= set(names(r)), r.text)
check("...never a supplier, deactivated account", not {"supplier1", "gone"} & set(names(r)), names(r))
check("...with their display names", any(u.get("display_name") == "Handtest1" for u in r.json()["users"]), r.text)
r = POWER.get("/api/principals?q=")
check("a power user too (they manage their own catalogs)", "handtest1" in names(r), r.text)
r = BOB.get("/api/principals?q=")
check("a plain user gets no accounts without typing (as before)", names(r) == [], r.text)
r = ADMIN.get("/api/principals?q=hand")
check("typing narrows it", names(r) == ["handtest1"], names(r))
r = ADMIN.get("/api/principals?q=supp")
check("a supplier is not found by name either", names(r) == [], names(r))

print("a grant names an existing account")
ADMIN.post("/api/catalogs", json={"name": "Lake", "id": "lake"})
r = ADMIN.post("/api/catalogs/lake/permissions", json={"username": "handtes1", "permission": "READ"})
check("a grant to a username that does not exist is refused", r.status_code == 404 and "handtes1" in r.text, (r.status_code, r.text))
perms = ADMIN.get("/api/catalogs/lake/permissions").json()
check("...and nothing is stored", "handtes1" not in str(perms), perms)
r = ADMIN.post("/api/catalogs/lake/permissions", json={"username": "handtest1", "permission": "READ"})
check("a grant to an existing account works", r.status_code == 200, (r.status_code, r.text))
r = ADMIN.post("/api/catalogs/lake/permissions", json={"username": "supplier1", "permission": "READ"})
check("a grant to a supplier account is refused", r.status_code in (400, 404), (r.status_code, r.text))

print("a dashboard grant names an existing account")
did = (lambda d: (d.get("dashboard") or d)["id"])(ADMIN.post("/api/dashboards", json={"name": "Shared board", "description": ""}).json())
r = ADMIN.post(f"/api/dashboards/{did}/permissions/grant", json={"user": "handtes1", "level": "viewer"})
check("a dashboard grant to a username that does not exist is refused", r.status_code == 404 and "handtes1" in r.text, (r.status_code, r.text))
perms = ADMIN.get(f"/api/dashboards/{did}/permissions").json()
check("...and nothing is stored", "handtes1" not in str(perms), perms)
r = ADMIN.post(f"/api/dashboards/{did}/permissions/grant", json={"user": "supplier1", "level": "viewer"})
check("a dashboard grant to a supplier account is refused", r.status_code == 400, (r.status_code, r.text))
r = ADMIN.post(f"/api/dashboards/{did}/permissions/grant", json={"user": "handtest1", "level": "viewer"})
check("a dashboard grant to an existing account works", r.status_code == 200 and "handtest1" in str(ADMIN.get(f"/api/dashboards/{did}/permissions").json()),
      (r.status_code, r.text))

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
