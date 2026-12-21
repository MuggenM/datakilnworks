#!/usr/bin/env python3
"""`RESTORE TABLE ... TO VERSION AS OF n | TIMESTAMP AS OF <time>` in the SQL editor (web/sql_restore.py): the Restore button's
rollback with its rule (WRITE on the catalog or MODIFY on the table, never a read-only catalog), every spelling, clear errors,
one history row with the text as typed.
    ci/run_test.sh sql_restore
Throwaway warehouse: warehouse.dbo.orders (three versions), catalog hr (hr.dbo.salaries, two versions) that only admin may
change, read-only catalog ro (ro.dbo.t, two versions)."""
import datetime, os, sys, tempfile, time

TMP = tempfile.mkdtemp(prefix="rs_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{WH}/catalogs/hr/dbo", f"{WH}/catalogs/ro/dbo", f"{TMP}/nb/Shared"):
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
write_deltalake(ORDERS, pa.table({"id": [1, 2]}))                                   # v0: 2 rows
time.sleep(1.2)
T_AFTER_V0 = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
time.sleep(1.2)
write_deltalake(ORDERS, pa.table({"id": [3]}), mode="append")                        # v1: 3 rows
write_deltalake(ORDERS, pa.table({"id": [4, 5, 6, 7]}), mode="append")               # v2: 7 rows
for root in (f"{WH}/catalogs/hr/dbo/salaries", f"{WH}/catalogs/ro/dbo/t"):
    write_deltalake(root, pa.table({"x": [1]}))
    write_deltalake(root, pa.table({"x": [2]}), mode="append")

from fastapi.testclient import TestClient  # noqa: E402
from web import auth, warehouses, sql_restore  # noqa: E402
import web.app as app_module  # noqa: E402
warehouses.create_catalog("Hr", "hr", "", None, False, "admin")
warehouses.create_catalog("Ro", "ro", "", None, True, "admin")
auth.create_user("uma", "userpass1234", "Uma", role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")


def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl


ADMIN, USER = client("admin"), client("uma")


def run(cl, q):
    b = cl.post("/api/sql/execute", json={"query": q, "warehouse_id": "wh_starter", "catalog": "warehouse"}).json()
    return b if isinstance(b, dict) else {"success": False, "error": str(b)}


def version(path):
    return DeltaTable(path).version()


def rows(path):
    return DeltaTable(path).to_pyarrow_table().num_rows


print("parsing")
check("other statements are not RESTORE", sql_restore.parse("SELECT 1") is None and sql_restore.parse("restored_at") is None)
p = sql_restore.parse('RESTORE TABLE "Warehouse".dbo.orders TO VERSION AS OF 1;')
check("quoted name, TO, a semicolon", p == {"name": ["warehouse", "dbo", "orders"], "version": 1, "timestamp_sql": None}, p)
p = sql_restore.parse("restore dbo.orders version as of 0")
check("lower case, no TABLE, no TO", p and p["name"] == ["dbo", "orders"] and p["version"] == 0, p)
p = sql_restore.parse("RESTORE TABLE t TO TIMESTAMP AS OF '2026-12-01 10:00'")
check("a time", p and p["timestamp_sql"] == "'2026-12-01 10:00'", p)
for bad in ("RESTORE TABLE t", "RESTORE TABLE t TO VERSION AS OF x", "RESTORE TABLE t TO VERSION AS OF 1; DROP TABLE t"):
    try:
        sql_restore.parse(bad)
        check(f"refused: {bad}", False)
    except sql_restore.RestoreSqlError:
        check(f"refused: {bad}", True)

print("restoring")
b = run(ADMIN, "RESTORE TABLE warehouse.dbo.orders TO VERSION AS OF 1")
check("RESTORE ... TO VERSION AS OF 1 succeeds", b.get("success"), b)
check("...adds a version and has version 1's rows", version(ORDERS) == 3 and rows(ORDERS) == 3, (version(ORDERS), rows(ORDERS)))
check("...says what it did", "version 1" in (b.get("message") or ""), b.get("message"))
check("the restore is a RESTORE commit", DeltaTable(ORDERS).history(1)[0].get("operation") == "RESTORE")
b = run(USER, f"RESTORE dbo.orders TIMESTAMP AS OF '{T_AFTER_V0}'")
check("a user with write access restores by time (two-part name)", b.get("success") and rows(ORDERS) == 2, b)
b = run(ADMIN, "RESTORE TABLE warehouse.dbo.orders TO VERSION AS OF 99")
check("a version that does not exist", not b.get("success") and "0 to" in (b.get("error") or ""), b)
b = run(ADMIN, "RESTORE TABLE warehouse.dbo.orders TO TIMESTAMP AS OF '2000-01-01'")
check("a time before the first version", not b.get("success") and "before" in (b.get("error") or "").lower(), b)
b = run(ADMIN, "RESTORE TABLE warehouse.dbo.nope TO VERSION AS OF 0")
check("an unknown table", not b.get("success"), b)

print("rights")
before = version(f"{WH}/catalogs/hr/dbo/salaries")
b = run(USER, "RESTORE TABLE hr.dbo.salaries TO VERSION AS OF 0")
check("no write access = refused", not b.get("success") and version(f"{WH}/catalogs/hr/dbo/salaries") == before, b)
b = run(ADMIN, "RESTORE TABLE ro.dbo.t TO VERSION AS OF 0")
check("a read-only catalog is never restored", not b.get("success") and "read-only" in (b.get("error") or ""), b)
b = run(ADMIN, "RESTORE TABLE hr.dbo.salaries TO VERSION AS OF 0")
check("admin restores in hr", b.get("success"), b)

print("history")
h = ADMIN.get("/api/history?limit=50").json()
entries = h.get("history") if isinstance(h, dict) else h
mine = [e for e in entries or [] if (e.get("query_text") or "").startswith("RESTORE TABLE warehouse.dbo.orders TO VERSION AS OF 1")]
check("one history row with the text as typed", len(mine) == 1 and mine[0].get("is_mutation"), mine)
check("no second row from the restore itself", not any((e.get("query_text") or "") == "RESTORE TABLE orders TO VERSION AS OF 1;" for e in entries or []))

print(f"\n{'ALL PASSED' if not FAIL else f'{len(FAIL)} FAILED: ' + ', '.join(FAIL)}")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
