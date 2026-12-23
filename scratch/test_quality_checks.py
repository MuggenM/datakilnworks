#!/usr/bin/env python3
"""Scheduled data quality checks (web/quality.py): every rule kind passing and failing on a real Delta table, ERROR (never PASS) for a
rule that cannot run, validation of what a rule may contain, the run's state and history; later sections cover the routes, who sees
measured values, the schedule, the messages and the job step.
    ci/run_test.sh quality_checks
Throwaway warehouse: warehouse.dbo.orders (5 rows with one empty customer_id, one duplicated order_id, one amount out of range and one
unknown status), catalog hr (hr.dbo.salaries) that only admin reads."""
import datetime, json, os, sqlite3, sys, tempfile

TMP = tempfile.mkdtemp(prefix="qc_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{WH}/catalogs/hr/dbo", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


def raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc:
        return True
    except Exception as other:
        print(f"      (raised {type(other).__name__}: {other})")
        return False
    return False


import pyarrow as pa  # noqa: E402
from deltalake import write_deltalake  # noqa: E402
NOW = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
ORDERS = pa.table({"order_id": [1, 2, 3, 3, 5], "customer_id": [10, None, 11, 12, 13],
                   "amount": [5.0, 7.5, 250000.0, 1.0, 2.0], "status": ["open", "paid", "shipped", "lost", "open"],
                   "created_at": [NOW - datetime.timedelta(hours=h) for h in (30, 20, 10, 5, 2)]})
write_deltalake(f"{WH}/dbo/orders", ORDERS)
write_deltalake(f"{WH}/dbo/odd", pa.table({'Odd "Name"': [1, None]}))
write_deltalake(f"{WH}/dbo/empty", pa.table({"x": pa.array([], pa.int64()), "ts": pa.array([], pa.timestamp("us"))}))
write_deltalake(f"{WH}/catalogs/hr/dbo/salaries", pa.table({"employee": ["x"], "salary": [1000]}))

from web import auth, warehouses  # noqa: E402
import web.app as app_module  # noqa: E402,F401  (startup modules, catalogs)
from web import quality  # noqa: E402
from web.quality import QualityError  # noqa: E402

with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
warehouses.create_catalog("Hr", "hr", "", None, False, "admin")
ADMIN = auth.get_user_by_username("admin")
BOB = auth.create_user("bob", "bobpassword123", "Bob", "user")
quality.init_quality_db()
REF = "warehouse.dbo.orders"


def run_rule(rule, ref=REF, account=None):
    """Only this rule on the table, one run; (status, value) of its result."""
    for r in quality.list_rules(ref):
        quality.delete_rule(r["id"], ADMIN)
    quality.add_rule(ref, rule, ADMIN)
    out = quality.run_table(ref, account or ADMIN, "test")
    res = out["results"][0]
    return res["status"], res["value"]


print("1. every rule kind on a real table")
check("parse_ref lower-cases a three-part name", quality.parse_ref("Warehouse.DBO.Orders") == ("warehouse", "dbo", "orders"))
check("parse_ref refuses a two-part name", raises(QualityError, quality.parse_ref, "dbo.orders"))
check("row_count min 1 passes, value 5", run_rule({"kind": "row_count", "params": {"min": 1}}) == ("PASS", 5))
check("row_count min 10 fails", run_rule({"kind": "row_count", "params": {"min": 10}})[0] == "FAIL")
check("row_count max 3 fails", run_rule({"kind": "row_count", "params": {"min": 0, "max": 3}})[0] == "FAIL")
r = run_rule({"kind": "not_null", "column": "customer_id"})
check("not_null measures the % empty", r == ("FAIL", 20.0), r)
check("...and passes under its limit", run_rule({"kind": "not_null", "column": "customer_id", "params": {"max_pct": 25}})[0] == "PASS")
r = run_rule({"kind": "unique", "column": "order_id"})
check("unique counts duplicates", r == ("FAIL", 1), r)
check("unique passes on a unique column", run_rule({"kind": "unique", "column": "customer_id"}) == ("PASS", 0))
r = run_rule({"kind": "range", "column": "amount", "params": {"min": 0, "max": 100000}})
check("range counts rows outside", r == ("FAIL", 1), r)
check("range with only a min", run_rule({"kind": "range", "column": "amount", "params": {"min": 0}}) == ("PASS", 0))
r = run_rule({"kind": "accepted_values", "column": "status", "params": {"values": ["open", "paid", "shipped"]}})
check("accepted_values counts others", r == ("FAIL", 1), r)
check("custom counts rows not true", run_rule({"kind": "custom", "params": {"condition": "amount >= 0"}}) == ("PASS", 0))
check("custom fails", run_rule({"kind": "custom", "params": {"condition": "amount < 1000"}}) == ("FAIL", 1))
r = run_rule({"kind": "freshness", "params": {"max_hours": 24}})
check("freshness by commit time: PASS, below an hour", r[0] == "PASS" and r[1] is not None and r[1] < 1, r)
r = run_rule({"kind": "freshness", "column": "created_at", "params": {"max_hours": 3}})
check("freshness by column: newest row 2 h old passes 3 h", r[0] == "PASS" and 1.5 < r[1] < 2.5, r)
check("...and fails 1 h", run_rule({"kind": "freshness", "column": "created_at", "params": {"max_hours": 1}})[0] == "FAIL")
check("describe_rule says it in words", quality.describe_rule({"kind": "not_null", "column": "customer_id", "params": {"max_pct": 0}})
      == "customer_id is never empty", quality.describe_rule({"kind": "not_null", "column": "customer_id", "params": {"max_pct": 0}}))

print("2. errors, validation, state and history")
COLS = {"order_id": "BIGINT", "customer_id": "BIGINT", "amount": "DOUBLE", "status": "VARCHAR", "created_at": "TIMESTAMP"}
for bad in ("1=1) OR (SELECT 1", "amount > 0; DROP TABLE x", "(SELECT max(amount) FROM t) > 0", "read_csv('x') IS NULL",
            "nope > 1"):
    check(f"custom condition refused: {bad}", raises(QualityError, quality.clean_rule, {"kind": "custom", "params": {"condition": bad}}, COLS))
check("an unknown column is refused at save", raises(QualityError, quality.clean_rule, {"kind": "not_null", "column": "nope"}, COLS))
check("an unknown kind is refused", raises(QualityError, quality.clean_rule, {"kind": "magic"}, COLS))
check("a limit that is no number is refused", raises(QualityError, quality.clean_rule, {"kind": "row_count", "params": {"min": "x"}}, COLS))
check("accepted_values needs values", raises(QualityError, quality.clean_rule, {"kind": "accepted_values", "column": "status", "params": {"values": []}}, COLS))
check("range needs min or max", raises(QualityError, quality.clean_rule, {"kind": "range", "column": "amount", "params": {}}, COLS))
check("a rule on a missing table is refused", raises(QualityError, quality.add_rule, "warehouse.dbo.nope", {"kind": "row_count", "params": {"min": 1}}, ADMIN))
r = run_rule({"kind": "not_null", "column": 'Odd "Name"'}, ref="warehouse.dbo.odd")
check("a column named with a quote and capitals works", r == ("FAIL", 50.0), r)
check("not_null on an empty table is PASS 0", run_rule({"kind": "not_null", "column": "x"}, ref="warehouse.dbo.empty") == ("PASS", 0))
r = run_rule({"kind": "freshness", "column": "ts", "params": {"max_hours": 1}}, ref="warehouse.dbo.empty")
check("freshness by column on an empty table is ERROR", r[0] == "ERROR" and r[1] is None, r)

# a column dropped after saving: rewrite the table without it
write_deltalake(f"{WH}/dbo/shrinks", pa.table({"a": [1], "b": [2]}))
run_rule({"kind": "not_null", "column": "b"}, ref="warehouse.dbo.shrinks")
write_deltalake(f"{WH}/dbo/shrinks", pa.table({"a": [1]}), mode="overwrite", schema_mode="overwrite")
out = quality.run_table("warehouse.dbo.shrinks", ADMIN, "test")
res = out["results"][0]
check("a column dropped after saving is ERROR naming it", res["status"] == "ERROR" and "b" in (res["message"] or ""), res)
check("...and the table's state is ERROR", out["state"] == "ERROR", out["state"])

write_deltalake(f"{WH}/catalogs/hr/dbo/salaries", pa.table({"employee": ["y"], "salary": [2]}), mode="append")
for r_ in quality.list_rules("hr.dbo.salaries"):
    quality.delete_rule(r_["id"], ADMIN)
quality.add_rule("hr.dbo.salaries", {"kind": "row_count", "params": {"min": 1}}, ADMIN)
out = quality.run_table("hr.dbo.salaries", BOB, "test")
check("a table the owner cannot read is ERROR, no value", out["state"] == "ERROR" and out["results"][0]["value"] is None, out)
out = quality.run_table("hr.dbo.salaries", ADMIN, "test")
check("...and passes for an owner who can", out["state"] == "OK", out)

with auth.get_db_connection() as c:
    c.execute("UPDATE users SET is_active = 0 WHERE username = 'bob'")
out = quality.run_table(REF, {**BOB, "is_active": 0}, "test")
check("an inactive owner is ERROR", out["state"] == "ERROR", out)
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET is_active = 1 WHERE username = 'bob'")

for r_ in quality.list_rules(REF):
    quality.delete_rule(r_["id"], ADMIN)
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1}}, ADMIN)
check("state OK when every rule passes", quality.run_table(REF, ADMIN, "test")["state"] == "OK")
quality.add_rule(REF, {"kind": "not_null", "column": "status"}, ADMIN)
write_deltalake(f"{WH}/dbo/orders", ORDERS.drop_columns(["status"]), mode="overwrite", schema_mode="overwrite")
check("ERROR when a rule errors and none fails", quality.run_table(REF, ADMIN, "test")["state"] == "ERROR")
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 100}}, ADMIN)
check("FAILING wins over ERROR", quality.run_table(REF, ADMIN, "test")["state"] == "FAILING")
write_deltalake(f"{WH}/dbo/orders", ORDERS, mode="overwrite", schema_mode="overwrite")

with quality._conn() as c:
    c.execute("UPDATE quality_tables SET running = 1 WHERE ref = ?", (REF,))
check("a run while one runs is refused", raises(QualityError, quality.run_table, REF, ADMIN, "test"))
with quality._conn() as c:
    c.execute("UPDATE quality_tables SET running = 0 WHERE ref = ?", (REF,))

with quality._conn() as c:
    for i in range(505):
        c.execute("INSERT INTO quality_runs (id, ref, started_at, finished_at, triggered_by, state) VALUES (?, ?, ?, ?, 'test', 'OK')",
                  (f"old{i}", REF, f"2026-01-01 00:{i // 60:02d}:{i % 60:02d}", "2026-01-01"))
quality.run_table(REF, ADMIN, "test")
with quality._conn() as c:
    n = c.execute("SELECT count(*) FROM quality_runs WHERE ref = ?", (REF,)).fetchone()[0]
check("history keeps 500 runs", n == 500, n)

print("3. routes, who sees measured values, purge")
from fastapi.testclient import TestClient  # noqa: E402
from web.governance import policies, row_filters, tags  # noqa: E402
CAROL = auth.create_user("carol", "carolpassword123", "Carol", "user")
PAT = auth.create_user("pat", "patpassword1234", "Pat", "power_user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
os.makedirs(f"{WH}/catalogs/patcat/dbo", exist_ok=True)
write_deltalake(f"{WH}/catalogs/patcat/dbo/items", pa.table({"id": [1, 2]}))
warehouses.create_catalog("Patcat", "patcat", "", None, False, "pat")
tok = {u: auth.create_access_token(auth.get_user_by_username(u)) for u in ("admin", "bob", "carol", "pat")}
client = TestClient(app_module.app)
def call(method, user, path, **kw):
    return client.request(method, path, headers={"Authorization": "Bearer " + tok[user]}, **kw)
T = "/api/quality/tables/warehouse/dbo/orders"
for r_ in quality.list_rules(REF):
    quality.delete_rule(r_["id"], ADMIN)
r = call("POST", "admin", T + "/rules", json={"kind": "not_null", "column": "customer_id"})
check("admin adds a rule", r.status_code == 200 and r.json().get("kind") == "not_null", (r.status_code, r.text[:300]))
r = call("POST", "admin", T + "/rules", json={"kind": "not_null", "column": "nope"})
check("a bad rule is 400 with the reason", r.status_code == 400 and "nope" in r.text, (r.status_code, r.text[:300]))
r = call("POST", "admin", T + "/run")
check("admin runs it now", r.status_code == 200 and r.json().get("state") == "FAILING", (r.status_code, r.text[:300]))
v = call("GET", "admin", T).json()
check("the view lists the rule with its text and last result", v["rules"][0]["text"] == "customer_id is never empty"
      and v["rules"][0]["last"]["status"] == "FAIL" and v["rules"][0]["last"]["value"] == 20.0, v)
check("...its history", len(v["rules"][0]["history"]) >= 1 and v["can_manage"] is True, v)
v = call("GET", "bob", T).json()
check("bob (no mask, no filter) sees the value", v["rules"][0]["last"].get("value") == 20.0 and v["can_manage"] is False, v)
check("...but not the messages' targets", "notifications" not in v, v)
try:
    tags.create_definition("pii", "personal")
except Exception:
    pass
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="customer_id", tag_key="pii", tag_value="name")
pol = policies.create_policy({"name": "Mask ids", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
v = call("GET", "bob", T).json()
check("a masked viewer sees no value", "value" not in v["rules"][0]["last"] and all("value" not in h for h in v["rules"][0]["history"])
      and v["rules"][0]["last"]["status"] == "FAIL", v)
check("...the admin still does", call("GET", "admin", T).json()["rules"][0]["last"].get("value") == 20.0)
policies.delete_policy(pol["id"], "admin")
try:
    tags.create_definition("scoped", "row scoped")
except Exception:
    pass
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", tag_key="scoped", tag_value="")
rp = row_filters.create_row_policy({"name": "Own rows", "tag_key": "scoped", "filter_column": "status", "filter_mode": "owner",
                                    "except_roles": ["admin"]}, "admin")
v = call("GET", "bob", T).json()
check("a row-filtered viewer sees no value", "value" not in v["rules"][0]["last"], v)
row_filters.delete_row_policy(rp["id"], "admin")
check("...and sees it again without the filter", call("GET", "bob", T).json()["rules"][0]["last"].get("value") == 20.0)
r = call("POST", "bob", T + "/rules", json={"kind": "unique", "column": "order_id"})
check("bob may not add a rule (403)", r.status_code == 403, (r.status_code, r.text[:200]))
check("...nor run (403)", call("POST", "bob", T + "/run").status_code == 403)
check("...nor change the schedule (403)", call("PUT", "bob", T + "/schedule", json={"schedule": "hourly"}).status_code == 403)
rid = v["rules"][0]["id"]
check("...nor delete a rule (403)", call("DELETE", "bob", f"{T}/rules/{rid}").status_code == 403)
check("pat (power user) may not manage the warehouse catalog", call("POST", "pat", T + "/rules", json={"kind": "unique", "column": "order_id"}).status_code == 403)
r = call("POST", "pat", "/api/quality/tables/patcat/dbo/items/rules", json={"kind": "unique", "column": "id"})
check("...but manages his own catalog's table", r.status_code == 200, (r.status_code, r.text[:300]))
r = call("PUT", "pat", "/api/quality/tables/patcat/dbo/items/schedule",
         json={"schedule": "daily@06:00", "enabled": True, "notifications": [{"channel": "email", "target": "ops@example.com"}]})
check("pat saves a schedule with messages", r.status_code == 200 and r.json().get("schedule") == "daily@06:00", (r.status_code, r.text[:300]))
check("...and is the owner now", call("GET", "pat", "/api/quality/tables/patcat/dbo/items").json().get("owner") == "pat")
for bad in ("sometimes", "daily@25:00", "cron:* *", "cron:61 * * * *"):
    r = call("PUT", "admin", T + "/schedule", json={"schedule": bad})
    check(f"a bad schedule is 400: {bad}", r.status_code == 400, (r.status_code, r.text[:200]))
check("carol sees the warehouse table's checks", call("GET", "carol", T).status_code == 200)
quality.add_rule("hr.dbo.salaries", {"kind": "row_count", "params": {"min": 1}}, ADMIN) if not quality.list_rules("hr.dbo.salaries") else None
quality.run_table("hr.dbo.salaries", ADMIN, "test")
check("carol gets 404 on a table she cannot read", call("GET", "carol", "/api/quality/tables/hr/dbo/salaries").status_code == 404)
check("...and on running it", call("POST", "carol", "/api/quality/tables/hr/dbo/salaries/run").status_code == 404)
st = call("GET", "carol", "/api/quality/states").json()
check("carol's states list the warehouse table, not hr's", st.get(REF) == "FAILING" and "hr.dbo.salaries" not in st, st)
check("the admin's states list hr's", call("GET", "admin", "/api/quality/states").json().get("hr.dbo.salaries") == "OK")
check("an unknown table is 404", call("GET", "admin", "/api/quality/tables/warehouse/dbo/nope").status_code == 404)
check("without a session: 401", client.get(T).status_code == 401)
write_deltalake(f"{WH}/dbo/dropme", pa.table({"a": [1]}))
quality.add_rule("warehouse.dbo.dropme", {"kind": "row_count", "params": {"min": 1}}, ADMIN)
quality.run_table("warehouse.dbo.dropme", ADMIN, "test")
r = call("POST", "admin", "/api/sql/execute", json={"query": "DROP TABLE warehouse.dbo.dropme"})
with quality._conn() as c:
    left = [c.execute(f"SELECT count(*) FROM {t} WHERE ref = 'warehouse.dbo.dropme'").fetchone()[0]
            for t in ("quality_rules", "quality_runs", "quality_tables")]
check("DROP TABLE removes its rules, runs and settings", r.status_code == 200 and left == [0, 0, 0], (r.status_code, r.text[:200], left))
r = call("DELETE", "admin", "/api/catalogs/patcat")
with quality._conn() as c:
    left = c.execute("SELECT count(*) FROM quality_rules WHERE ref LIKE 'patcat.%'").fetchone()[0]
check("deleting a catalog removes its tables' checks", r.status_code == 200 and left == 0, (r.status_code, r.text[:200], left))

print("4. schedule and messages")
D = datetime.datetime
def due(schedule, last, now, enabled=1, running=0, created="2026-01-01 00:00:00"):
    return quality.is_due({"schedule": schedule, "enabled": enabled, "running": running, "last_run_at": last, "created_at": created},
                          D.strptime(now, "%Y-%m-%d %H:%M"))
check("hourly: 61 min after the last run is due", due("hourly", "2026-12-23 09:00:00", "2026-12-23 10:01"))
check("hourly: 59 min is not", not due("hourly", "2026-12-23 09:00:00", "2026-12-23 09:59"))
check("every_6h: 6 h is due, 5 h not", due("every_6h", "2026-12-23 03:00:00", "2026-12-23 09:00")
      and not due("every_6h", "2026-12-23 04:00:00", "2026-12-23 09:00"))
check("daily@06:00: due after 06:00 when the last run was yesterday", due("daily@06:00", "2026-12-22 07:00:00", "2026-12-23 06:30"))
check("daily@06:00: not again the same morning", not due("daily@06:00", "2026-12-23 06:10:00", "2026-12-23 06:30"))
check("daily@06:00: not before 06:00", not due("daily@06:00", "2026-12-22 06:01:00", "2026-12-23 05:59"))
check("daily: a new check set waits for the first 06:00", not due("daily@06:00", None, "2026-12-23 05:00", created="2026-12-23 04:00:00")
      and due("daily@06:00", None, "2026-12-23 06:01", created="2026-12-23 04:00:00"))
check("cron */15: due after the next quarter", due("cron:*/15 * * * *", "2026-12-23 10:00:00", "2026-12-23 10:16"))
check("cron */15: not before it", not due("cron:*/15 * * * *", "2026-12-23 10:00:00", "2026-12-23 10:14"))
check("off is never due", not due("off", None, "2026-12-23 10:00"))
check("a disabled schedule is never due", not due("hourly", "2026-12-20 09:00:00", "2026-12-23 10:00", enabled=0))
check("a running table is never due", not due("hourly", "2026-12-20 09:00:00", "2026-12-23 10:00", running=1))

from web import email_reports, slack_integration, webhook_alerts  # noqa: E402
SENT = []
def rec(kind):
    def f(*a, **k):
        SENT.append((kind, a, k)); return {"success": True}
    return f
email_reports.send_email, slack_integration.send_notification, webhook_alerts.send_webhook = rec("email"), rec("slack"), rec("webhook")
ROW = {"ref": REF, "owner": "admin", "notifications": json.dumps([{"channel": "email", "target": "ops@example.com"},
                                                                  {"channel": "slack", "target": ""}])}
quality._notify(ROW, "OK", "FAILING", ["customer_id is never empty"])
text = " ".join(str(x) for s_ in SENT for x in list(s_[1]) + list(s_[2].values()))
check("OK -> FAILING sends one message per channel", [s_[0] for s_ in SENT] == ["email", "slack"], SENT)
check("...naming the table and the failing rule", REF in text and "customer_id is never empty" in text, text[:300])
check("...and no measured value", "20" not in text.replace("2026", ""), text[:300])
SENT.clear(); quality._notify(ROW, "FAILING", "OK", [])
check("FAILING -> OK sends", len(SENT) == 2, SENT)
SENT.clear(); quality._notify(ROW, "UNKNOWN", "OK", [])
check("a first OK sends nothing", SENT == [], SENT)
SENT.clear(); quality._notify(ROW, "FAILING", "FAILING", ["x"])
check("no change sends nothing", SENT == [], SENT)
SENT.clear(); quality._notify({**ROW, "owner": "bob"}, "OK", "FAILING", ["x"])
check("an owner who may not send messages (a plain user) sends nothing", SENT == [], SENT)
SENT.clear(); quality._notify({**ROW, "owner": "nobody"}, "OK", "FAILING", ["x"])
check("an owner without an account sends nothing", SENT == [], SENT)
# a run through the route sends on a state change
for r_ in quality.list_rules(REF):
    quality.delete_rule(r_["id"], ADMIN)
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1}}, ADMIN)
call("PUT", "admin", T + "/schedule", json={"schedule": "hourly", "notifications": [{"channel": "email", "target": "ops@example.com"}]})
call("POST", "admin", T + "/run")
SENT.clear()
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1000}}, ADMIN)
call("POST", "admin", T + "/run")
check("Run now that turns the table FAILING sends the message", [s_[0] for s_ in SENT] == ["email"], SENT)
with quality._conn() as c:
    c.execute("UPDATE quality_tables SET last_run_at = '2026-01-01 00:00:00' WHERE ref = ?", (REF,))
check("due_refs lists a table whose hour has passed", REF in quality.due_refs(datetime.datetime.now()))

print("5. the job step")
from web import workflow as wf  # noqa: E402
for r_ in quality.list_rules(REF):
    quality.delete_rule(r_["id"], ADMIN)
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1}}, ADMIN)
qtask = {"id": "q", "name": "q", "type": "quality", "parameters": {"table": REF}}
after = {"id": "after", "name": "after", "type": "sql", "depends_on": ["q"],
         "parameters": {"query": "create or replace table dbo.after_quality as select 1 as a"}}
wf.create_or_update_job({"id": "qjob", "name": "qjob", "enabled": True, "tasks": [qtask, after], "created_by": "admin"})
res = wf.run_pipeline("qjob")
tr = {t["task_id"]: t for t in res["task_runs"]}
check("a quality step on a passing table succeeds", res["status"] == "SUCCESS" and tr["q"]["status"] == "SUCCESS", res.get("status"))
with quality._conn() as c:
    trig = c.execute("SELECT triggered_by FROM quality_runs WHERE ref = ? ORDER BY started_at DESC, rowid DESC LIMIT 1", (REF,)).fetchone()[0]
check("...and records the run as the job's", trig == "job:qjob", trig)
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1000}}, ADMIN)
res = wf.run_pipeline("qjob")
tr = {t["task_id"]: t for t in res["task_runs"]}
check("on a failing table the step fails", res["status"] == "FAILED" and tr["q"]["status"] == "FAILED", (res.get("status"), tr["q"]["status"]))
check("...naming the failing rule in its log", "At least 1000 rows" in (tr["q"].get("output_log") or tr["q"].get("error") or ""), tr["q"])
check("...and the next step does not run", tr["after"]["status"] == "SKIPPED", tr["after"]["status"])
e = None
try:
    wf.validate_job({"name": "x", "tasks": [{"id": "q", "type": "quality", "parameters": {}}]})
except wf.JobValidationError as exc:
    e = str(exc)
check("a quality step without a table is refused", e is not None and "table" in e.lower(), e)
writer = {"id": "w", "name": "w", "type": "sql", "parameters": {"query": "create or replace table dbo.other as select 1 as a"}}
e = None
try:
    wf.validate_job({"name": "p", "parallel": True, "tasks": [qtask, writer]})
except wf.JobValidationError as exc:
    e = str(exc)
check("a parallel job with a quality step next to a writing task saves", e is None, e)
e = None
try:
    wf.validate_job({"name": "x", "tasks": [{"id": "q", "type": "quality", "parameters": {"table": "dbo.orders"}}]})
except wf.JobValidationError as exc:
    e = str(exc)
check("a quality step names catalog.schema.table", e is not None, e)

print("6. review findings")
# I1: a job owner who may not manage the catalog cannot run its checks (same text whether or not checks exist)
with quality._conn() as c:
    before = c.execute("SELECT (SELECT id FROM quality_runs WHERE ref = ? ORDER BY started_at DESC, rowid DESC LIMIT 1), state FROM quality_tables WHERE ref = ?", (REF, REF)).fetchone()
msgs = []
for jid, ref in (("bobjob", REF), ("bobjob2", "hr.dbo.salaries"), ("bobjob3", "warehouse.dbo.odd")):
    wf.create_or_update_job({"id": jid, "name": jid, "enabled": True, "created_by": "bob",
                             "tasks": [{"id": "q", "name": "q", "type": "quality", "parameters": {"table": ref}}]})
    res = wf.run_pipeline(jid)
    t = res["task_runs"][0]
    msgs.append((t["status"], (t.get("output_log") or t.get("error") or "").replace(ref, "<t>")))
with quality._conn() as c:
    after = c.execute("SELECT (SELECT id FROM quality_runs WHERE ref = ? ORDER BY started_at DESC, rowid DESC LIMIT 1), state FROM quality_tables WHERE ref = ?", (REF, REF)).fetchone()
check("a job of someone who may not manage the catalog cannot run its checks", all(m[0] == "FAILED" for m in msgs), msgs)
check("...records no run and leaves the state alone", tuple(before) == tuple(after), (tuple(before), tuple(after)))
check("...and says the same for a readable table, an unreadable one and one without checks", len({m[1] for m in msgs}) == 1, msgs)

# I2: whoever adds or edits a rule becomes the owner (a rule never runs with someone else's rights)
os.makedirs(f"{WH}/catalogs/patcat2/dbo", exist_ok=True)
write_deltalake(f"{WH}/catalogs/patcat2/dbo/t", pa.table({"id": [1, 2]}))
warehouses.create_catalog("Patcat2", "patcat2", "", None, False, "pat")
PATU = auth.get_user_by_username("pat")
quality.set_schedule("patcat2.dbo.t", {"schedule": "off"}, ADMIN)
quality.add_rule("patcat2.dbo.t", {"kind": "row_count", "params": {"min": 1}}, PATU)
check("adding a rule makes its author the owner", quality._table_row("patcat2.dbo.t")["owner"] == "pat", quality._table_row("patcat2.dbo.t")["owner"])
quality.set_schedule("patcat2.dbo.t", {"schedule": "off"}, ADMIN)
rid = quality.list_rules("patcat2.dbo.t")[0]["id"]
quality.update_rule(rid, {"kind": "row_count", "params": {"min": 2}}, PATU)
check("...and so does editing one", quality._table_row("patcat2.dbo.t")["owner"] == "pat")

# I3: a column masked for the owner is an ERROR, never a quiet pass
for r_ in quality.list_rules(REF):
    quality.delete_rule(r_["id"], ADMIN)
pol = policies.create_policy({"name": "Mask ids 2", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
quality.add_rule(REF, {"kind": "unique", "column": "customer_id"}, ADMIN)
quality.add_rule(REF, {"kind": "custom", "params": {"condition": "customer_id > 0"}}, ADMIN)
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1}}, ADMIN)
out = quality.run_table(REF, BOB, "test")
st = [(r["status"], r["message"]) for r in out["results"]]
check("unique on a column masked for the owner is ERROR", st[0][0] == "ERROR" and "masked" in (st[0][1] or ""), st)
check("...a custom condition naming it too", st[1][0] == "ERROR" and "masked" in (st[1][1] or ""), st)
check("...a rule on other columns still runs", st[2][0] == "PASS", st)
policies.delete_policy(pol["id"], "admin")

# I4: maintenance commits are no new data
hist = [{"latest": 2}, {"version": 0, "timestamp": 1000, "operation": "WRITE"}, {"version": 1, "timestamp": 5000, "operation": "OPTIMIZE"},
        {"version": 2, "timestamp": 9000, "operation": "VACUUM END"}]
check("freshness by commit time ignores OPTIMIZE / VACUUM", quality.newest_data_commit(hist) == 1000, quality.newest_data_commit(hist))

# I5: a failure while setting up is recorded as ERROR
orig = quality._open_connection
def boom():
    raise RuntimeError("attach failed")
quality._open_connection = boom
try:
    out = quality.run_table(REF, ADMIN, "test")
    ok = out["state"] == "ERROR" and all(r["status"] == "ERROR" for r in out["results"])
except Exception as exc:
    ok, out = False, repr(exc)
finally:
    quality._open_connection = orig
check("a failing connection records a run with ERROR", ok, out)
check("...and does not leave the table marked as running", not quality._table_row(REF)["running"])

print("7. follow-ups")
import time as _t
for r_ in quality.list_rules(REF):
    quality.delete_rule(r_["id"], ADMIN)
# a custom condition ending in a comment is stored as SQL the engine reads the same way
rc = quality.add_rule(REF, {"kind": "custom", "params": {"condition": "amount >= 0 --"}}, ADMIN)
stored = quality.list_rules(REF)[0]["params"]["condition"]
check("a trailing comment is not stored", "--" not in stored, stored)
out = quality.run_table(REF, ADMIN, "test")
check("...and the rule runs instead of failing every time", out["results"][0]["status"] == "PASS", out["results"])
quality.delete_rule(quality.list_rules(REF)[0]["id"], ADMIN)

# only a manager reads why a rule could not run (the text can name a policy or describe the owner's view)
quality.add_rule(REF, {"kind": "not_null", "column": "customer_id"}, ADMIN)
pol = policies.create_policy({"name": "Mask ids 3", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
quality.run_table(REF, BOB, "test")
mine = quality.view(REF, ADMIN)["rules"][0]["last"]
theirs = quality.view(REF, BOB)["rules"][0]["last"]
check("a manager sees why a rule could not run", mine["status"] == "ERROR" and "masked" in (mine["message"] or ""), mine)
check("...a reader only that it could not run", theirs["status"] == "ERROR" and "masked" not in (theirs.get("message") or "") and theirs.get("message"), theirs)
policies.delete_policy(pol["id"], "admin")
quality.delete_rule(quality.list_rules(REF)[0]["id"], ADMIN)

# accepted values on a number column compare as numbers
write_deltalake(f"{WH}/dbo/nums", pa.table({"x": [1.0, 2.0, None]}))
quality.add_rule("warehouse.dbo.nums", {"kind": "accepted_values", "column": "x", "params": {"values": ["1", "2"]}}, ADMIN)
out = quality.run_table("warehouse.dbo.nums", ADMIN, "test")
check("'1' and '2' accept the numbers 1.0 and 2.0", out["results"][0]["status"] == "PASS", out["results"])
quality.update_rule(quality.list_rules("warehouse.dbo.nums")[0]["id"], {"kind": "accepted_values", "column": "x", "params": {"values": ["1", "abc"]}}, ADMIN)
out = quality.run_table("warehouse.dbo.nums", ADMIN, "test")
check("...and 2.0 is still refused when only 1 (and a word) is listed", out["results"][0]["status"] == "FAIL" and out["results"][0]["value"] == 1, out["results"])

# a run that takes too long is stopped, recorded and frees the table for the next run
quality.add_rule(REF, {"kind": "row_count", "params": {"min": 1}}, ADMIN)
quality.add_rule(REF, {"kind": "unique", "column": "order_id"}, ADMIN)
slow_orig = quality._measure
def slow(rule, ref, owner, cur, *a, **k):
    cur.execute("SELECT count(*) FROM range(100000000000) a")
    return slow_orig(rule, ref, owner, cur, *a, **k)
quality._measure = slow
try:
    t0 = _t.time()
    out = quality.run_table(REF, ADMIN, "test", timeout_s=2)
    took = _t.time() - t0
    check("a run is stopped at its time limit", took < 15, round(took, 1))
    check("...its rules are ERROR, saying it ran out of time", all(r["status"] == "ERROR" and "time" in (r["message"] or "") for r in out["results"]), out["results"])
    check("...and the table is free again", not quality._table_row(REF)["running"])
    wf.create_or_update_job({"id": "qslow", "name": "qslow", "enabled": True, "created_by": "admin",
                             "tasks": [{"id": "q", "name": "q", "type": "quality", "timeout_seconds": 3, "parameters": {"table": REF}}]})
    res = wf.run_pipeline("qslow")
    check("a job step over its time limit fails", res["task_runs"][0]["status"] == "FAILED", res["task_runs"][0])
    _t.sleep(1)
    check("...and the checks can run again at once", not quality._table_row(REF)["running"])
finally:
    quality._measure = slow_orig

if FAIL:
    print(f"\n{len(FAIL)} FAILED: {FAIL}")
    sys.exit(1)
print("\nALL PASSED")
