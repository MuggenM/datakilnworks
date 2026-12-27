#!/usr/bin/env python3
"""A schema without tables shows in the catalog tree (hand test after N63: `CREATE SCHEMA warehouse.ticket` and the New schema dialog
both answered OK and nothing appeared), for the default catalog and another one, by the dialog's route and by SQL; the default
catalog's own folders (catalogs, volumes, mlflow, exports, ...) and hidden ones never become schemas. Throwaway WAREHOUSE_DIR."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="emptyschema_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/mine/dbo", ".metadata", "volumes/warehouse/dbo/landing", "mlflow", "exports", ".hidden_one"):
    os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/src", pa.table({"a": [1, 2, 3]}))
write_deltalake(f"{WH}/rootlevel", pa.table({"a": [1]}))          # a table directly in the catalog folder: listed under dbo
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


def schemas(cat):
    for c in C.get("/api/catalogs").json().get("catalogs", C.get("/api/catalogs").json()):
        if isinstance(c, dict) and c.get("id") == cat:
            return {s["name"]: [t["name"] for t in s.get("tables", [])] for s in c.get("schemas", [])}
    return None


print("1. the New schema dialog")
r = C.post("/api/catalogs/warehouse/schemas", json={"schema_name": "ticket"})
check("the route answers OK", r.status_code == 200, r.text[:200])
s = schemas("warehouse")
check("the new empty schema shows in the tree", s is not None and "ticket" in s and s["ticket"] == [], s)
check("...next to the schema with tables", s and s.get("dbo") and "src" in s["dbo"] and "rootlevel" in s["dbo"], s)
check("the catalog's own folders and hidden ones are no schemas",
      s and not ({"catalogs", "volumes", "mlflow", "exports", ".metadata", ".hidden_one", "rootlevel"} & set(s)), s and sorted(s))
r = C.post("/api/catalogs/mine/schemas", json={"schema_name": "silver"})
s = schemas("mine")
check("an empty schema of another catalog shows too", r.status_code == 200 and s is not None and "silver" in s, (r.text[:200], s))
r = C.post("/api/catalogs/warehouse/schemas", json={"schema_name": "volumes"})
check("a reserved name is refused (it would never show)", r.status_code == 400, (r.status_code, r.text[:200]))

print("2. CREATE SCHEMA in SQL")
r = C.post("/api/sql/execute", json={"query": "CREATE SCHEMA warehouse.gold"}).json()
s = schemas("warehouse")
check("CREATE SCHEMA warehouse.gold shows in the tree", r.get("success") and s and "gold" in s, (r, s and sorted(s)))
r = C.post("/api/sql/execute", json={"query": "CREATE SCHEMA mine.bronze"}).json()
s = schemas("mine")
check("...and in another catalog", r.get("success") and s and "bronze" in s, (r, s and sorted(s)))

r = C.post("/api/sql/execute", json={"query": "CREATE SCHEMA warehouse.gold"}).json()
check("again without IF NOT EXISTS: already exists", not r.get("success") and "already exists" in (r.get("error") or ""), r)
r = C.post("/api/sql/execute", json={"query": "CREATE SCHEMA IF NOT EXISTS warehouse.gold"}).json()
check("...with IF NOT EXISTS: fine", r.get("success"), r)
r = C.post("/api/sql/execute", json={"query": "CREATE TABLE warehouse.gold.t AS SELECT 1 AS x"}).json()
s = schemas("warehouse")
check("a table made in the new schema is listed under it", r.get("success") and s and s.get("gold") == ["t"], (r, s))
r = C.post("/api/sql/execute", json={"query": "CREATE SCHEMA warehouse.volumes"}).json()
check("CREATE SCHEMA of a reserved name is refused", not r.get("success"), r)

print("3. rights and governance")
auth.create_user("bob", "userpass1234", "Bob", "user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
B = TestClient(app_module.app, client=("203.0.113.8", 50000))
B.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("bob")))
r = B.post("/api/sql/execute", json={"query": "CREATE SCHEMA mine.bobs"}).json()
check("a user who may not change the catalog is refused", not r.get("success") and not os.path.isdir(f"{WH}/catalogs/mine/bobs"), r)
from web.governance import gateway, policies, tags
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="src", column_name="a", tag_key="pii", tag_value="name")
policies.create_policy({"name": "Mask a", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
g = gateway.govern_sql("CREATE SCHEMA warehouse.bobs2", auth.get_user_by_username("bob"), client="sql_editor")
check("governance reads CREATE SCHEMA for a masked user (no 'could not be verified')", not g.blocked, g.blocked)
g = gateway.govern_sql("DROP SCHEMA warehouse.bobs2", auth.get_user_by_username("bob"), client="sql_editor")
check("...and DROP SCHEMA", not (g.blocked or "").startswith("The query could not be verified"), g.blocked)

print("4. DROP SCHEMA")
from web import groups as _groups
r = C.post("/api/sql/execute", json={"query": "CREATE SCHEMA warehouse.tmp_s"}).json()
_groups.grant("schema", "warehouse.tmp_s", f"user:{auth.get_user_by_username('bob')['id']}", "SELECT", "admin")
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA warehouse.tmp_s"}).json()
s = schemas("warehouse")
check("DROP SCHEMA of an empty schema removes it from the tree and the disk",
      r.get("success") and s is not None and "tmp_s" not in s and not os.path.exists(f"{WH}/tmp_s"), (r, s and sorted(s)))
check("...and its grants", not _groups.list_grants("schema", "warehouse.tmp_s"), _groups.list_grants("schema", "warehouse.tmp_s"))
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA warehouse.tmp_s"}).json()
check("again: it does not exist", not r.get("success") and "does not exist" in (r.get("error") or ""), r)
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA IF EXISTS warehouse.tmp_s"}).json()
check("...IF EXISTS: fine", r.get("success"), r)
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA warehouse.gold"}).json()
check("a schema with a table is refused, naming what is in it", not r.get("success") and "1 table" in (r.get("error") or "")
      and os.path.isdir(f"{WH}/gold/t/_delta_log"), r)
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA warehouse.gold CASCADE"}).json()
check("...CASCADE too (nothing is deleted with it)", not r.get("success") and os.path.isdir(f"{WH}/gold/t/_delta_log"), r)
os.makedirs(f"{WH}/filesonly"); open(f"{WH}/filesonly/notes.txt", "w").write("x")
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA warehouse.filesonly"}).json()
check("a schema folder with other files is refused", not r.get("success") and os.path.exists(f"{WH}/filesonly/notes.txt"), r)
for name in ("dbo", "volumes"):
    r = C.post("/api/sql/execute", json={"query": f"DROP SCHEMA warehouse.{name}"}).json()
    check(f"DROP SCHEMA warehouse.{name} is refused", not r.get("success") and os.path.isdir(f"{WH}/{name}"), r)
r = C.post("/api/sql/execute", json={"query": "DROP SCHEMA mine.silver"}).json()
s = schemas("mine")
check("an empty schema of another catalog is dropped too", r.get("success") and s is not None and "silver" not in s, (r, s))
os.makedirs(f"{WH}/catalogs/mine/keep")
r = B.post("/api/sql/execute", json={"query": "DROP SCHEMA mine.keep"}).json()
check("a user who may not change the catalog cannot drop", not r.get("success") and os.path.isdir(f"{WH}/catalogs/mine/keep"), r)

print("5. the Delete schema button (DELETE /api/catalogs/{catalog}/schemas/{schema})")
os.makedirs(f"{WH}/btn_s"); _groups.grant("schema", "warehouse.btn_s", f"user:{auth.get_user_by_username('bob')['id']}", "SELECT", "admin")
r = C.delete("/api/catalogs/warehouse/schemas/btn_s")
s = schemas("warehouse")
check("an empty schema is deleted: gone from the tree and the disk", r.status_code == 200 and s is not None and "btn_s" not in s
      and not os.path.exists(f"{WH}/btn_s"), (r.status_code, r.text[:200], s and sorted(s)))
check("...with its grants", not _groups.list_grants("schema", "warehouse.btn_s"))
r = C.delete("/api/catalogs/warehouse/schemas/btn_s")
check("a schema that does not exist is 404", r.status_code == 404, (r.status_code, r.text[:200]))
r = C.delete("/api/catalogs/warehouse/schemas/gold")
check("a schema with a table is 409 and says what is in it", r.status_code == 409 and "1 table" in r.text
      and os.path.isdir(f"{WH}/gold/t/_delta_log"), (r.status_code, r.text[:200]))
for name in ("dbo", "volumes", "..", "Bad-Name"):
    r = C.delete(f"/api/catalogs/warehouse/schemas/{name}")
    check(f"'{name}' is refused (400)", r.status_code in (400, 404) and os.path.isdir(f"{WH}/dbo") and os.path.isdir(f"{WH}/volumes"),
          (r.status_code, r.text[:200]))
os.makedirs(f"{WH}/catalogs/mine/keep2")
r = B.delete("/api/catalogs/mine/schemas/keep2")
check("a user who may not change the catalog gets 403", r.status_code == 403 and os.path.isdir(f"{WH}/catalogs/mine/keep2"),
      (r.status_code, r.text[:200]))
r = C.delete("/api/catalogs/nosuchcat/schemas/x")
check("an unknown catalog is 404", r.status_code == 404, (r.status_code, r.text[:200]))
h = C.get("/api/history").json()
rows = h.get("history", h if isinstance(h, list) else [])
check("the deletion is in the query history as DROP SCHEMA", any("DROP SCHEMA warehouse.btn_s" in (x.get("query_text") or "") for x in rows),
      [x.get("query_text") for x in rows[:5]])

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
