#!/usr/bin/env python3
"""The seeded sample dashboard and sample alerts bring their own made-up DEMO data, so they run on any warehouse (they used
to query demo tables only a development warehouse had: every widget and alert was an error elsewhere).
    ci/run_test.sh demo_samples
Checks, on an EMPTY throwaway warehouse: every widget of the sample dashboard answers rows for an admin and a plain user;
its filters are declared parameters that change the numbers; it is named DEMO; an untouched copy seeded by an older version
is replaced at load, a copy someone changed is kept. Every sample alert ends OK or TRIGGERED (never ERROR), is named DEMO,
and the same replace-only-if-untouched rule applies to the alerts of an older version."""
import json
import os
import sqlite3
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="demosamples_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"):
    os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9",
                  WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:400]}" if detail != "" and not cond else ""))
    if not cond:
        FAIL.append(name)


from fastapi.testclient import TestClient  # noqa: E402
from web import alerts, auth, dashboards  # noqa: E402
import web.app as app_module  # noqa: E402

auth.create_user("alice", "userpass1234", "Alice", role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")


def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl


ADMIN, ALICE = client("admin"), client("alice")
DID = "dash_executive_lakehouse"
OLD_FINGERPRINT = "2d8fa5c3db43f414f873978935198d29460c0bd4f4c0f263b5475436548e68f7"

print("the sample dashboard on an empty warehouse")
check("the warehouse has no tables", not any(os.path.isdir(os.path.join(WH, "dbo", t)) for t in os.listdir(os.path.join(WH, "dbo"))))
for who, cl in (("admin", ADMIN), ("a plain user", ALICE)):
    r = cl.get(f"/api/dashboards/{DID}")
    check(f"{who}: the dashboard opens", r.status_code == 200, (r.status_code, r.text[:200]))
    d = r.json() if r.status_code == 200 else {}
    data_widgets = [w for w in d.get("widgets", []) if w.get("type") != "text"]
    bad = [(w["title"], (w.get("result") or {}).get("error")) for w in data_widgets
           if not (w.get("result") or {}).get("success") or not (w.get("result") or {}).get("rows")]
    check(f"{who}: every widget answers rows ({len(data_widgets)} widgets)", len(data_widgets) >= 15 and not bad, bad)
d = ADMIN.get(f"/api/dashboards/{DID}").json()
check("it is named DEMO", d["name"].startswith("DEMO: "), d["name"])
check("its filters are declared parameters", {"department", "sector", "category"} <= {p["id"] for p in d.get("parameters", [])}, d.get("parameters"))
check("no old-style filters that look up demo tables", not d.get("filters"), d.get("filters"))


def kpi(resp, title):
    w = next(w for w in resp["widgets"] if w["title"] == title)
    return w["result"]["rows"][0][w["result"]["columns"][0]["name"]]


all_ = kpi(ADMIN.post(f"/api/dashboards/{DID}/query", json={"parameters": {}}).json(), "Total Workforce")
one = kpi(ADMIN.post(f"/api/dashboards/{DID}/query", json={"parameters": {"department": "Sales"}}).json(), "Total Workforce")
check("a department filter changes the numbers", 0 < one < all_, (one, all_))
r = ADMIN.post(f"/api/dashboards/{DID}/query", json={"parameters": {"department": "x' OR 1=1 --"}}).json()
check("a value outside the choices is refused, not run", all(not (w.get("result") or {}).get("success") for w in r["widgets"] if w["type"] != "text"))
for w in dashboards.DEFAULT_DASHBOARDS[0]["widgets"]:
    q = (w.get("query") or "").lower()
    if any(t in q for t in ("silver_employees", "dim_products", "dim_customers", "nyse_tickers")):
        check(f"widget '{w['title']}' names no demo table", False, q[:120])

print("an older seeded copy")
import hashlib  # noqa: E402


def fingerprint(widgets):
    return hashlib.sha256(json.dumps([[w["id"], w["query"]] for w in widgets]).encode()).hexdigest()


def old_copy():
    """The dashboard as older versions seeded it: the same ids and queries (only those count for the fingerprint)."""
    return json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "old_executive_dashboard.json")))


old = old_copy()
check("the fixture is the old seeded dashboard", fingerprint(old["widgets"]) == OLD_FINGERPRINT)
other = {"id": "dash_mine", "name": "Mine", "widgets": []}
json.dump({"dashboards": [old, other]}, open(dashboards.DASHBOARDS_FILE, "w"))
loaded = dashboards.load_dashboards_store()
new = next(x for x in loaded if x["id"] == DID)
check("an untouched old copy is replaced by the DEMO one", new["name"].startswith("DEMO: ") and new.get("parameters"), new["name"])
check("...and saved, so it is replaced once", json.load(open(dashboards.DASHBOARDS_FILE))["dashboards"][0]["name"].startswith("DEMO: "))
check("...other dashboards are kept", any(x["id"] == "dash_mine" for x in loaded))
changed = old_copy()
changed["widgets"][0]["query"] = "SELECT 42 AS value"
json.dump({"dashboards": [changed]}, open(dashboards.DASHBOARDS_FILE, "w"))
loaded = dashboards.load_dashboards_store()
check("a copy someone changed is kept as it is", loaded[0]["name"] == "Executive Lakehouse Overview"
      and loaded[0]["widgets"][0]["query"] == "SELECT 42 AS value", loaded[0]["name"])
os.remove(dashboards.DASHBOARDS_FILE)

print("the sample alerts")
with alerts.get_db_connection() as c:
    rows = [dict(r) for r in c.execute("SELECT * FROM sql_alerts WHERE id IN (%s)" % ",".join("?" * len(alerts.SAMPLE_ALERT_IDS)),
                                       tuple(alerts.SAMPLE_ALERT_IDS))]
check("three sample alerts are seeded", len(rows) == 3, len(rows))
for row in rows:
    check(f"'{row['name']}' is named DEMO", row["name"].startswith("DEMO: "))
    res = alerts.execute_alert_check(row["id"], triggered_by="test")
    st = alerts.get_alert(row["id"])
    check(f"'{row['name']}' runs on an empty warehouse ({st['state']}, value {st['last_value']})",
          st["state"] in ("OK", "TRIGGERED") and not st.get("last_error"), (st["state"], st.get("last_error")))
states = {alerts.get_alert(i)["state"] for i in alerts.SAMPLE_ALERT_IDS}
check("the samples show both an OK and a TRIGGERED state", states == {"OK", "TRIGGERED"}, states)

print("alerts seeded by an older version")
OLD_ALERTS = {
    "alt_low_stock_watch": ("Critical Product Low Stock Alert", "SELECT COUNT(*) AS low_stock_items FROM dim_products WHERE stock_qty < 25;"),
    "alt_payroll_cap_monitor": ("Executive Payroll Outlier Breach", "SELECT MAX(salary) AS max_salary FROM silver_employees;"),
    "alt_sensor_temp_critical": ("Lakehouse Sensor Temp Critical Spikes", "SELECT MAX(temp_c) AS max_temp FROM silver_telemetry;"),
}
with alerts.get_db_connection() as c:
    for aid, (name, q) in OLD_ALERTS.items():
        c.execute("UPDATE sql_alerts SET name = ?, custom_query = ?, state = 'ERROR', last_error = 'Table ... does not exist' WHERE id = ?",
                  (name, q, aid))
    c.execute("UPDATE sql_alerts SET custom_query = 'SELECT 1 AS max_salary' WHERE id = 'alt_payroll_cap_monitor'")   # changed by someone
alerts.init_alerts_db()
a = alerts.get_alert("alt_low_stock_watch")
check("an untouched old sample alert is replaced", a["name"].startswith("DEMO: ") and "dim_products" not in a["custom_query"]
      and a["state"] == "UNKNOWN" and not a.get("last_error"), a)
check("...the other untouched one too", alerts.get_alert("alt_sensor_temp_critical")["name"].startswith("DEMO: "))
b = alerts.get_alert("alt_payroll_cap_monitor")
check("a changed one is kept", b["custom_query"] == "SELECT 1 AS max_salary" and b["name"] == "Executive Payroll Outlier Breach", b)
with alerts.get_db_connection() as c:
    c.execute("DELETE FROM sql_alerts WHERE id = 'alt_sensor_temp_critical'")
alerts.init_alerts_db()
check("a deleted sample alert stays deleted", alerts.get_alert("alt_sensor_temp_critical") is None)

print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
