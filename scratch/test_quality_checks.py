#!/usr/bin/env python3
"""Scheduled data quality checks (web/quality.py): every rule kind passing and failing on a real Delta table, ERROR (never PASS) for a
rule that cannot run, validation of what a rule may contain, the run's state and history; later sections cover the routes, who sees
measured values, the schedule, the messages and the job step.
    ci/run_test.sh quality_checks
Throwaway warehouse: warehouse.dbo.orders (5 rows with one empty customer_id, one duplicated order_id, one amount out of range and one
unknown status), catalog hr (hr.dbo.salaries) that only admin reads."""
import datetime, os, sqlite3, sys, tempfile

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

if FAIL:
    print(f"\n{len(FAIL)} FAILED: {FAIL}")
    sys.exit(1)
print("\nALL PASSED")
