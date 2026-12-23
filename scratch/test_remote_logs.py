#!/usr/bin/env python3
"""A Delta table in an S3 bucket names only files of its own table, whoever writes the bucket: by path, by name through a mount, in the
table details and previews (web/remote_logs.py). Throwaway WAREHOUSE_DIR, in-process API, throwaway Garage:
  CI_SERVICES=s3 ci/run_test.sh remote_logs"""
import binascii, glob as G, io, json, os, shutil, struct, sys, tempfile, time, uuid
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import _services  # noqa: E402
EP, KEY, SECRET = os.environ.get("TEST_S3_ENDPOINT", ""), os.environ.get("TEST_S3_ACCESS_KEY", ""), os.environ.get("TEST_S3_SECRET_KEY", "")
if not _services.require_or_skip("S3 (Garage)", *_services.host_port(EP, 9000)): sys.exit(0)
TMP = tempfile.mkdtemp(prefix="rlogs_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/private/dbo", ".metadata", "volumes/warehouse/dbo/v", "exports"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "GOVERNANCE_ADMIN_FILES", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import boto3
import pyarrow as pa
import pyarrow.parquet as pq
from botocore.client import Config
from deltalake import DeltaTable, write_deltalake

RUN = uuid.uuid4().hex[:8]
LAKE, OTHER = f"lake-{RUN}", f"other-{RUN}"
s3 = boto3.client("s3", endpoint_url="http://" + EP, aws_access_key_id=KEY, aws_secret_access_key=SECRET, region_name="garage",
                  config=Config(s3={"addressing_style": "path"}))
for b in (LAKE, OTHER): s3.create_bucket(Bucket=b)
SO = {"AWS_ENDPOINT_URL": "http://" + EP, "AWS_ACCESS_KEY_ID": KEY, "AWS_SECRET_ACCESS_KEY": SECRET, "AWS_REGION": "garage",
      "AWS_ALLOW_HTTP": "true", "AWS_S3_ALLOW_UNSAFE_RENAME": "true"}
write_deltalake(f"{WH}/catalogs/private/dbo/t", pa.table({"v": ["PRIVATE"], "n": [9]}))
PRIV = G.glob(f"{WH}/catalogs/private/dbo/t/*.parquet")[0]
s3.upload_file(PRIV, OTHER, "o.parquet")
LOG0 = "_delta_log/00000000000000000000.json"


def put(key, body): s3.put_object(Bucket=LAKE, Key=key, Body=body)


def craft(name, addpath=None, **extra):
    """A one-file Delta table dbo/<name> in the bucket whose log names `addpath` (None: its own file)."""
    tmp = tempfile.mkdtemp(dir=TMP)
    write_deltalake(tmp, pa.table({"v": ["OWN", "OWN2"], "n": [1, 2]}))
    own, out = os.path.basename(G.glob(f"{tmp}/*.parquet")[0]), []
    s3.upload_file(f"{tmp}/{own}", LAKE, f"dbo/{name}/{own}")
    for line in open(f"{tmp}/{LOG0}"):
        a = json.loads(line)
        if "add" in a:
            a["add"].update(path=addpath or own, **extra)
            if addpath: a["add"]["size"] = os.path.getsize(PRIV)
            a["add"].pop("stats", None)
        if "protocol" in a and extra: a["protocol"] = {"minReaderVersion": 3, "minWriterVersion": 7, "readerFeatures": ["deletionVectors"], "writerFeatures": ["deletionVectors"]}
        out.append(json.dumps(a))
    put(f"dbo/{name}/{LOG0}", "\n".join(out) + "\n")
    return own


BAD = {"file": "file://" + PRIV, "abs": PRIV, "dots": "../../.." + PRIV, "enc": "%2e%2e/%2e%2e" + PRIV, "bucket2": f"s3://{OTHER}/o.parquet"}
for name, p in BAD.items(): craft(f"bad_{name}", p)
GOOD = f"s3://{LAKE}/dbo/good"
for i in range(2): write_deltalake(GOOD, pa.table({"p": ["a b", "c/d"], "v": [i, i + 10]}), partition_by=["p"], mode="append", storage_options=SO)
DeltaTable(GOOD, storage_options=SO).create_checkpoint()
write_deltalake(GOOD, pa.table({"p": ["a b"], "v": [99]}), mode="append", storage_options=SO)
write_deltalake(f"s3://{LAKE}/dbo/changes", pa.table({"v": [1]}), storage_options=SO)
# a hostile checkpoint: the commits before it are gone
write_deltalake(f"{TMP}/cp", pa.table({"v": ["OWN"], "n": [1]})); DeltaTable(f"{TMP}/cp").create_checkpoint()
cp = pq.read_table(f"{TMP}/cp/_delta_log/00000000000000000000.checkpoint.parquet").to_pylist()
t = pq.read_table(f"{TMP}/cp/_delta_log/00000000000000000000.checkpoint.parquet")
for r in cp:
    if r.get("add"): r["add"]["path"] = "file://" + PRIV; r["add"]["size"] = os.path.getsize(PRIV)
buf = io.BytesIO(); pq.write_table(pa.Table.from_pylist(cp, schema=t.schema), buf)
put("dbo/bad_checkpoint/_delta_log/00000000000000000000.checkpoint.parquet", buf.getvalue())
put("dbo/bad_checkpoint/_delta_log/00000000000000000001.json", '{"commitInfo":{"timestamp":1,"operation":"WRITE"}}\n')
# a deletion vector in a file of its own: row 0 of the file is deleted
Z85 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ.-:+=^!/*?&<>()[]{}@%$#"
def z85(b): return "".join(Z85[(n // 85 ** i) % 85] for n in struct.unpack(f">{len(b) // 4}I", b) for i in (4, 3, 2, 1, 0))
u = uuid.uuid4()
bitmap = struct.pack("<iqi", 1681511377, 1, 0) + struct.pack("<IIHHIH", 12346, 1, 0, 0, 16, 0)
put(f"dbo/vectors/deletion_vector_{u}.bin", b"\x01" + struct.pack(">i", len(bitmap)) + bitmap + struct.pack(">I", binascii.crc32(bitmap)))
craft("vectors", None, deletionVector={"storageType": "u", "pathOrInlineDv": z85(u.bytes), "offset": 1, "sizeInBytes": len(bitmap), "cardinality": 1})
craft("bad_vector", None, deletionVector={"storageType": "p", "pathOrInlineDv": "file://" + PRIV, "offset": 1, "sizeInBytes": 10, "cardinality": 1})
# object names that would end a string or an identifier in the mount's own statements
EVIL = "x'); CREATE TABLE memory.main.injected AS SELECT 1; --"
for key in (f"dbo/{EVIL}/{LOG0}", f'dbo/"; CREATE TABLE memory.main.injected AS SELECT 1; --/{LOG0}'):
    put(key, s3.get_object(Bucket=LAKE, Key=f"dbo/vectors/{LOG0}")["Body"].read())
s3.upload_file(PRIV, LAKE, f"{EVIL}.parquet")
craft("x"); s3.upload_file(PRIV, LAKE, "x")                  # the first half of such a name has to exist, or its statement stops there

from fastapi.testclient import TestClient
from web import auth, mounts
import web.app as app_module
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
mounts.save_mounts([{"id": "lake", "name": "lake", "type": "s3", "catalog_name": "lake", "enabled": True, "read_only": False, "owner": "admin",
                     "config": {"bucket": LAKE, "endpoint": "http://" + EP, "key_id": KEY, "secret": SECRET, "region": "garage", "url_style": "path"}}])
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
auth.create_user("alice", "userpass1234", "Alice", role="user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
from web.permissions import grant_catalog_permission
grant_catalog_permission("lake", auth.get_user_by_username("alice")["id"], "READ", auth.get_user_by_username("admin"))
ADMIN, ALICE = client("admin"), client("alice")
sql = lambda c, q: c.post("/api/sql/execute", json={"query": q}).json()
vals = lambda r: sorted(str(x.get("v")) for x in r.get("rows") or [])
leaks = lambda r: "PRIVATE" in str(r)

print("a log that names other files")
for who, c in (("admin", ADMIN), ("a user", ALICE)):
    for name in [f"bad_{n}" for n in BAD] + ["bad_checkpoint", "bad_vector"]:
        r = sql(c, f"SELECT v FROM delta_scan('s3://{LAKE}/dbo/{name}')")
        check(f"{who}, by path: {name} is refused", not leaks(r) and "Delta log" in str(r.get("error")), r)
        r = sql(c, f"SELECT v FROM lake.dbo.{name}")
        check(f"{who}, by name: {name} is refused", not leaks(r) and not r.get("success") and "Delta log" in str(r.get("error")), r)
for url in ("/api/table/dbo/{t}/preview?catalog=lake", "/api/table/dbo/{t}?catalog=lake"):
    res = ADMIN.get(url.format(t="bad_file"))
    check(f"route {url.split('?')[0]}", not leaks(res.text) and "Delta log" in res.text, res.text)
conn = app_module.get_duckrun_conn().con
check("no view of the studio reads a bucket's log in place",
      not conn.execute("SELECT count(*) FROM duckdb_views() WHERE sql ILIKE '%delta_scan(''s3:%'").fetchall()[0][0],
      conn.execute("SELECT sql FROM duckdb_views() WHERE sql ILIKE '%delta_scan(''s3:%'").fetchall())
app_module.get_duckrun_conn().refresh()
check("...also after duckrun registered its tables again",
      not conn.execute("SELECT count(*) FROM duckdb_views() WHERE sql ILIKE '%delta_scan(''s3:%'").fetchall()[0][0])
check("names of objects never run as SQL", not conn.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'injected'").fetchall()[0][0])
r = sql(ADMIN, f"ATTACH 's3://{LAKE}/dbo/bad_file' AS h (TYPE delta)")
check("ATTACH of a Delta table is refused (its log would be read unchecked)", not r.get("success"), r)
r = sql(ADMIN, f"ATTACH 'delta:s3://{LAKE}/dbo/bad_file' AS h")
check("...also by its prefix", not r.get("success"), r)
r = sql(ALICE, f"SELECT * FROM iceberg_scan('s3://{LAKE}/dbo/good')")
check("iceberg_scan in a bucket is for admins", r.get("governance_blocked") is True, r)

print("ordinary tables")
want = sorted(["0", "10", "1", "11", "99"])
for who, c in (("admin", ADMIN), ("a user", ALICE)):
    r = sql(c, f"SELECT v FROM delta_scan('{GOOD}')"); check(f"{who}: by path, partitions and a checkpoint", vals(r) == want, r)
    r = sql(c, "SELECT v FROM lake.dbo.good"); check(f"{who}: by name", vals(r) == want, r)
r = sql(ADMIN, f"SELECT v FROM delta_scan('{GOOD}') WHERE p = 'c/d'"); check("a partition filter", vals(r) == ["10", "11"], r)
r = sql(ADMIN, f"SELECT v FROM delta_scan('{GOOD}', version => 0)"); check("an older version", vals(r) == ["0", "10"], r)
r = sql(ADMIN, f"SELECT v FROM delta_scan('s3://{LAKE}/dbo/vectors')"); check("a deletion vector applies", vals(r) == ["OWN2"], r)
r = sql(ADMIN, "SELECT v FROM lake.dbo.vectors"); check("...by name", vals(r) == ["OWN2"], r)
r = ADMIN.get("/api/table/dbo/good?catalog=lake"); check("table details", r.status_code == 200 and "row_count" in r.text, r.text)
write_deltalake(f"s3://{LAKE}/dbo/changes", pa.table({"v": [2]}), mode="append", storage_options=SO)
r = sql(ADMIN, "SELECT v FROM lake.dbo.changes"); check("a new commit shows at once, by name", vals(r) == ["1", "2"], r)
r = sql(ADMIN, f"SELECT v FROM delta_scan('s3://{LAKE}/dbo/changes')"); check("...by path", vals(r) == ["1", "2"], r)
for o in s3.list_objects_v2(Bucket=LAKE, Prefix="dbo/changes/")["Contents"]: s3.delete_object(Bucket=LAKE, Key=o["Key"])
write_deltalake(f"s3://{LAKE}/dbo/changes", pa.table({"v": [3]}), storage_options=SO)
r = sql(ADMIN, "SELECT v FROM lake.dbo.changes"); check("a table made again", vals(r) == ["3"], r)
craft("changes", "file://" + PRIV); s3.delete_object(Bucket=LAKE, Key="dbo/changes/_delta_log/00000000000000000001.json")
r = sql(ADMIN, "SELECT v FROM lake.dbo.changes"); check("a good table turned bad is refused", not r.get("success") and "Delta log" in str(r.get("error")), r)
r = sql(ADMIN, "SELECT nope FROM lake.dbo.good"); check("an error shows no internal path", "remote_logs" not in str(r), r)
r = sql(ADMIN, f"SELECT nope FROM delta_scan('{GOOD}')"); check("...by path", "remote_logs" not in str(r), r)

print("masks still apply")
from web.governance import policies, tags
tags.set_tag(catalog="lake", schema_name="dbo", table_name="good", column_name="p", tag_key="pii", tag_value="email")
policies.create_policy({"name": "m", "tag_key": "pii", "tag_value": "email", "mask_type": "null", "except_roles": ["admin"]})
for label, q in {"by name": "SELECT p, v FROM lake.dbo.good", "by path": f"SELECT p, v FROM delta_scan('{GOOD}')"}.items():
    r = sql(ALICE, q); check(f"{label}: masked for a user", vals(r) == want and not any(x["p"] for x in r["rows"]), r)
    r = sql(ADMIN, q); check(f"{label}: not for the admin", vals(r) == want and all(x["p"] for x in r["rows"]), r)
r = sql(ALICE, "SELECT v FROM lake.dbo.bad_file"); check("a bad log is refused here too", not leaks(r) and not r.get("success"), r)

print("time travel on a table in a bucket")
auth.create_user("bob", "userpass1234", "Bob", role="user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
BOB = client("bob")
r = sql(ADMIN, "SELECT v FROM lake.dbo.good VERSION AS OF 0"); check("VERSION AS OF on a bucket table", vals(r) == ["0", "10"], r)
r = sql(ADMIN, "SELECT v FROM lake.dbo.good AT (VERSION => 1)"); check("AT (VERSION => 1), after the checkpoint", vals(r) == sorted(["0", "10", "1", "11"]), r)
r = sql(ADMIN, "SELECT v FROM lake.dbo.good TIMESTAMP AS OF now()"); check("TIMESTAMP AS OF now() = the latest", vals(r) == want, r)
r = sql(ALICE, "SELECT p, v FROM lake.dbo.good VERSION AS OF 0")
check("today's mask applies to an old version", vals(r) == ["0", "10"] and not any(x["p"] for x in r["rows"]), r)
r = sql(ADMIN, "SELECT p, v FROM lake.dbo.good VERSION AS OF 0"); check("...not for the admin", all(x["p"] for x in r.get("rows") or [{}]), r)
r = sql(BOB, "SELECT v FROM lake.dbo.good VERSION AS OF 0"); check("no right on the catalog: refused", not r.get("success") and not r.get("rows"), r)
r = sql(ADMIN, "SELECT v FROM lake.dbo.good VERSION AS OF 9")
check("a missing version says which exist", not r.get("success") and "versions 0 to 2" in str(r.get("error")) and r.get("governance_blocked") is False, r)
check("...without an internal path", "remote_logs" not in str(r) and ".metadata" not in str(r), r)
r = sql(ADMIN, "SELECT v, _change_type FROM table_changes('lake.dbo.good', 2)")
check("table_changes on a bucket table", [(x["v"], x["_change_type"]) for x in r.get("rows") or []] == [(99, "insert")], r)
r = sql(ADMIN, "SELECT v FROM lake.dbo.bad_file VERSION AS OF 0")
check("a bad log is refused for an old version too", not leaks(r) and not r.get("success"), r)
from web.governance.policies import Principal
from web.governance import enforce
for label, who in (("the system principal (no rewrite)", Principal.system() if hasattr(Principal, "system") else None),):
    if who is None: continue
    res = enforce.govern("SELECT v FROM lake.dbo.good VERSION AS OF 0", who, app_module.get_duckrun_conn().con.cursor(), default_catalog="warehouse")
    check(f"{label}: the expanded scan names the checked copy, never the bucket", "s3://" not in res.sql and "remote_logs" in res.sql, res.sql)
os.environ["GOVERNANCE_ENFORCEMENT"] = "off"
try:
    r = sql(ADMIN, "SELECT v FROM lake.dbo.good VERSION AS OF 0"); check("governance off: still the checked copy, same rows", vals(r) == ["0", "10"], r)
    res = enforce.govern("SELECT v FROM lake.dbo.good VERSION AS OF 0", Principal.from_user(auth.get_user_by_username("admin")),
                         app_module.get_duckrun_conn().con.cursor(), default_catalog="warehouse")
    check("governance off: the expanded scan never names the bucket", "s3://" not in res.sql, res.sql)
finally:
    os.environ.pop("GOVERNANCE_ENFORCEMENT", None)

r = sql(ADMIN, "RESTORE TABLE lake.dbo.good TO VERSION AS OF 0")
check("RESTORE ... TO VERSION AS OF on a bucket table", r.get("success") and vals(sql(ADMIN, "SELECT v FROM lake.dbo.good")) == ["0", "10"], r)
import datetime
t1 = next(h["timestamp"] for h in DeltaTable(GOOD, storage_options=SO).history() if h.get("version") == 1)
at1 = datetime.datetime.fromtimestamp(t1 / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
r = sql(ADMIN, f"RESTORE TABLE lake.dbo.good TO TIMESTAMP AS OF '{at1}'")
check("RESTORE ... TO TIMESTAMP AS OF on a bucket table (version 1's commit time)",
      r.get("success") and vals(sql(ADMIN, "SELECT v FROM lake.dbo.good")) == sorted(["0", "10", "1", "11"]), r)
r = sql(ADMIN, "RESTORE TABLE lake.dbo.good TO TIMESTAMP AS OF '2000-01-01'")
check("...a time before the first version is a plain error without an internal path",
      not r.get("success") and "before the first version" in str(r.get("error")) and "/workspace" not in str(r), r)
r = sql(ALICE, "RESTORE TABLE lake.dbo.good TO VERSION AS OF 1"); check("...refused without write access", not r.get("success"), r)

print("the notebook door: read-only SQL with a notebook's token (POST /api/kernel/sql)")
import pyarrow as pa_ipc
from web import kernel_api_token
def ksql(name, q, token=None):
    tok = token if token is not None else kernel_api_token.mint(name)
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    return c.post("/api/kernel/sql", json={"sql": q}, headers={"Authorization": f"Bearer {tok}"})
def krows(r):
    return pa_ipc.ipc.open_stream(r.content).read_all().to_pylist() if r.status_code == 200 else []
r = ksql("admin", "SELECT v FROM lake.dbo.good VERSION AS OF 0")
check("an old version of a bucket table, with a notebook's token", sorted(str(x["v"]) for x in krows(r)) == ["0", "10"], (r.status_code, r.text[:200]))
r = ksql("admin", "SELECT v FROM lake.dbo.good")
check("the latest version too", r.status_code == 200 and len(krows(r)) >= 2, (r.status_code, r.text[:200]))
r = ksql("alice", "SELECT p, v FROM lake.dbo.good VERSION AS OF 0")
check("masked as for that user", r.status_code == 200 and krows(r) and not any(x["p"] for x in krows(r)), (r.status_code, r.text[:200]))
r = ksql("bob", "SELECT v FROM lake.dbo.good")
check("no right on the catalog: refused", r.status_code in (403, 400) and not krows(r), (r.status_code, r.text[:200]))
for q in ("INSERT INTO lake.dbo.good SELECT 'a b', 5", "DROP TABLE lake.dbo.good", "CREATE TABLE lake.dbo.x AS SELECT 1 AS a",
          "SELECT 1; DROP TABLE lake.dbo.good", "SET threads = 1"):
    r = ksql("admin", q)
    check(f"read only: {q[:40]} is refused", r.status_code == 400 and "read" in r.text.lower(), (r.status_code, r.text[:200]))
check("...and the table is still there", vals(sql(ADMIN, "SELECT v FROM lake.dbo.good")) != [])

print("data quality: freshness by commit time on a table in a bucket")
from web import quality  # noqa: E402
quality.init_quality_db()
_qadmin = auth.get_user_by_username("admin")
quality.add_rule("lake.dbo.good", {"kind": "freshness", "params": {"max_hours": 24}}, _qadmin)
_qres = quality.run_table("lake.dbo.good", _qadmin, "test")["results"][0]
check("freshness by commit time on a bucket table: PASS, below an hour",
      _qres["status"] == "PASS" and _qres["value"] is not None and _qres["value"] < 1, _qres)
r = ksql("admin", "SELECT v FROM lake.dbo.good", token="not-a-token")
check("a bad token is refused", r.status_code == 401, (r.status_code, r.text[:200]))
c = TestClient(app_module.app, client=("203.0.113.7", 50000))
r = c.post("/api/sql/execute", json={"query": "SELECT 1"}, headers={"Authorization": "Bearer " + kernel_api_token.mint("admin")})
check("the token still reaches no other SQL route", r.status_code == 401, (r.status_code, r.text[:200]))

print("a view over a local table")
from web.governance import enforce
shutil.copytree(f"{WH}/catalogs/private/dbo/t", f"{WH}/dbo/later")
app_module.get_duckrun_conn().refresh()
r = sql(ADMIN, "CREATE VIEW dbo.over_later AS SELECT * FROM dbo.later"); made = r.get("success")
log = f"{WH}/dbo/later/{LOG0}"
txt = [json.loads(x) for x in open(log)]
for a in txt:
    if "add" in a: a["add"]["path"] = PRIV
open(log, "w").write("\n".join(json.dumps(a) for a in txt))
r = sql(ADMIN, "SELECT * FROM dbo.over_later")
check("a view is checked through to its tables", not made or (not leaks(r) and not r.get("success")), r)

for b in (LAKE, OTHER):
    while (objs := s3.list_objects_v2(Bucket=b).get("Contents")):
        for o in objs: s3.delete_object(Bucket=b, Key=o["Key"])
    s3.delete_bucket(Bucket=b)
shutil.rmtree(TMP, ignore_errors=True)
print("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}", flush=True)
os._exit(1 if FAIL else 0)
