#!/usr/bin/env python3
"""The change feed in SQL (web/time_travel_sql.py): `table_changes('catalog.schema.table', start [, end])` returns the rows
each version inserted and deleted (an update = a delete of the old row and an insert of the new one) with `_change_type`,
`_commit_version` and `_commit_timestamp`, governed like the table (rights, today's masks and row filters).
    ci/run_test.sh sql_table_changes
Throwaway warehouse: warehouse.dbo.orders (v0 insert 1,2; v1 insert 3; v2 delete 1; v3 update 2; v4 OPTIMIZE),
warehouse.dbo.wide (a column added at v1, one more row at v2), warehouse.dbo.many (60 versions), catalog hr only admin reads."""
import os, sys, tempfile, time

TMP = tempfile.mkdtemp(prefix="tc_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{WH}/catalogs/hr/dbo", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


import pyarrow as pa  # noqa: E402
from deltalake import DeltaTable, write_deltalake  # noqa: E402

ORDERS = f"{WH}/dbo/orders"
write_deltalake(ORDERS, pa.table({"id": [1, 2], "amount": [10.0, 20.0], "country": ["nl", "de"]}))   # v0
write_deltalake(ORDERS, pa.table({"id": [3], "amount": [30.0], "country": ["nl"]}), mode="append")    # v1
DeltaTable(ORDERS).delete("id = 1")                                                                    # v2
DeltaTable(ORDERS).update(updates={"amount": "25.0"}, predicate="id = 2")                              # v3
DeltaTable(ORDERS).optimize.compact()                                                                  # v4 (no data change)
write_deltalake(f"{WH}/dbo/wide", pa.table({"a": [1]}))
write_deltalake(f"{WH}/dbo/wide", pa.table({"a": [2], "b": ["x"]}), mode="append", schema_mode="merge")
write_deltalake(f"{WH}/dbo/wide", pa.table({"a": [3], "b": ["y"]}), mode="append")
for i in range(60):
    write_deltalake(f"{WH}/dbo/many", pa.table({"i": [i]}), mode="append")
write_deltalake(f"{WH}/catalogs/hr/dbo/salaries", pa.table({"x": [1]}))
write_deltalake(f"{WH}/catalogs/hr/dbo/salaries", pa.table({"x": [2]}), mode="append")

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
    b = cl.post("/api/sql/execute", json={"query": q, "warehouse_id": "wh_starter", "catalog": "warehouse"}).json()
    return b if isinstance(b, dict) else {"success": False, "error": str(b)}


def rows(cl, q):
    b = sql(cl, q)
    return [list(r.values()) for r in (b.get("rows") or [])] if b.get("success") else ("error", b.get("error"))


TC = "table_changes('warehouse.dbo.orders', {})"
SEL = "SELECT _commit_version, _change_type, id, amount FROM {} ORDER BY 1, 2 DESC, 3"

print("changes")
r = rows(ADMIN, SEL.format(TC.format("1")))
check("from version 1: insert 3; delete 1; update 2 = delete + insert",
      r == [[1, "insert", 3, 30.0], [2, "delete", 1, 10.0], [3, "insert", 2, 25.0], [3, "delete", 2, 20.0]], r)
r = rows(ADMIN, SEL.format(TC.format("0, 1")))
check("version 0 counts as inserts; an end version", r == [[0, "insert", 1, 10.0], [0, "insert", 2, 20.0], [1, "insert", 3, 30.0]], r)
r = rows(ADMIN, SEL.format(TC.format("4")))
check("a version without data changes (OPTIMIZE) has none", r == [], r)
b = sql(ADMIN, f"SELECT * FROM {TC.format('2, 2')}")
check("the columns of the table plus the three change columns",
      [c["name"] for c in b.get("columns") or []] == ["id", "amount", "country", "_change_type", "_commit_version", "_commit_timestamp"], b.get("columns"))
check("_commit_timestamp is the commit's time", b.get("rows") and str(b["rows"][0]["_commit_timestamp"])[:4] == time.strftime("%Y"), b.get("rows"))
r = rows(ADMIN, "SELECT count(*) FROM table_changes('dbo.orders', 1) c WHERE c._change_type = 'delete'")
check("a two-part name, an alias and a filter", r == [[2]], r)
first = DeltaTable(ORDERS).history()[-1]["timestamp"] / 1000
start = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(first - 5))
r = rows(ADMIN, f"SELECT count(*) FROM table_changes('warehouse.dbo.orders', '{start}')")
check("a start time", r == [[6]], r)

print("errors")
for label, q, word in (("a start after the last version", SEL.format(TC.format("9")), "versions 0 to 4"),
                       ("an end before the start", SEL.format(TC.format("3, 1")), "before"),
                       ("too many versions at once", "SELECT * FROM table_changes('warehouse.dbo.many', 0)", "50"),
                       ("the columns changed in the range", "SELECT * FROM table_changes('warehouse.dbo.wide', 0)", "column"),
                       ("not a table name", "SELECT * FROM table_changes(42, 0)", "name"),
                       ("an unknown table", "SELECT * FROM table_changes('warehouse.dbo.nope', 0)", "delta")):
    r = rows(ADMIN, q)
    check(label, r[0] == "error" and word in str(r[1]).lower(), r)
r = rows(ADMIN, "SELECT count(*) FROM table_changes('warehouse.dbo.wide', 2)")
check("...but a range after the change works", r == [[1]], r)

print("rights, masks and row filters")
r = rows(USER, "SELECT * FROM table_changes('hr.dbo.salaries', 0)")
check("no access to the table = no changes", r[0] == "error", r)
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", column_name="amount", tag_key="pii", tag_value="financial")
policies.create_policy({"name": "hide amounts", "tag_key": "pii", "tag_value": "financial", "mask_type": "null", "except_roles": ["admin"]}, actor="admin")
r = rows(USER, "SELECT _change_type, id, amount FROM table_changes('warehouse.dbo.orders', 2, 2)")
check("today's mask applies to the change feed", r == [["delete", 1, None]], r)
r = rows(USER, "SELECT count(*) FROM table_changes('warehouse.dbo.orders', 3, 3)")
check("an update only in a masked column is not visible as a change", r == [[0]], r)
tags.create_definition("nl_only", "rows of the Netherlands", actor="admin")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="orders", tag_key="nl_only", tag_value="")
row_filters.create_row_policy({"name": "nl rows", "tag_key": "nl_only", "filter_mode": "custom", "filter_column": "country",
                               "filter_expr": "{col} = 'nl'", "except_roles": ["admin"]}, actor="admin")
r = rows(USER, "SELECT _commit_version, _change_type, id FROM table_changes('warehouse.dbo.orders', 0) ORDER BY 1, 3")
check("today's row filter applies (no German rows)", r == [[0, "insert", 1], [1, "insert", 3], [2, "delete", 1]], r)

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
