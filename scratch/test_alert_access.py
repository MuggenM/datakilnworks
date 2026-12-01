#!/usr/bin/env python3
"""Access rules of SQL alerts (/api/alerts*, web/alerts.py) against a throwaway WAREHOUSE_DIR with real Delta tables:
the owner is always the session's user; a check has the owner's rights, as in the SQL editor (catalog access, masks); only the owner
or an admin changes, runs or deletes an alert; a private alert is 404 for everyone else; someone an alert is shared with sees its
status, never values or errors computed with the owner's rights; a saved query must be readable by the owner and unchanged since
the alert was saved; no check runs for an owner without an active studio account. Also the upgrade of an older database."""
import os, sqlite3, sys, tempfile
TMP = tempfile.mkdtemp(prefix="alerts_")
WH = os.path.join(TMP, "warehouse")
os.makedirs(os.path.join(WH, "dbo")); os.makedirs(os.path.join(WH, "catalogs", "private", "dbo")); os.makedirs(os.path.join(WH, ".metadata"))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(os.path.join(WH, "dbo", "people"), pa.table({"name": ["SECRET-NAME"], "n": [7]}))
write_deltalake(os.path.join(WH, "catalogs", "private", "dbo", "t"), pa.table({"v": ["SECRET-CATALOG"]}))

from unittest import mock
from fastapi.testclient import TestClient
from web import alerts, auth, groups
import web.app as app_module
from web.governance import policies, store, tags

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)

def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c

for name in ("alice", "bob", "carol"):
    auth.create_user(name, "userpass1234", name.title(), role="user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, BOB = client("admin"), client("alice"), client("bob")
assert ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"}).status_code == 200
store.init_governance_db()
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", column_name="name", tag_key="pii", tag_value="name")
policies.create_policy({"name": "mask names", "tag_key": "pii", "mask_type": "redact", "except_roles": ["admin"]}, "admin")

MASKED = {"custom_query": "SELECT name FROM warehouse.dbo.people", "target_column": "name", "operator": "is_not_null"}
PRIVATE = {"custom_query": "SELECT v FROM private.dbo.t", "target_column": "v", "operator": "is_not_null"}
def make(c, body, headers=None, **extra):
    return c.post("/api/alerts", json={"name": "a", "is_enabled": False, **body, **extra}, headers=headers or {})
def run(c, alert_id, **kw):
    return c.post(f"/api/alerts/{alert_id}/run", **kw)
def stored(alert_id):
    return alerts.get_alert(alert_id)
def save_query(c, sql, name="q"):
    r = c.post("/api/queries", json={"name": name, "query_text": sql})
    assert r.status_code == 200, r.text
    return r.json()["id"]

print("the owner is the session's user")
for label, kw in (("nothing", {}), ("X-User: admin", {"headers": {"X-User": "admin"}}), ("user=admin in the body", {"user": "admin"}),
                  ("X-User: system", {"headers": {"X-User": "system"}})):
    a = make(BOB, MASKED, **kw).json()
    check(f"sending {label}: bob's alert belongs to bob", a.get("user_id") == "bob", a.get("user_id"))
    res = run(BOB, a["id"], headers=kw.get("headers") or {})
    check(f"sending {label}: bob's check sees the masked value", res.status_code == 200 and res.json()["error"] is None
          and res.json()["observed_value"] and "SECRET" not in res.text, res.text)

print("the catalog rules of the SQL editor apply")
check("control: the SQL editor refuses bob", "Access denied" in BOB.post("/api/sql/execute", json={"query": PRIVATE["custom_query"]}).text)
a = make(BOB, PRIVATE).json()
res = run(BOB, a["id"])
check("bob's check on a catalog he cannot read ends in ERROR", res.json().get("state") == "ERROR" and "Access denied" in str(res.json().get("error")), res.text)
check("and returns no data", "SECRET" not in res.text and "SECRET" not in str(stored(a["id"])), res.text)
alerts.execute_alert_check(a["id"])
check("the scheduler's check is refused too", stored(a["id"])["state"] == "ERROR" and "SECRET" not in str(stored(a["id"])), stored(a["id"]))
res = run(BOB, make(BOB, {"custom_query": "SELECT max(n) AS n FROM warehouse.dbo.people", "target_column": "n", "operator": ">", "threshold_value": 5}).json()["id"])
check("a query bob may run still works", res.json().get("state") == "TRIGGERED" and res.json().get("observed_value") == "7", res.text)
res = run(ADMIN, make(ADMIN, PRIVATE).json()["id"])
check("an admin's own check reads the catalog", res.json().get("observed_value") == "SECRET-CATALOG", res.text)

print("a private alert")
p = make(ADMIN, MASKED, name="admin-private", is_shared=False).json()["id"]
run(ADMIN, p)
for label, r in (("read", BOB.get(f"/api/alerts/{p}")), ("history", BOB.get(f"/api/alerts/{p}/history")), ("run", run(BOB, p, headers={"X-User": "admin"})),
                 ("edit", BOB.put(f"/api/alerts/{p}", json={"name": "x", "user": "admin"})), ("mute", BOB.post(f"/api/alerts/{p}/mute")),
                 ("switch on", BOB.post(f"/api/alerts/{p}/toggle")), ("delete", BOB.delete(f"/api/alerts/{p}?user=admin"))):
    check(f"{label} by another user is 404, like an unknown alert", r.status_code == 404 and "SECRET" not in r.text, (r.status_code, r.text))
check("an unknown alert is 404 on every route", all(x.status_code == 404 for x in (
    BOB.get("/api/alerts/nope"), BOB.get("/api/alerts/nope/history"), run(BOB, "nope"), BOB.put("/api/alerts/nope", json={"name": "x"}),
    BOB.post("/api/alerts/nope/mute"), BOB.post("/api/alerts/nope/toggle"), BOB.delete("/api/alerts/nope"))))
for label, r in (("list", BOB.get("/api/alerts?user=admin", headers={"X-User": "admin"})), ("summary", BOB.get("/api/alerts/summary?user=admin", headers={"X-User": "admin"}))):
    check(f"it is not in another user's {label}", r.status_code == 200 and "admin-private" not in r.text, r.text)
check("nothing about it changed", stored(p) and stored(p)["name"] == "admin-private" and not stored(p)["is_muted"] and not stored(p)["is_enabled"], stored(p))

print("a shared alert")
s = make(ADMIN, MASKED, name="admin-shared", is_enabled=True).json()["id"]
run(ADMIN, s)
alerts_db = alerts.get_db_connection
with alerts_db() as c: c.execute("UPDATE sql_alerts SET last_error = 'Could not convert SECRET-ERROR' WHERE id = ?", (s,))
with alerts_db() as c: c.execute("UPDATE alert_evaluations SET error_message = 'Could not convert SECRET-ERROR' WHERE alert_id = ?", (s,))
views = {"list": BOB.get("/api/alerts"), "summary": BOB.get("/api/alerts/summary"), "detail": BOB.get(f"/api/alerts/{s}"), "history": BOB.get(f"/api/alerts/{s}/history")}
for label, r in views.items():
    check(f"{label}: another user gets no value or error computed with the owner's rights", r.status_code == 200 and "SECRET" not in r.text, r.text)
row = next((x for x in views["list"].json() if x["id"] == s), {})
check("the status is visible, marked as not theirs to manage", row.get("state") == "TRIGGERED" and row.get("can_manage") is False, row)
check("it counts in their bell", any(x["id"] == s for x in views["summary"].json()["recent_triggered"]), views["summary"].text)
check("the history shows when it was checked and the status", len(views["history"].json()) >= 1 and views["history"].json()[0]["state"] == "TRIGGERED", views["history"].text)
for label, r in (("run", run(BOB, s)), ("edit", BOB.put(f"/api/alerts/{s}", json=PRIVATE)), ("mute", BOB.post(f"/api/alerts/{s}/mute")),
                 ("switch off", BOB.post(f"/api/alerts/{s}/toggle")), ("delete", BOB.delete(f"/api/alerts/{s}"))):
    check(f"{label} by another user is 403", r.status_code == 403 and "SECRET" not in r.text, (r.status_code, r.text))
check("nothing about it changed", stored(s) and stored(s)["custom_query"] == MASKED["custom_query"] and not stored(s)["is_muted"] and stored(s)["is_enabled"], stored(s))
check("the owner sees the value, the error and the history", all("SECRET-NAME" in r.text and "SECRET-ERROR" in r.text for r in
      (ADMIN.get(f"/api/alerts/{s}"), ADMIN.get(f"/api/alerts/{s}/history"))) and "SECRET-NAME" in ADMIN.get("/api/alerts").text)

print("the owner and an admin manage an alert")
b = make(BOB, MASKED, name="bob-private", is_shared=False).json()
check("the creator is told they can manage it", b.get("can_manage") is True, b)
r = BOB.put(f"/api/alerts/{b['id']}", json={"name": "bob-renamed"})
check("the owner edits", r.status_code == 200 and r.json()["name"] == "bob-renamed" and r.json().get("can_manage") is True, r.text)
check("the owner mutes and switches on", BOB.post(f"/api/alerts/{b['id']}/mute").json().get("is_muted") == 1
      and BOB.post(f"/api/alerts/{b['id']}/toggle").json().get("is_enabled") == 1)
check("an admin sees it in the list, may manage it", any(x["id"] == b["id"] and x.get("can_manage") for x in ADMIN.get("/api/alerts").json()))
r = ADMIN.put(f"/api/alerts/{b['id']}", json={"user": "admin", **PRIVATE})
check("an admin edits it, the owner stays bob", r.status_code == 200 and stored(b["id"])["user_id"] == "bob", r.text)
r = run(ADMIN, b["id"])
check("run by an admin it still has bob's rights", r.json().get("state") == "ERROR" and "SECRET" not in r.text, r.text)
check("another user still gets 404", ALICE.get(f"/api/alerts/{b['id']}").status_code == 404)
check("an admin deletes it", ADMIN.delete(f"/api/alerts/{b['id']}").status_code == 200 and stored(b["id"]) is None)

print("an alert on a saved query")
hidden = save_query(ALICE, "SELECT 'ALICE-SQL' AS v")
on_query = lambda q, **kw: {"query_id": q, "target_column": "v", "operator": "is_not_null", **kw}
r = make(BOB, on_query(hidden))
check("a saved query the caller cannot see is refused like an unknown one", r.status_code == 400 and r.text == make(BOB, on_query("sq_nope")).text, (r.status_code, r.text))
mine = make(BOB, {"custom_query": "SELECT 1 AS v", "target_column": "v", "operator": ">"}).json()["id"]
check("also when editing", BOB.put(f"/api/alerts/{mine}", json=on_query(hidden)).status_code == 400 and not stored(mine)["query_id"], stored(mine))

q = save_query(ADMIN, "SELECT 1 AS v")
groups.grant("saved_query", q, "user:alice", "EDIT", "admin")
a = make(ADMIN, on_query(q)).json()
check("the stored fingerprint of the query is not sent out", "saved_query_sha" not in a, a)
check("control: the check runs the saved query", run(ADMIN, a["id"]).json().get("observed_value") == "1")
check("control: alice may edit the saved query", ALICE.put(f"/api/queries/{q}", json={"query_text": PRIVATE["custom_query"]}).status_code == 200)
for label, res in (("manual", run(ADMIN, a["id"]).json()), ("scheduled", alerts.execute_alert_check(a["id"]))):
    check(f"a {label} check does not run text someone changed since: ERROR", res.get("state") == "ERROR" and "changed" in str(res.get("error"))
          and "SECRET" not in str(res), res)
ADMIN.post(f"/api/alerts/{a['id']}/mute")
check("muting does not accept the new text", run(ADMIN, a["id"]).json().get("state") == "ERROR")
ADMIN.put(f"/api/alerts/{a['id']}", json={"name": "renamed"})
check("nor does a change that does not name the query", run(ADMIN, a["id"]).json().get("state") == "ERROR")
ADMIN.put(f"/api/alerts/{a['id']}", json=on_query(q))
check("saving the alert with the query accepts it", run(ADMIN, a["id"]).json().get("observed_value") == "SECRET-CATALOG")

shared = save_query(ALICE, "SELECT 5 AS v")
groups.grant("saved_query", shared, "user:bob", "VIEW", "alice")
a = make(BOB, on_query(shared)).json()
check("a shared saved query can be used", run(BOB, a["id"]).json().get("observed_value") == "5")
groups.revoke("saved_query", shared, "user:bob", "alice")
check("until its sharing ends", run(BOB, a["id"]).json().get("state") == "ERROR")
gone = save_query(BOB, "SELECT 5 AS v")
a = make(BOB, on_query(gone)).json(); run(BOB, a["id"])
BOB.delete(f"/api/queries/{gone}")
res = run(BOB, a["id"])
check("a deleted saved query ends in ERROR, not the old status", res.status_code == 200 and stored(a["id"])["state"] == "ERROR", res.text)

print("the owner needs an active studio account")
a = make(client("carol"), {"custom_query": "SELECT max(n) AS n FROM warehouse.dbo.people", "target_column": "n", "operator": ">"}).json()["id"]
check("control: it works while the account is active", alerts.execute_alert_check(a)["observed_value"] == "7")
def owner_row(sql, args=()):
    with auth.get_db_connection() as c: c.execute(sql, args)
for label, sql in (("deactivated", "UPDATE users SET is_active = 0 WHERE username = 'carol'"),
                   ("deleted", "UPDATE users SET is_active = 1, deleted_at = '2026-01-01' WHERE username = 'carol'"),
                   ("a supplier account", "UPDATE users SET deleted_at = NULL, role = 'external' WHERE username = 'carol'"),
                   ("a release approver", "UPDATE users SET role = 'release_approver' WHERE username = 'carol'")):
    owner_row(sql)
    res = alerts.execute_alert_check(a)
    check(f"{label}: ERROR, nothing read", res["state"] == "ERROR" and res["observed_value"] is None, res)
for name in ("system", "nobody", ""):
    with alerts_db() as c: c.execute("UPDATE sql_alerts SET user_id = ? WHERE id = ?", (name, a))
    res = alerts.execute_alert_check(a)
    check(f"owner {name!r} has no account: ERROR, nothing read", res["state"] == "ERROR" and res["observed_value"] is None, res)

print("upgrade of an older database")
with alerts_db() as c:
    cols = [r[1] for r in c.execute("PRAGMA table_info(sql_alerts)")]
    if "saved_query_sha" in cols: c.execute("ALTER TABLE sql_alerts DROP COLUMN saved_query_sha")
alerts.init_alerts_db(); alerts.init_alerts_db()
with alerts_db() as c: cols = [r[1] for r in c.execute("PRAGMA table_info(sql_alerts)")]
check("the column is added once, the alerts are kept", cols.count("saved_query_sha") == 1 and stored(s) is not None, cols)
old = make(ADMIN, on_query(save_query(ADMIN, "SELECT 9 AS v"))).json()["id"]
if "saved_query_sha" in cols:
    with alerts_db() as c: c.execute("UPDATE sql_alerts SET saved_query_sha = NULL WHERE id = ?", (old,))
res = alerts.execute_alert_check(old)
check("an older alert on a saved query must be saved again first", res["state"] == "ERROR" and res["observed_value"] is None, res)

print("single-user mode (GOVERNANCE_REQUIRE_AUTH=false)")
os.environ["GOVERNANCE_REQUIRE_AUTH"] = "false"
local = TestClient(app_module.app, client=("203.0.113.7", 50000))
r = make(local, {"custom_query": "SELECT 3 AS v", "target_column": "v", "operator": ">"})
check("the local admin's alerts work", r.status_code == 200 and run(local, r.json()["id"]).json().get("observed_value") == "3", r.text)

print("a check has the threads and memory of the alert's warehouse")
from web import warehouses
LIMITS = {"custom_query": "SELECT current_setting('threads') || ' ' || current_setting('max_memory') AS v", "target_column": "v", "operator": "is_not_null"}
small = ADMIN.post("/api/sql-warehouses", json={"name": "small", "cluster_size": "Small", "threads": 1, "max_memory": "1GB"}).json()
big = ADMIN.post("/api/sql-warehouses", json={"name": "big", "cluster_size": "Small", "threads": 3, "max_memory": "2GB"}).json()
state = lambda i: {k: v for k, v in next(w for w in warehouses.load_sql_warehouses() if w["id"] == i).items() if k in ("state", "last_active_at")}
for w, want in ((small, ("1 ", "953")), (big, ("3 ", "1.8"))):
    with mock.patch.object(warehouses, "start_sql_warehouse") as started:
        warehouses.update_sql_warehouse(w["id"], {"state": "STOPPED"})
        before = state(w["id"])
        got = str(alerts.execute_alert_check(make(ADMIN, LIMITS, warehouse_id=w["id"]).json()["id"]).get("observed_value"))
        check(f"{w['name']}: {want}", got.startswith(want[0]) and want[1] in got, got)
        check(f"{w['name']}: a check neither starts it nor counts as use", not started.called and state(w["id"]) == before, (before, state(w["id"])))
got = alerts.execute_alert_check(make(ADMIN, LIMITS, warehouse_id="wh_gone").json()["id"])
check("a deleted warehouse: the check still runs, with the default one's", got.get("observed_value") and got["new_state" if "new_state" in got else "state"] != "ERROR", got)

print(f"\n{len(FAIL)} FAILED: {FAIL}" if FAIL else "\nAll checks passed.")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
