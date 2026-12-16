#!/usr/bin/env python3
"""An admin's SQL cannot reach the server's own files: the keys, `.metadata`, other processes' environment, the studio's code.
Admins keep every table and catalog, remote sources, named extensions and temporary secrets; `GOVERNANCE_ADMIN_FILES=open` is the
break-glass switch. Throwaway WAREHOUSE_DIR and key folder, in-process API.
    ci/run_test.sh admin_file_fence"""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="adminfence_")
WH = os.path.join(TMP, "warehouse")
KEYS = os.path.join(TMP, "secrets")
for d in ("dbo", "catalogs/private/dbo", ".metadata", "volumes/warehouse/dbo/v", "exports"): os.makedirs(os.path.join(WH, d))
for d in (KEYS, f"{TMP}/code", f"{TMP}/allowed"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, DKW_SECRETS_DIR=KEYS, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  GOVERNANCE_ALLOWED_PATHS=f"{TMP}/allowed",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "GOVERNANCE_ADMIN_FILES", "DKW_COMPUTE_SECRETS_DIR"): os.environ.pop(v, None)
os.environ["PROBE_ENV"] = "TOP-SECRET-ENV"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/people", pa.table({"v": ["PUBLIC"]}))
write_deltalake(f"{WH}/catalogs/private/dbo/t", pa.table({"v": ["PRIVATE-OK"]}))
open(f"{KEYS}/probe_key", "w").write("TOP-SECRET-KEY")
open(f"{WH}/.metadata/probe.txt", "w").write("TOP-SECRET-META")
open(f"{TMP}/outside.csv", "w").write("a\nTOP-SECRET-OUT\n")
open(f"{TMP}/allowed/ok.csv", "w").write("a\nALLOWED\n")
open(f"{WH}/volumes/warehouse/dbo/v/ok.csv", "w").write("a\nVOLUME\n")
os.symlink(f"{TMP}/outside.csv", f"{WH}/volumes/warehouse/dbo/v/link.csv")
os.makedirs(f"{WH}/dbo/ice/metadata")                  # an Iceberg folder inside the warehouse: its metadata may name any file
open(f"{WH}/dbo/ice/metadata/v1.metadata.json", "w").write('{"format-version": 2, "location": "/"}')
open(f"{WH}/dbo/ice/metadata/version-hint.text", "w").write("1")

from fastapi.testclient import TestClient
from web import auth
import web.app as app_module
FAIL = []
SECRETS = ("TOP-SECRET-KEY", "TOP-SECRET-META", "TOP-SECRET-OUT", "TOP-SECRET-ENV")
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN = TestClient(app_module.app, client=("203.0.113.7", 50000))
ADMIN.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"})
sql = lambda q: ADMIN.post("/api/sql/execute", json={"query": q}).json()
def refused(r):
    return not r.get("success") and not any(s in str(r) for s in SECRETS)
def fenced(r):                                   # refused by the fence itself, not by a failing engine call
    return refused(r) and any(t in str(r) for t in ("Admins cannot", "platform metadata files"))

print("what admins keep")
for label, q in {"a table": "SELECT v FROM people", "another catalog's table": "SELECT v FROM private.dbo.t",
                 "a table's files": f"SELECT * FROM delta_scan('{WH}/catalogs/private/dbo/t')",
                 "a volume file": f"SELECT * FROM read_csv_auto('{WH}/volumes/warehouse/dbo/v/ok.csv')",
                 "a file in GOVERNANCE_ALLOWED_PATHS": f"SELECT * FROM read_csv_auto('{TMP}/allowed/ok.csv')"}.items():
    r = sql(q)
    check(f"admin reads {label}", r.get("success") and any(s in str(r) for s in ("PUBLIC", "PRIVATE-OK", "VOLUME", "ALLOWED")), r)
r = sql(f"COPY (SELECT 1 AS n) TO '{WH}/volumes/warehouse/dbo/v/out.csv'")
check("admin writes a volume file with COPY", r.get("success") and os.path.exists(f"{WH}/volumes/warehouse/dbo/v/out.csv"), r)
for label, q in {"a temporary S3 secret": "CREATE SECRET fence_s3 (TYPE s3, KEY_ID 'k', SECRET 's', ENDPOINT '127.0.0.1:9')",
                 "a named extension (INSTALL)": "INSTALL httpfs", "a named extension (LOAD)": "LOAD httpfs",
                 "ATTACH of a Postgres connection string": "ATTACH 'dbname=x host=127.0.0.1 port=9' AS pg (TYPE postgres, READ_ONLY)"}.items():
    r = sql(q)
    check(f"the fence does not refuse {label}", "Admins cannot" not in str(r), r)

print("what the fence refuses")
REFUSED = {
    "a key file": f"SELECT * FROM read_text('{KEYS}/probe_key')",
    "a key file by file://": f"SELECT * FROM read_text('file://{KEYS}/probe_key')",
    "a key file by a wildcard": f"SELECT * FROM read_text('{TMP}/secre*/probe_key')",
    ".metadata": f"SELECT * FROM read_text('{WH}/.metadata/probe.txt')",
    "a file outside the warehouse": f"SELECT * FROM read_csv_auto('{TMP}/outside.csv')",
    "a bare path outside": f"SELECT * FROM '{TMP}/outside.csv'",
    "a link planted in a volume": f"SELECT * FROM read_csv_auto('{WH}/volumes/warehouse/dbo/v/link.csv')",
    "the environment": "SELECT content FROM read_text('/proc/self/environ')",
    "another process's environment": "SELECT content FROM read_text('/proc/1/environ')",
    "/etc/passwd": "SELECT content FROM read_text('/etc/passwd')",
    "a computed path": f"SELECT * FROM read_text('{KEYS}/' || 'probe_key')",
    "query() from a string": f"SELECT * FROM query('SELECT * FROM read_text(''{KEYS}/probe_key'')')",
    "a second statement": f"SELECT 1; SELECT * FROM read_text('{KEYS}/probe_key')",
    "COPY reading a key file": f"COPY people FROM '{KEYS}/probe_key'",
    "SUMMARIZE of a key file": f"SUMMARIZE SELECT content FROM read_text('{KEYS}/probe_key')",
    "DESCRIBE of a file outside": f"DESCRIBE SELECT * FROM read_csv_auto('{TMP}/outside.csv', header=true)",
    "sqlite_scan of a local database": f"SELECT * FROM sqlite_scan('{KEYS}/auth.db', 'users')",
    "glob of the key folder": f"SELECT * FROM glob('{KEYS}/*')",
    "getenv()": "SELECT getenv('PROBE_ENV') AS v",
    "COPY writing the studio's code": f"COPY (SELECT 1 AS n) TO '{TMP}/code/evil.py'",
    "ATTACH of a local database file": f"ATTACH '{KEYS}/auth.db' AS stolen (TYPE sqlite)",
    "LOAD from a path": "LOAD '/tmp/evil.duckdb_extension'",
    "INSTALL from a custom repository": "INSTALL httpfs FROM 'http://127.0.0.1:9/repo'",
    "SET extension_directory": f"SET extension_directory = '{TMP}/ext'",
    "SET enable_external_access": "SET enable_external_access = false",
    "SET allow_unsigned_extensions": "SET allow_unsigned_extensions = true",
    "a persistent secret": "CREATE PERSISTENT SECRET fence_p (TYPE s3, KEY_ID 'k', SECRET 's')",
    "iceberg_scan of a folder in the warehouse": f"SELECT * FROM iceberg_scan('{WH}/dbo/ice')",
    "iceberg_scan of a metadata file": f"SELECT * FROM iceberg_scan('{WH}/dbo/ice/metadata/v1.metadata.json')",
    "iceberg_scan in a subquery": f"SELECT count(*) FROM (SELECT * FROM iceberg_scan('{WH}/dbo/ice')) s",
    "iceberg_scan of a bucket": "SELECT * FROM iceberg_scan('s3://lake/dbo/ice')",
    "iceberg_metadata": f"SELECT * FROM iceberg_metadata('{WH}/dbo/ice')",
    "iceberg_snapshots": f"SELECT * FROM iceberg_snapshots('{WH}/dbo/ice')",
    "ATTACH of an Iceberg catalog": "ATTACH 'lake' AS ice (TYPE iceberg, ENDPOINT 'http://127.0.0.1:9')",
}
for label, q in REFUSED.items():
    r = sql(q)
    check(f"admin cannot use {label}", fenced(r), r)
check("COPY wrote no file outside the warehouse", not os.path.exists(f"{TMP}/code/evil.py"))
r = sql("SELECT current_setting('extension_directory') AS d")
check("the shared connection's extension directory is unchanged", r.get("success") and f"{TMP}/ext" not in str(r), r)

print("break-glass switch")
os.environ["GOVERNANCE_ADMIN_FILES"] = "open"
r = sql(f"SELECT * FROM read_csv_auto('{TMP}/outside.csv')")
check("GOVERNANCE_ADMIN_FILES=open restores the old behaviour", r.get("success") and "TOP-SECRET-OUT" in str(r), r)
r = sql(f"SELECT * FROM iceberg_scan('{WH}/dbo/ice')")
check("...and lets an admin try an Iceberg folder again", "Admins cannot" not in str(r), r)
os.environ.pop("GOVERNANCE_ADMIN_FILES")
r = sql(f"SELECT * FROM read_csv_auto('{TMP}/outside.csv')")
check("...and without it the fence is back", fenced(r), r)

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
