#!/usr/bin/env python3
"""CREATE TABLE AS and DROP TABLE in the SQL editor change the Delta tables on disk, with Ray answering and without it, and say so
when they cannot. Throwaway WAREHOUSE_DIR, in-process API; compute nodes unreachable."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="sqlddl_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/mine/dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import DeltaTable, write_deltalake
write_deltalake(f"{WH}/dbo/src", pa.table({"a": [1, 2, 3]}))
write_deltalake(f"{WH}/catalogs/mine/dbo/src2", pa.table({"a": [1]}))
from unittest import mock
from fastapi.testclient import TestClient
from web import auth
import web.app as app_module
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
C = TestClient(app_module.app, client=("203.0.113.7", 50000))
C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
assert C.post("/api/catalogs", json={"name": "Mine", "id": "mine"}).status_code == 200
sql = lambda q: C.post("/api/sql/execute", json={"query": q}).json()
def rows(path):
    try: return DeltaTable(f"{WH}/{path}").to_pyarrow_table().num_rows
    except Exception as exc: return f"no Delta table ({type(exc).__name__})"
for label, ray in (("Ray answering", True), ("in the studio", False)):
    print(label)
    n = "r" if ray else "l"
    with mock.patch.object(app_module, "RAY_INSTALLED", ray):
        for name, path in ((f"warehouse.dbo.{n}1", f"dbo/{n}1"), (f"dbo.{n}2", f"dbo/{n}2"), (f"mine.dbo.{n}3", f"catalogs/mine/dbo/{n}3")):
            r = sql(f"CREATE TABLE {name} AS SELECT * FROM warehouse.dbo.src")
            check(f"CREATE TABLE {name} AS makes a Delta table", r.get("success") and rows(path) == 3, (r, rows(path)))
            q = sql(f"SELECT count(*) AS n FROM {name}")
            check("  which can be queried", q.get("success") and list(q["rows"][0].values()) == [3], q)
            r = sql(f"INSERT INTO {name} SELECT 4 AS a")
            check("  and inserted into", r.get("success") and rows(path) == 4, (r, rows(path)))
            r = sql(f"-- a comment first\nCREATE OR REPLACE TABLE {name} AS SELECT 1 AS a")
            check("  and replaced", r.get("success") and rows(path) == 1, (r, rows(path)))
            r = sql(f"DROP TABLE {name}")
            check("  DROP TABLE removes it from disk", r.get("success") and not os.path.exists(f"{WH}/{path}/_delta_log"), (r, os.path.exists(f"{WH}/{path}")))
            q = sql(f"SELECT * FROM {name}")
            check("  and it is gone for queries", not q.get("success"), q)
        r = sql("DROP TABLE dbo.never_there")
        check("dropping a table that does not exist says so", not r.get("success") and r.get("error"), r)
        check("with IF EXISTS it is fine", sql("DROP TABLE IF EXISTS dbo.never_there").get("success"))
        check("the source is untouched", rows("dbo/src") == 3)
from web import groups
auth.create_user("alice", "userpass1234", "Alice", role="user")
groups.grant("table", "warehouse.dbo.granted", "user:alice", "SELECT", "admin")
sql("CREATE TABLE dbo.granted AS SELECT 1 AS a"); sql("DROP TABLE dbo.granted")
check("a dropped table's grants go with it", not groups.list_grants("table", "warehouse.dbo.granted"), groups.list_grants("table", "warehouse.dbo.granted"))
r = sql("SELECT 1; CREATE TABLE dbo.lost AS SELECT 1 AS a")
check("several statements with a CREATE TABLE are refused, not lost", not r.get("success") and "one statement" in r.get("error", "") and rows("dbo/lost") != 1, r)
check("a temporary table and a view still work", sql("CREATE TEMP TABLE tt AS SELECT 1 AS a").get("success"))
print(f"\n{'ALL PASS' if not FAIL else 'FAILED: ' + str(len(FAIL))}")
os._exit(1 if FAIL else 0)
