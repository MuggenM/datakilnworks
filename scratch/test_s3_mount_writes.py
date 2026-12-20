"""CREATE TABLE / INSERT in a writable S3 mount through the SQL editor, also after the catalogs were synchronised again (every listing does
that): the sync dropped the mount from duckrun's catalogs as a "deleted catalog", and the editor answered "unknown catalog" (hand test N30).
Throwaway WAREHOUSE_DIR, in-process API, throwaway Garage: CI_SERVICES=s3 ci/run_test.sh s3_mount_writes"""
import os, sys, tempfile, uuid
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import _services  # noqa: E402
EP, KEY, SECRET = os.environ.get("TEST_S3_ENDPOINT", ""), os.environ.get("TEST_S3_ACCESS_KEY", ""), os.environ.get("TEST_S3_SECRET_KEY", "")
if not _services.require_or_skip("S3 (Garage)", *_services.host_port(EP, 9000)): sys.exit(0)
TMP = tempfile.mkdtemp(prefix="s3mw_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/gone/dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "GOVERNANCE_ADMIN_FILES", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import boto3  # noqa: E402
from botocore.client import Config  # noqa: E402

FAIL = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f" -> {str(detail)[:400]}"))
    if not ok:
        FAIL.append(name)


RUN = uuid.uuid4().hex[:8]
RW, RO = f"rw-{RUN}", f"ro-{RUN}"
s3 = boto3.client("s3", endpoint_url="http://" + EP, aws_access_key_id=KEY, aws_secret_access_key=SECRET, region_name="garage",
                  config=Config(s3={"addressing_style": "path"}))
for b in (RW, RO):
    s3.create_bucket(Bucket=b)

from web import auth, mounts, warehouses  # noqa: E402
cfg = lambda b: {"endpoint": EP, "bucket": b, "key_id": KEY, "secret": SECRET, "region": "garage", "url_style": "path", "use_ssl": False}
mounts.save_mounts([
    {"id": "m_rw", "name": "rw", "type": "s3", "catalog_name": "lake", "enabled": True, "read_only": False, "owner": "admin", "config": cfg(RW)},
    {"id": "m_ro", "name": "ro", "type": "s3", "catalog_name": "landing", "enabled": True, "read_only": True, "owner": "admin", "config": cfg(RO)},
])
cats = warehouses.load_catalogs()
warehouses.save_catalogs(cats + [{"id": "gone", "name": "Gone", "path": os.path.join(WH, "catalogs", "gone"), "read_only": False}])

from fastapi.testclient import TestClient  # noqa: E402
import web.app as app_mod  # noqa: E402
client = TestClient(app_mod.app)
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
H = {"Authorization": "Bearer " + auth.create_access_token(auth.get_user_by_username("admin"))}


def sql(q):
    r = client.post("/api/sql/execute", json={"query": q, "catalog": "warehouse"}, headers=H)
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    return r.status_code, j


conn = app_mod.get_duckrun_conn()
print("the catalogs are synchronised again, as every listing does")
for _ in range(3):
    warehouses.sync_catalogs_with_duckrun(conn)
check("the writable mount stays one of duckrun's catalogs", "lake" in getattr(conn, "_catalogs", {}), list(getattr(conn, "_catalogs", {})))

print("writing through the SQL editor")
st, j = sql("CREATE TABLE lake.dbo.rustfs_test AS SELECT range AS n FROM range(10)")
check("CREATE TABLE in the writable mount works", st == 200 and j.get("success"), j.get("error") or j)
st, j = sql("SELECT count(*) AS c FROM lake.dbo.rustfs_test")
check("it reads back 10 rows", st == 200 and j.get("success") and (j.get("rows") or [{}])[0].get("c") == 10, j)
keys = [o["Key"] for o in s3.list_objects_v2(Bucket=RW).get("Contents", [])]
check("the Delta table is in the bucket", any(k.startswith("dbo/rustfs_test/_delta_log/") for k in keys), keys[:5])
warehouses.sync_catalogs_with_duckrun(conn)
st, j = sql("INSERT INTO lake.dbo.rustfs_test SELECT 99")
check("an INSERT after another sync works too", st == 200 and j.get("success"), j.get("error") or j)
st, j = sql("CREATE TABLE landing.dbo.nope AS SELECT 1 AS x")
check("the read-only mount refuses a CREATE", not j.get("success") and not s3.list_objects_v2(Bucket=RO).get("Contents"), j)

print("a mount's views stay in its own catalog")
import io, pyarrow as pa, pyarrow.parquet as pq  # noqa: E402
buf = io.BytesIO(); pq.write_table(pa.table({"k": [1, 2]}), buf)
s3.put_object(Bucket=RW, Key="loose_file.parquet", Body=buf.getvalue())
mount_rw = [m for m in mounts.load_mounts() if m["id"] == "m_rw"][0]
check("the mount's views are registered again", mounts.attach_mount_to_duckdb(conn, mount_rw, force_reconnect=True))
leaked = conn.con.execute("SELECT schema_name, view_name FROM duckdb_views() WHERE database_name = 'warehouse' AND view_name LIKE 'lake%'").fetchall()
check("no shortcut view of the mount in the default catalog (warehouse.dbo.lake_<table> was open to every user's listings, the mount was not)",
      not leaked, leaked)
st, j = sql("SELECT count(*) AS c FROM lake.dbo.rustfs_test")
check("the mount's own table still reads", st == 200 and j.get("success") and (j.get("rows") or [{}])[0].get("c") == 11, j)

print("a catalog that was really deleted still goes")
check("the extra warehouse catalog was attached", "gone" in conn._catalogs, list(conn._catalogs))
warehouses.save_catalogs([c for c in warehouses.load_catalogs() if c["id"] != "gone"])
warehouses.sync_catalogs_with_duckrun(conn)
check("a deleted warehouse catalog is detached", "gone" not in conn._catalogs, list(conn._catalogs))
check("the mounts stay", {"lake", "landing"} <= set(conn._catalogs), list(conn._catalogs))

print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
os._exit(1 if FAIL else 0)
