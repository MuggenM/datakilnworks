#!/usr/bin/env python3
"""Time travel inside a query (web/time_travel_sql.py): `t VERSION AS OF n`, `t TIMESTAMP AS OF '...'` and `t AT (VERSION => n |
TIMESTAMP => ...)` in the SQL editor, governed like the table itself (rights, masks and row filters of today), read through a
pinned copy of the log; clear errors for a missing version, a time before the first one and anything that is not a Delta table.
    ci/run_test.sh sql_time_travel
Throwaway warehouse: warehouse.dbo.orders with three versions, warehouse.dbo.linked (a link planted in its log), catalog hr
(hr.dbo.salaries, two versions) that only admin reads."""
import datetime, os, sys, tempfile, time

TMP = tempfile.mkdtemp(prefix="tt_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{WH}/catalogs/hr/dbo", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "GOVERNANCE_MODE"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


import pyarrow as pa  # noqa: E402
from deltalake import DeltaTable, write_deltalake  # noqa: E402

ORDERS = f"{WH}/dbo/orders"
write_deltalake(ORDERS, pa.table({"id": [1, 2], "amount": [10.0, 20.0], "country": ["nl", "de"]}))            # version 0
time.sleep(1.2)
T_AFTER_V0 = datetime.datetime.now(datetime.timezone.utc)
time.sleep(1.2)
write_deltalake(ORDERS, pa.table({"id": [3], "amount": [30.0], "country": ["nl"]}), mode="append")              # version 1
time.sleep(1.2)
T_AFTER_V1 = datetime.datetime.now(datetime.timezone.utc)
time.sleep(1.2)
DeltaTable(ORDERS).delete("id = 1")                                                                             # version 2
write_deltalake(f"{WH}/dbo/linked", pa.table({"x": [1]}))
write_deltalake(f"{WH}/dbo/linked", pa.table({"x": [2]}), mode="append")
write_deltalake(f"{WH}/catalogs/hr/dbo/salaries", pa.table({"employee": ["a"], "salary": [1000]}))
write_deltalake(f"{WH}/catalogs/hr/dbo/salaries", pa.table({"employee": ["b"], "salary": [2000]}), mode="append")

from fastapi.testclient import TestClient  # noqa: E402
from web import auth, warehouses  # noqa: E402
import web.app as app_module  # noqa: E402
from web.governance import policies, row_filters, tags  # noqa: E402
warehouses.create_catalog("Hr", "hr", "", None, False, "admin")
auth.create_user("uma", "userpass1234", "Uma", role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")


def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl


ADMIN, USER = client("admin"), client("uma")


def sql(cl, q):
    r = cl.post("/api/sql/execute", json={"query": q, "warehouse_id": "wh_starter", "catalog": "warehouse"})
    body = r.json()
    return body if isinstance(body, dict) else {"success": False, "error": str(body)}


def rows(cl, q):
    b = sql(cl, q)
    return [list(r.values()) for r in (b.get("rows") or [])] if b.get("success") else ("error", b.get("error") or b.get("detail"))


def count(cl, q):
    r = rows(cl, q)
    return r[0][0] if isinstance(r, list) and r else r


def ts(t):
    return t.strftime("%Y-%m-%d %H:%M:%S")


print("versions")
O = "warehouse.dbo.orders"
check("the latest version has two rows (sanity)", count(ADMIN, f"SELECT count(*) FROM {O}") == 2)
check("VERSION AS OF 0", count(ADMIN, f"SELECT count(*) FROM {O} VERSION AS OF 0") == 2, count(ADMIN, f"SELECT count(*) FROM {O} VERSION AS OF 0"))
check("VERSION AS OF 1", count(ADMIN, f"SELECT count(*) FROM {O} VERSION AS OF 1") == 3)
check("lower case and an alias", rows(ADMIN, f"select o.id from {O} version as of 1 as o order by 1") == [[1], [2], [3]])
check("AT (VERSION => 1)", count(ADMIN, f"SELECT count(*) FROM {O} AT (VERSION => 1)") == 3)
check("a two-part name in the default catalog", count(ADMIN, "SELECT count(*) FROM dbo.orders VERSION AS OF 0") == 2)
check("a diff of two versions in one query",
      rows(ADMIN, f"SELECT id FROM {O} VERSION AS OF 1 EXCEPT SELECT id FROM {O} ORDER BY 1") == [[1]])
check("the same table twice at two versions", rows(ADMIN, f"SELECT (SELECT count(*) FROM {O} VERSION AS OF 0), (SELECT count(*) FROM {O} VERSION AS OF 1)") == [[2, 3]])

print("timestamps")
check("TIMESTAMP AS OF a time between v0 and v1", count(ADMIN, f"SELECT count(*) FROM {O} TIMESTAMP AS OF '{ts(T_AFTER_V0)}'") == 2,
      count(ADMIN, f"SELECT count(*) FROM {O} TIMESTAMP AS OF '{ts(T_AFTER_V0)}'"))
check("TIMESTAMP AS OF a time between v1 and v2", count(ADMIN, f"SELECT count(*) FROM {O} TIMESTAMP AS OF '{ts(T_AFTER_V1)}'") == 3)
check("a TIMESTAMP literal", count(ADMIN, f"SELECT count(*) FROM {O} TIMESTAMP AS OF TIMESTAMP '{ts(T_AFTER_V1)}'") == 3)
check("AT (TIMESTAMP => ...)", count(ADMIN, f"SELECT count(*) FROM {O} AT (TIMESTAMP => '{ts(T_AFTER_V0)}')") == 2)
check("an offset in the text is honoured",
      count(ADMIN, f"SELECT count(*) FROM {O} TIMESTAMP AS OF '{(T_AFTER_V0 + datetime.timedelta(hours=2)).strftime('%Y-%m-%d %H:%M:%S')}+02:00'") == 2)
check("current_timestamp minus an interval", count(ADMIN, f"SELECT count(*) FROM {O} TIMESTAMP AS OF current_timestamp - INTERVAL 0 SECOND") == 2)

print("errors")
r = rows(ADMIN, f"SELECT * FROM {O} VERSION AS OF 99")
check("a version that does not exist is named", r[0] == "error" and "99" in str(r[1]) and "0 to 2" in str(r[1]), r)
check("...as a plain error, not a governance refusal", sql(ADMIN, f"SELECT * FROM {O} VERSION AS OF 99").get("governance_blocked") is False)
r = rows(ADMIN, f"SELECT * FROM {O} TIMESTAMP AS OF '2000-01-01 00:00:00'")
check("a time before the first version", r[0] == "error" and "before" in str(r[1]).lower(), r)
r = rows(ADMIN, f"SELECT * FROM {O} TIMESTAMP AS OF 'not a time'")
check("a text that is no time", r[0] == "error" and "time" in str(r[1]).lower(), r)
r = rows(ADMIN, f"SELECT * FROM {O} TIMESTAMP AS OF (SELECT max(amount) FROM {O})")
check("a subquery as the time is refused", r[0] == "error", r)
r = rows(ADMIN, "WITH c AS (SELECT 1 AS a) SELECT * FROM c VERSION AS OF 0")
check("a CTE has no versions", r[0] == "error" and "delta" in str(r[1]).lower(), r)
r = rows(ADMIN, "SELECT * FROM warehouse.dbo.nope VERSION AS OF 0")
check("an unknown table", r[0] == "error", r)

print("a link in the log")
log = f"{WH}/dbo/linked/_delta_log"
os.remove(f"{log}/00000000000000000001.json")
os.symlink("/etc/hostname", f"{log}/00000000000000000001.json")
r = rows(ADMIN, "SELECT * FROM warehouse.dbo.linked VERSION AS OF 1")
check("a version through a planted link is refused", r[0] == "error", r)

print("rights, masks and row filters")
r = rows(USER, "SELECT * FROM hr.dbo.salaries VERSION AS OF 0")
check("no access to the catalog = no access to its old versions", r[0] == "error", r)
check("...while admin reads it", count(ADMIN, "SELECT count(*) FROM hr.dbo.salaries VERSION AS OF 0") == 1)
if "pii" not in [d["tag_key"] for d in tags.list_definitions()]:
    tags.create_definition("pii", "personal data", actor="admin")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="amount", tag_key="pii", tag_value="financial")
policies.create_policy({"name": "hide amounts", "tag_key": "pii", "tag_value": "financial", "mask_type": "null", "except_roles": ["admin"]}, actor="admin")
b = sql(USER, f"SELECT id, amount FROM {O} VERSION AS OF 0 ORDER BY id")
check("today's mask applies to an old version", b.get("success") and [r["amount"] for r in b["rows"]] == [None, None], b)
check("...and the answer says so", bool(b.get("masked_columns")), b.get("masked_columns"))
b = sql(ADMIN, f"SELECT amount FROM {O} VERSION AS OF 0 ORDER BY id")
check("admin is exempt", [r["amount"] for r in b.get("rows") or []] == [10.0, 20.0], b)
tags.create_definition("nl_only", "rows of the Netherlands", actor="admin")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", tag_key="nl_only", tag_value="")
row_filters.create_row_policy({"name": "nl rows", "tag_key": "nl_only", "filter_mode": "custom", "filter_column": "country", "filter_expr": "{col} = 'nl'",
                               "except_roles": ["admin"]}, actor="admin")
check("today's row filter applies to an old version", rows(USER, f"SELECT id FROM {O} VERSION AS OF 1 ORDER BY id") == [[1], [3]],
      rows(USER, f"SELECT id FROM {O} VERSION AS OF 1 ORDER BY id"))
check("...in a diff too", rows(USER, f"SELECT id FROM {O} VERSION AS OF 1 EXCEPT SELECT id FROM {O} ORDER BY 1") == [[1]])

print("writes and history")
b = sql(ADMIN, f"CREATE TABLE warehouse.dbo.orders_v0 AS SELECT * FROM {O} VERSION AS OF 0")
check("CREATE TABLE AS from an old version", b.get("success"), b)
check("...holds that version's rows", count(ADMIN, "SELECT count(*) FROM warehouse.dbo.orders_v0") == 2)
h = ADMIN.get("/api/history?limit=20").json()
entries = h.get("history") if isinstance(h, dict) else h
check("history keeps the text as typed", any("VERSION AS OF 0" in (e.get("query_text") or "") for e in entries or []), str(entries)[:300])

print("the Postgres gateway's classifier")
from web import pg_readonly  # noqa: E402
try:
    pg_readonly.classify(f"SELECT * FROM {O} VERSION AS OF 0")
    check("a time-travel query counts as a read", True)
except Exception as exc:
    check("a time-travel query counts as a read", False, exc)

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
