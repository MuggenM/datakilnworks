#!/usr/bin/env python3
"""SQL of signed-in users no masking or row policy applies to: files of the server are out of reach for everyone, in every place that
runs a user's SQL, and WRITE is needed to change a catalog's tables. Throwaway WAREHOUSE_DIR, in-process API."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="sqlfile_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/private/dbo", ".metadata", "volumes/warehouse/dbo/v", "exports"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
os.environ["PROBE_ENV"] = "TOP-SECRET-ENV"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/people", pa.table({"v": ["PUBLIC"]}))
write_deltalake(f"{WH}/catalogs/private/dbo/t", pa.table({"v": ["PRIVATE"]}))
for name in ("people2", "masked", "filtered"): write_deltalake(f"{WH}/dbo/{name}", pa.table({"v": ["HIDDEN" if name != "people2" else "PUBLIC"], "owner": ["bob"]}))
write_deltalake(f"{WH}/flatmasked", pa.table({"v": ["HIDDEN"]}))
for name in ("a", "ab"): write_deltalake(f"{WH}/catalogs/private/dbo/{name}", pa.table({"v": ["GRANTED" if name == "a" else "PRIVATE"]}))
open(f"{WH}/.metadata/probe.txt", "w").write("TOP-SECRET")
open(f"{TMP}/outside.csv", "w").write("a\nTOP-SECRET\n")
open(f"{WH}/volumes/warehouse/dbo/v/ok.csv", "w").write("a\nVOLUME\n")

from fastapi.testclient import TestClient
from web import auth
import web.app as app_module
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
auth.create_user("alice", "userpass1234", "Alice", role="user"); auth.create_user("paula", "userpass1234", "Paula", role="power_user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, PAULA = (client(n) for n in ("admin", "alice", "paula"))
ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"})
sql = lambda c, q: c.post("/api/sql/execute", json={"query": q}).json()

r = sql(ALICE, "SELECT v FROM people")
check("a normal query works", r.get("success") and "PUBLIC" in str(r), r)
M = f"{WH}/.metadata/probe.txt"
READS = {"metadata": f"SELECT * FROM read_text('{M}')", "a glob": f"SELECT * FROM read_text('{WH}/.meta*/probe.txt')",
         "outside": f"SELECT * FROM read_csv_auto('{TMP}/outside.csv')", "a bare path": f"SELECT * FROM '{TMP}/outside.csv'",
         "the environment": "SELECT content FROM read_text('/proc/self/environ')", "a computed path": f"SELECT * FROM read_text('{WH}/' || '.metadata/probe.txt')",
         "query()": f"SELECT * FROM query('SELECT * FROM read_text(''{M}'')')", "a second statement": f"SELECT 1; SELECT * FROM read_text('{M}')",
         "a private table's files": f"SELECT * FROM delta_scan('{WH}/catalogs/private/dbo/t')"}
for who, c in (("a user", ALICE), ("a power user", PAULA)):
    for label, q in READS.items():
        r = sql(c, q)
        check(f"{who} cannot read {label}", not any(s in str(r.get("rows")) for s in ("TOP-SECRET", "PRIVATE", "PROBE_ENV")) and not r.get("success"), r)
import sqlite3
DB = f"{TMP}/accounts.db"
with sqlite3.connect(DB) as c: c.execute("CREATE TABLE users (v TEXT)"); c.execute("INSERT INTO users VALUES ('TOP-SECRET')")
open(f"{WH}/volumes/warehouse/dbo/v/x.csv", "w").write("a\nVOLUME\n")
os.makedirs(f"{WH}/volumes/private/dbo/v"); open(f"{WH}/volumes/private/dbo/v/p.csv", "w").write("a\nPRIVATE\n")
os.symlink(f"{TMP}/outside.csv", f"{WH}/volumes/warehouse/dbo/v/link.csv")
more = {"a database file (ATTACH)": f"ATTACH '{DB}' AS stolen (TYPE sqlite)", "a database file (function)": f"SELECT * FROM sqlite_scan('{DB}', 'users')",
        "a list of files": f"SELECT * FROM glob('{TMP}/*')", "a file's structure": f"SELECT * FROM sniff_csv('{TMP}/outside.csv')",
        "in a prepared statement": f"PREPARE p AS SELECT * FROM '{TMP}/outside.csv'", "an extension": "INSTALL httpfs", "a loaded extension": "LOAD sqlite",
        "a secret": "CREATE SECRET s (TYPE s3, KEY_ID 'a', SECRET 'b')", "an export of the database": f"EXPORT DATABASE '{TMP}/exported'",
        "in a subquery": f"SELECT (SELECT max(a) FROM read_csv_auto('{TMP}/outside.csv')) AS x",
        "in a lateral join": f"SELECT * FROM (SELECT 1) t, LATERAL (SELECT * FROM read_csv_auto('{TMP}/outside.csv')) u",
        "in an INSERT": f"INSERT INTO people SELECT content FROM read_text('{TMP}/outside.csv')",
        "in a macro": f"CREATE OR REPLACE MACRO mm() AS TABLE SELECT * FROM read_csv_auto('{TMP}/outside.csv')",
        "through a link in a volume": f"SELECT * FROM read_csv_auto('{WH}/volumes/warehouse/dbo/v/link.csv')",
        "another catalog's volume": f"SELECT * FROM read_csv_auto('{WH}/volumes/private/dbo/v/p.csv')",
        "in SQL the checker cannot parse": f"FROM read_text('{TMP}/outside.csv') SELECT COLUMNS(lambda c: c LIKE 'cont%') !!"}
for label, q in more.items():
    r = sql(ALICE, q)
    check(f"a user is refused: {label}", not r.get("success") and r.get("governance_blocked") is True, r)
check("no file was written", not os.path.exists(f"{TMP}/exported"))
for label, q in {"COPY TO elsewhere": f"COPY (SELECT 1) TO '{TMP}/written.csv'", "COPY TO a table's folder": f"COPY (SELECT 1) TO '{WH}/dbo/people/x.parquet'",
                 "COPY TO another catalog's volume": f"COPY (SELECT 1) TO '{WH}/volumes/private/dbo/v/w.csv'"}.items():
    r = sql(ALICE, q)
    check(f"a user cannot write files: {label}", r.get("governance_blocked") is True and not any(os.path.exists(x) for x in (f"{TMP}/written.csv", f"{WH}/dbo/people/x.parquet", f"{WH}/volumes/private/dbo/v/w.csv")), r)
for label, q in {"a volume file": f"SELECT * FROM read_csv_auto('{WH}/volumes/warehouse/dbo/v/x.csv')", "an open table's files": f"SELECT * FROM delta_scan('{WH}/dbo/people')",
                 "generated rows": "SELECT * FROM range(3)", "engine metadata": "SELECT count(*) AS n FROM duckdb_tables()", "values": "SELECT * FROM (VALUES (1), (2)) t(a)",
                 "unnest": "SELECT unnest([1, 2]) AS a", "EXPLAIN": "EXPLAIN SELECT * FROM people", "DESCRIBE": "DESCRIBE people"}.items():
    r = sql(ALICE, q)
    check(f"still works: {label}", r.get("success"), r)

print("a wildcard follows no link")
V2 = f"{WH}/volumes/warehouse/dbo/v2"
os.makedirs(f"{V2}/sub/deep"); os.makedirs(f"{TMP}/outdir")
for f in (f"{V2}/a.csv", f"{V2}/b.csv", f"{V2}/sub/c.csv", f"{V2}/sub/deep/d.csv"): open(f, "w").write("a\nVOLUME\n")
open(f"{TMP}/outdir/o.csv", "w").write("a\nTOP-SECRET\n"); open(f"{WH}/.metadata/m.csv", "w").write("a\nTOP-SECRET\n")
def glob_rows(c, pattern): return sql(c, f"SELECT a FROM read_csv_auto('{V2}/{pattern}')")
for pattern, n in {"*.csv": 2, "[ab].csv": 2, "?.csv": 2, "*/*.csv": 1, "**/*.csv": 4, "s*/d*/d.csv": 1}.items():
    r = glob_rows(ALICE, pattern)
    check(f"without links {pattern} reads {n} file(s)", r.get("success") and str(r.get("rows")).count("VOLUME") == n, r)
LINKS = {"to a file outside": (f"{V2}/planted.csv", f"{TMP}/outdir/o.csv", ("*.csv", "plant*.csv", "**/*.csv", "[p]lanted.csv")),
         "to the metadata": (f"{V2}/planted.csv", f"{WH}/.metadata/m.csv", ("*.csv", "plante?.csv", "**/*.csv")),
         "to a folder outside": (f"{V2}/dir", f"{TMP}/outdir", ("*/o.csv", "d?r/o.csv", "[d]ir/*.csv")),
         "to another catalog's volume": (f"{V2}/dir", f"{WH}/volumes/private/dbo/v", ("*/p.csv", "d*/p.csv")),
         "deeper down": (f"{V2}/sub/deep/planted.csv", f"{TMP}/outdir/o.csv", ("*/*/*.csv", "s*/deep/planted.csv", "**/*.csv"))}
for label, (link, target, patterns) in LINKS.items():
    os.symlink(target, link)
    for pattern in patterns:
        for who, c in (("a user", ALICE), ("a power user", PAULA)):
            r = glob_rows(c, pattern)
            check(f"{who}: {pattern} with a link {label} is refused", r.get("governance_blocked") is True and not any(x in str(r.get("rows")) for x in ("TOP-SECRET", "PRIVATE")), r)
    os.remove(link)
os.symlink(f"{TMP}/outdir/o.csv", f"{V2}/planted.csv")
for label, q in {"in a list": f"SELECT a FROM read_csv_auto(['{V2}/a.csv', '{V2}/p*.csv'])", "as a bare path": f"SELECT a FROM '{V2}/p*.csv'",
                 "as a file:// address": f"SELECT a FROM read_csv_auto('file://{V2}/p*.csv')", "in COPY FROM": f"COPY dbo.people FROM '{V2}/p*.csv'", "with an escape": f"SELECT a FROM read_csv_auto('{V2}/\\\\p*.csv')"}.items():
    r = sql(ALICE, q)
    check(f"the same {label}", r.get("governance_blocked") is True, r)
r = glob_rows(ALICE, "sub/*.csv")
check("a link elsewhere in the volume does not stop another folder's wildcard", r.get("success") and "VOLUME" in str(r.get("rows")), r)
os.remove(f"{V2}/planted.csv")
r = sql(ALICE, f"SELECT v FROM read_parquet('{WH}/dbo/people/*.parquet')")
check("a wildcard over a table's files still works", r.get("success") and "PUBLIC" in str(r.get("rows")), r)

print("the files of a table keep its rules, whatever the path looks like")
from web import groups, table_access
from web.governance import policies, row_filters, tags
groups.grant("table", "private.dbo.a", "user:" + auth.get_user_by_username("alice")["id"], "SELECT", "admin")
tags.create_definition("probe")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="masked", column_name="v", tag_key="probe", tag_value="m")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="flatmasked", column_name="v", tag_key="probe", tag_value="m")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="filtered", tag_key="probe", tag_value="r")
policies.create_policy({"name": "probe mask", "tag_key": "probe", "tag_value": "m", "mask_type": "null"})
row_filters.create_row_policy({"name": "probe rows", "tag_key": "probe", "tag_value": "r", "filter_mode": "owner", "filter_column": "owner"})
import glob as _glob
flat_file = _glob.glob(f"{WH}/flatmasked/*.parquet")[0]
r = sql(ALICE, "SELECT v FROM dbo.masked")
check("by name the mask applies", r.get("success") and "HIDDEN" not in str(r.get("rows")), r)
PATHS = {"the mask: a wildcard in the table's name": f"{WH}/dbo/mask*/*.parquet", "the mask: a wildcard for the table": f"{WH}/dbo/*/*.parquet",
         "the mask: one character": f"{WH}/dbo/maske?/*.parquet", "the mask: **": f"{WH}/dbo/**/*.parquet", "the mask: brackets": f"{WH}/dbo/[m]asked/*.parquet",
         "the row filter": f"{WH}/dbo/filter*/*.parquet", "a granted table's neighbour": f"{WH}/catalogs/private/dbo/a*/*.parquet",
         "a granted table's catalog": f"{WH}/catalogs/private/dbo/*/*.parquet", "a granted table's schema": f"{WH}/catalogs/private/*/a*/*.parquet",
         "a table at the top: its files": f"{WH}/flatmasked/*.parquet", "a table at the top: one file": flat_file}
for label, path in PATHS.items():
    r = sql(ALICE, f"SELECT v FROM read_parquet('{path}')")
    check(f"{label}: nothing hidden comes out", not any(x in str(r.get("rows")) for x in ("HIDDEN", "PRIVATE")), r)
r = sql(ALICE, f"SELECT v FROM read_parquet('{WH}/catalogs/private/dbo/a/*.parquet')")
check("the granted table's own files can be read", r.get("success") and "GRANTED" in str(r.get("rows")), r)
r = sql(ALICE, f"SELECT v FROM read_parquet('{WH}/dbo/people2/*.parquet')")
check("and an open table's", r.get("success") and "PUBLIC" in str(r.get("rows")), r)
os.symlink(f"{WH}/catalogs/private/dbo/ab", f"{WH}/dbo/people2/sub")
for label, path in {"a link in an open table's folder": _glob.glob(f"{WH}/dbo/people2/sub/*.parquet")[0], "with a wildcard": f"{WH}/dbo/people2/sub/*.parquet"}.items():
    r = sql(ALICE, f"SELECT v FROM read_parquet('{path}')")
    check(f"{label} does not open another table", "PRIVATE" not in str(r.get("rows")) and not r.get("success"), r)
os.remove(f"{WH}/dbo/people2/sub")
for pol in policies.list_policies(): policies.delete_policy(pol["id"])
for pol in row_filters.list_row_policies(): row_filters.delete_row_policy(pol["id"])

from web.governance.enforce import resolve_path
from unittest import mock
with mock.patch("web.mounts.load_mounts", return_value=[{"type": "s3", "enabled": True, "catalog_name": "lake", "config": {"bucket": "b"}}]):
    for path, expect in {"s3://b/dbo/t/x.parquet": ("table", ("lake", "dbo", "t")), "s3://b/dbo/t/*.parquet": ("table", ("lake", "dbo", "t")),
                         "s3://b/dbo/t*/x.parquet": ("remote-unknown", None), "s3://b/dbo/*/x.parquet": ("remote-unknown", None),
                         "s3://b/d*/t/x.parquet": ("remote-unknown", None), "s3://b/flat/*.parquet": ("table", ("lake", "dbo", "flat"))}.items():
        i = resolve_path(path, "warehouse")
        check(f"{path} is {expect[0]}", (i.kind, i.identity) == expect, i)

os.makedirs(f"{WH}/.portal/acme/sales")
for path, expect in {"acme/sales/*.parquet": ("table", ("portal", "acme", "sales")), "acme/sal*/x.parquet": ("metadata", None),
                     "acme/*/x.parquet": ("metadata", None), "ac*/sales/x.parquet": ("metadata", None)}.items():
    i = resolve_path(f"{WH}/.portal/{path}", "warehouse")
    check(f"a portal copy: {path} is {expect[0]}", (i.kind, i.identity) == expect, i)

print("catalog rights")
use = lambda c, q, cat: c.post("/api/sql/execute", json={"query": q, "catalog": cat}).json()
r = use(ALICE, "SELECT * FROM dbo.t", "private")
check("choosing a catalog does not open it", "PRIVATE" not in str(r) and not r.get("success"), r)
from web import permissions
permissions.grant_catalog_permission("private", auth.get_user_by_username("alice")["id"], "READ", auth.get_user_by_username("admin"))
r = sql(ALICE, "SELECT * FROM private.dbo.t")
check("READ reads", r.get("success") and "PRIVATE" in str(r.get("rows")), r)
from deltalake import DeltaTable
for q in ("INSERT INTO private.dbo.t VALUES ('x')", "UPDATE private.dbo.t SET v = 'x'", "DELETE FROM private.dbo.t", "DROP TABLE private.dbo.t",
          "CREATE TABLE private.dbo.new AS SELECT 1 AS a", "CREATE SCHEMA private.s2", "USE private; DELETE FROM dbo.t", "ALTER TABLE private.dbo.t RENAME TO u",
          "TRUNCATE private.dbo.t", 'INSERT INTO "private"."dbo"."t" VALUES (1)'):
    r = sql(ALICE, q)
    check(f"READ does not write: {q}", "Access denied" in str(r.get("error")) and DeltaTable(f"{WH}/catalogs/private/dbo/t").version() == 0, r)
r = use(ALICE, "DELETE FROM dbo.t", "private")
check("nor in the chosen catalog", "Access denied" in str(r.get("error")), r)
check("READ may copy into a catalog one can write to", "Access denied" not in str(sql(ALICE, "INSERT INTO warehouse.dbo.people SELECT v FROM private.dbo.t").get("error")))
permissions.revoke_catalog_permission("private", auth.get_user_by_username("alice")["id"], auth.get_user_by_username("admin"))

print("jobs run with their owner's rights, and no more")
from web import workflow
from web.governance import gateway
import duckrun
conn = duckrun.connect(WH, read_only=False)
open(f"{TMP}/q'.csv", "w").write("a\nTOP-SECRET\n")
def task(kind, owner="alice", **params):
    return workflow.execute_task({"id": "t", "name": "t", "type": kind, "parameters": params}, conn, gateway.principal_for_username(owner))
app_module.sync_catalogs_with_duckrun(conn)
for label, r in {"SQL on a private catalog": task("sql", query="CREATE OR REPLACE TABLE stolen AS SELECT * FROM private.dbo.t"),
                 "an ingest of a server file": task("ingest", source_file=f"{TMP}/outside.csv", target_table="dbo.stolen2"),
                 "an ingest with a quote in the name": task("ingest", source_file=f"{TMP}/q'.csv", target_table="dbo.stolen3"),
                 "an ingest into a private catalog": task("ingest", source_file=f"{WH}/volumes/warehouse/dbo/v/x.csv", target_table="private.dbo.n"),
                 "an ingest with SQL as its target": task("ingest", source_file=f"{WH}/volumes/warehouse/dbo/v/x.csv", target_table="dbo.x AS SELECT 1; --"),
                 "optimizing a private table": task("optimize", target_table="catalogs.private/dbo/t"),
                 "optimizing a folder elsewhere": task("optimize", target_table=f"{WH}/catalogs/private/dbo/t"),
                 "optimizing with ..": task("optimize", target_table="dbo.../catalogs/private/dbo/t"),
                 "someone else's notebook": task("notebook", notebook_path="Users/admin/x.ipynb"),
                 "a notebook by server path": task("notebook", notebook_path=f"{TMP}/outside.csv"),
                 "dbt": task("dbt"), "no active account": task("sql", owner="nobody", query="SELECT * FROM people")}.items():
    check(f"refused: {label}", r["status"] == "FAILED" and any(x in r["output"] for x in ("denied", "not allowed", "Blocked", "Invalid", "admins and power users", "no active")), r["output"])
check("no table came out of it", not any(os.path.exists(f"{WH}/dbo/{n}") for n in ("stolen", "stolen2", "stolen3")))
for label, r in {"SQL on an open table": task("sql", query="SELECT * FROM people"),
                 "an ingest from a volume": task("ingest", source_file=f"{WH}/volumes/warehouse/dbo/v/x.csv", target_table="dbo.loaded"),
                 "optimizing an open table": task("optimize", target_table="dbo.people"),
                 "a system job": task("sql", owner="system", query="SELECT * FROM people")}.items():
    check(f"works: {label}", r["status"] == "SUCCESS", r["output"])
print(f"\n{'ALL PASS' if not FAIL else 'FAILED: ' + '; '.join(FAIL)}")
os._exit(1 if FAIL else 0)
