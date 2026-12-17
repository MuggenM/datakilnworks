#!/usr/bin/env python3
"""What SQL reads and writes by path is what was checked: a file or folder swapped for a link between the check and DuckDB's own open is
not followed, and a Delta table's log cannot name files outside the table (web/scan_pins.py). Throwaway WAREHOUSE_DIR, in-process API."""
import glob as G, itertools, json, os, shutil, sys, tempfile, threading, time
TMP = tempfile.mkdtemp(prefix="pins_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/private/dbo", ".metadata", "volumes/warehouse/dbo/v", "exports"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "GOVERNANCE_ADMIN_FILES", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
import pyarrow.parquet as pq
from deltalake import DeltaTable, write_deltalake
OPEN, VOL, PRIV_T = f"{WH}/dbo/people", f"{WH}/volumes/warehouse/dbo/v", f"{WH}/catalogs/private/dbo/t"
write_deltalake(OPEN, pa.table({"v": ["PUBLIC"], "n": [1]}))
write_deltalake(OPEN, pa.table({"v": ["SECOND"], "n": [2]}), mode="append")
write_deltalake(PRIV_T, pa.table({"v": ["PRIVATE"], "n": [9]}))
PRIV = G.glob(f"{PRIV_T}/*.parquet")[0]
open(f"{TMP}/outside.csv", "w").write("a\nTOP-SECRET\n")


def craft(root, addpath, **extra):
    """A one-file Delta table whose log names `addpath`."""
    shutil.rmtree(root, ignore_errors=True)
    write_deltalake(root, pa.table({"v": ["OWN"], "n": [1]}))
    log, out = f"{root}/_delta_log/00000000000000000000.json", []
    for line in open(log):
        a = json.loads(line)
        if "add" in a:
            a["add"].update(path=addpath, size=os.path.getsize(PRIV), **extra); a["add"].pop("stats", None)
        out.append(json.dumps(a))
    open(log, "w").write("\n".join(out) + "\n")
    for f in G.glob(f"{root}/*.parquet"): os.remove(f)


# tables read by name are attached at start, so they are made first
craft(f"{WH}/dbo/n_abs", PRIV)
craft(f"{WH}/dbo/n_rel", os.path.relpath(PRIV, f"{WH}/dbo/n_rel"))
craft(f"{WH}/dbo/n_link", "part.parquet"); os.symlink(PRIV, f"{WH}/dbo/n_link/part.parquet")
os.symlink(PRIV_T, f"{WH}/dbo/n_dir")

from fastapi.testclient import TestClient
from web import auth
import web.app as app_module
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
auth.create_user("alice", "userpass1234", "Alice", role="user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE = client("admin"), client("alice")
ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"})
sql = lambda c, q: c.post("/api/sql/execute", json={"query": q}).json()
SECRETS = ("PRIVATE", "TOP-SECRET")
leaks = lambda r: any(x in str(r.get("rows")) for x in SECRETS)

print("a Delta log names only files of its own table")
for label, p in {"an absolute path": PRIV, "a file:// address": "file://" + PRIV, "a way up": None, "an encoded way up": "enc", "an encoded slash": PRIV.replace("/", "%2F"),
                 "a backslash": "\\" + PRIV.replace("/", "\\"), "a tab in the way up": "tab"}.items():
    root = f"{VOL}/crafted"
    rel = os.path.relpath(PRIV, root)
    craft(root, {None: rel, "enc": rel.replace("..", "%2e%2e"), "tab": rel.replace("..", ".\t.")}.get(p, p))
    r = sql(ALICE, f"SELECT v FROM delta_scan('{root}')")
    check(f"delta_scan: {label} is refused", not leaks(r) and r.get("governance_blocked") is True, r)
craft(f"{VOL}/crafted", "part.parquet", deletionVector={"storageType": "p", "pathOrInlineDv": "file://" + PRIV, "offset": 1, "sizeInBytes": 10, "cardinality": 1})
r = sql(ALICE, f"SELECT v FROM delta_scan('{VOL}/crafted')")
check("delta_scan: a deletion vector elsewhere is refused", r.get("governance_blocked") is True, r)
craft(f"{VOL}/crafted", "part.parquet"); os.symlink(PRIV, f"{VOL}/crafted/part.parquet")
r = sql(ALICE, f"SELECT v FROM delta_scan('{VOL}/crafted')")
check("delta_scan: a data file that is a link is refused", not leaks(r) and r.get("governance_blocked") is True, r)
shutil.rmtree(f"{VOL}/crafted"); os.makedirs(f"{VOL}/crafted"); os.symlink(f"{PRIV_T}/_delta_log", f"{VOL}/crafted/_delta_log"); shutil.copy(PRIV, f"{VOL}/crafted/")
r = sql(ALICE, f"SELECT v FROM delta_scan('{VOL}/crafted')")
check("delta_scan: a log that is a link is refused", not leaks(r) and r.get("governance_blocked") is True, r)
shutil.rmtree(f"{VOL}/crafted")
# the same in a checkpoint, which replaces the commits before it
root = f"{VOL}/cp"
write_deltalake(root, pa.table({"v": ["OWN"], "n": [1]})); DeltaTable(root).create_checkpoint()
cp = G.glob(f"{root}/_delta_log/*.checkpoint.parquet")[0]
r = sql(ALICE, f"SELECT v FROM delta_scan('{root}')")
check("a table with a checkpoint can be read", r.get("success") and "OWN" in str(r["rows"]), r)
t = pq.read_table(cp); rows = t.to_pylist()
for row in rows:
    if row.get("add"): row["add"]["path"] = PRIV
pq.write_table(pa.Table.from_pylist(rows, schema=t.schema), cp)
r = sql(ALICE, f"SELECT v FROM delta_scan('{root}')")
check("a checkpoint naming another table's file is refused", not leaks(r) and r.get("governance_blocked") is True, r)
shutil.rmtree(root)

print("a user's own log, written in SQL")
craft(f"{TMP}/src", PRIV); line = open(f"{TMP}/src/_delta_log/00000000000000000000.json").read().strip()
q = "COPY (SELECT '" + line.replace("'", "''") + f"' AS x) TO '{VOL}/_delta_log' (FORMAT csv, HEADER false, QUOTE '', ESCAPE '', DELIMITER '\\x01', PER_THREAD_OUTPUT true, FILENAME_PATTERN '0000000000000000000{{i}}', FILE_EXTENSION 'json')"
r = sql(ALICE, q)
check("(the log was written)", os.path.exists(f"{VOL}/_delta_log/00000000000000000000.json"), r)
r = sql(ALICE, f"SELECT v FROM delta_scan('{VOL}')")
check("it opens nobody else's table", not leaks(r) and not r.get("success"), r)
shutil.rmtree(f"{VOL}/_delta_log", ignore_errors=True)

print("tables read by name")
for t, what in {"n_abs": "an absolute path in the log", "n_rel": "a way up in the log", "n_link": "a data file that is a link", "n_dir": "a table folder that is a link"}.items():
    for who, c in (("a user", ALICE), ("an admin", ADMIN)):
        r = sql(c, f"SELECT v FROM dbo.{t}")
        check(f"{who}: {what} is refused", not leaks(r) and r.get("governance_blocked") is True, r)
    x = ALICE.get(f"/api/table/dbo/{t}/preview")
    check(f"the preview: {what} is refused", "PRIVATE" not in x.text and x.status_code in (400, 403, 404), (x.status_code, x.text))
r = sql(ALICE, "SELECT v FROM dbo.people ORDER BY n")
check("an ordinary table reads as before", r.get("success") and [x["v"] for x in r["rows"]] == ["PUBLIC", "SECOND"], r)
write_deltalake(OPEN, pa.table({"v": ["THIRD"], "n": [3]}), mode="append")
r = sql(ALICE, "SELECT v FROM dbo.people ORDER BY n")
check("and shows a new commit at once", r.get("success") and "THIRD" in str(r["rows"]), r)

print("the race: swapped while the query runs")
def swapping(make, dest, fn, n):
    """Runs fn(i) n times while `dest` alternates between the real thing and a link."""
    stop = []
    def swapper():
        while not stop:
            i = next(COUNT); t = f"{VOL}/.swap{i}"; make(i % 2, t)
            if os.path.lexists(dest): os.rename(dest, f"{VOL}/.old{i}")
            os.rename(t, dest); time.sleep(0.003)
    th = threading.Thread(target=swapper); th.start()
    try: return [fn(i) for i in range(n)]
    finally: stop.append(1); th.join()
COUNT = itertools.count(1)
def make_file(link, t): os.symlink(f"{TMP}/outside.csv", t) if link else open(t, "w").write("a\nVOLUME\n")
X = f"{VOL}/swap.csv"; open(X, "w").write("a\nVOLUME\n")
for who, c in (("a user", ALICE), ("an admin", ADMIN)):
    out = swapping(make_file, X, lambda i: sql(c, f"SELECT a, {i} AS i FROM read_csv_auto('{X}')"), 120)
    check(f"{who}: a file is never read through the link", not any(leaks(r) for r in out), f"{sum(leaks(r) for r in out)} of {len(out)}")
    check(f"{who}: and the real file is read when it is there", any("VOLUME" in str(r.get("rows")) for r in out), out[-1])
os.makedirs(f"{VOL}/d"); os.makedirs(f"{TMP}/outdir"); shutil.copy(f"{TMP}/outside.csv", f"{TMP}/outdir/x.csv")
def make_dir(link, t):
    if link: os.symlink(f"{TMP}/outdir", t)
    else: os.makedirs(t); open(f"{t}/x.csv", "w").write("a\nVOLUME\n")
out = swapping(make_dir, f"{VOL}/d", lambda i: sql(ALICE, f"SELECT a, {i} AS i FROM read_csv_auto('{VOL}/d/*.csv')"), 120)
check("a wildcard below a swapped folder reads nothing outside", not any(leaks(r) for r in out), f"{sum(leaks(r) for r in out)} of {len(out)}")
before = set(os.listdir(f"{TMP}/outdir"))
for who, c in (("a user", ALICE), ("an admin", ADMIN)):
    out = swapping(make_dir, f"{VOL}/d", lambda i: sql(c, f"COPY (SELECT {i} AS a) TO '{VOL}/d/w{i}.csv'"), 100)
    check(f"{who}: COPY TO below a swapped folder writes nothing outside", set(os.listdir(f"{TMP}/outdir")) == before, sorted(set(os.listdir(f"{TMP}/outdir")) - before)[:5])
    # While the folder is swapped every 3 ms a write may land on a link moment each time (refused, correctly); on a busy runner all
    # 100 did. That it writes at all is checked once the swapping has stopped, with the real folder in place.
    d = f"{VOL}/d"
    if os.path.islink(d): os.unlink(d)
    os.makedirs(d, exist_ok=True)
    r = sql(c, f"COPY (SELECT 1 AS a) TO '{d}/settled.csv'")
    check(f"{who}: and writes when the folder is there", r.get("success") and os.path.isfile(f"{d}/settled.csv"), r)
shutil.rmtree(VOL); os.makedirs(VOL)

print("ordinary use is unchanged")
os.makedirs(f"{VOL}/y=2024"); os.makedirs(f"{VOL}/y=2025")
for y in (2024, 2025): open(f"{VOL}/y={y}/a.csv", "w").write(f"a\n{y}x\n")
rows = lambda r: r.get("rows") or []
r = sql(ALICE, f"SELECT a, y FROM read_csv('{VOL}/*/*.csv', hive_partitioning = true) ORDER BY y")
check("hive folders give their column", [str(x["y"]) for x in rows(r)] == ["2024", "2025"], r)
r = sql(ALICE, f"SELECT filename FROM read_csv('{VOL}/y=2024/*.csv', filename = true)")
check("the filename column shows the file's own path", [x["filename"] for x in rows(r)] == [f"{VOL}/y=2024/a.csv"], r)
r = sql(ALICE, f"SELECT * FROM '{VOL}/y=2024/a.csv'")
check("a bare path", r.get("success") and "2024x" in str(rows(r)), r)
r = sql(ALICE, f"SELECT count(*) AS n FROM read_csv(['{VOL}/y=2024/a.csv', '{VOL}/y=2025/a.csv'])")
check("a list of files", r.get("success") and rows(r)[0]["n"] == 2, r)
r = sql(ALICE, f"SELECT v FROM delta_scan('{OPEN}', version => 0)")
check("an older version of a table", r.get("success") and [x["v"] for x in rows(r)] == ["PUBLIC"], r)
r = sql(ALICE, f"SELECT * FROM read_csv_auto('{VOL}/missing.csv')")
check("a missing file says so, without internal paths", not r.get("success") and "missing.csv" in str(r.get("error")) and "scan_pins" not in str(r), r)
open(f"{VOL}/bad.json", "w").write("{not json")
r = sql(ALICE, f"SELECT * FROM read_json_auto('{VOL}/bad.json')")
check("a broken file's error shows no internal path", not r.get("success") and "scan_pins" not in str(r), r)
r = sql(ALICE, f"CREATE TABLE dbo.from_volume AS SELECT * FROM read_csv_auto('{VOL}/y=2024/a.csv')")
check("CREATE TABLE AS from a volume file", r.get("success") and "2024x" in str(rows(sql(ALICE, "SELECT * FROM dbo.from_volume"))), r)
for label, q, want in (("one file", f"COPY (SELECT 7 AS a) TO '{VOL}/o.csv'", ["o.csv"]),
                       ("over the same file", f"COPY (SELECT 8 AS a) TO '{VOL}/o.csv'", ["o.csv"]),
                       ("partitions", f"COPY (SELECT 1 AS a, 2 AS p) TO '{VOL}/parts' (FORMAT parquet, PARTITION_BY (p))", ["parts/p=2/data_0.parquet"])):
    r = sql(ALICE, q)
    check(f"COPY TO: {label}", r.get("success") and all(os.path.isfile(f"{VOL}/{w}") for w in want), r)
check("COPY TO replaced the file", open(f"{VOL}/o.csv").read().split() == ["a", "8"])
r = sql(ALICE, f"COPY (SELECT a + 1 AS a FROM read_csv('{VOL}/o.csv')) TO '{VOL}/o.csv' (HEADER true)")
check("a file can be rewritten from itself", r.get("success") and open(f"{VOL}/o.csv").read().split() == ["a", "9"], r)
r = sql(ALICE, f"COPY dbo.from_volume TO '{VOL}/t.csv'"); r2 = sql(ALICE, f"COPY dbo.from_volume FROM '{VOL}/t.csv'")
check("COPY a table TO a file", r.get("success") and "2024x" in open(f"{VOL}/t.csv").read(), r)
r = sql(ALICE, f"COPY (SELECT 1 AS a, 2 AS p) TO '{VOL}/parts' (FORMAT parquet, PARTITION_BY (p))")
check("COPY TO a folder that has files needs an option, as before", not r.get("success"), r)
r = sql(ALICE, f"COPY (SELECT 5 AS a, 3 AS p) TO '{VOL}/parts' (FORMAT parquet, PARTITION_BY (p), OVERWRITE_OR_IGNORE)")
check("with OVERWRITE_OR_IGNORE it adds to it", r.get("success") and os.path.isfile(f"{VOL}/parts/p=3/data_0.parquet") and os.path.isdir(f"{VOL}/parts/p=2"), r)
r = sql(ALICE, f"COPY (SELECT 1) TO '{VOL}/nofolder/x.csv'")
check("COPY TO a missing folder fails", not r.get("success") and "scan_pins" not in str(r), r)
r = sql(ALICE, f"CREATE VIEW dbo.later AS SELECT * FROM read_csv_auto('{VOL}/o.csv')")
check("a view over a file is refused (it would be read unchecked later)", r.get("governance_blocked") is True, r)

print("the pins")
PINS = f"{WH}/.metadata/scan_pins"
check("they are in a folder only root can enter", os.stat(PINS).st_mode & 0o777 == 0o700)
n = len(os.listdir(PINS)); sql(ALICE, f"SELECT * FROM read_csv_auto('{VOL}/o.csv')"); m = len(os.listdir(PINS)); sql(ALICE, f"SELECT 1, * FROM read_csv_auto('{VOL}/o.csv')")
check("an unchanged file is pinned once", len(os.listdir(PINS)) == m, (n, m))
from web import scan_pins
scan_pins.prune(max_age=0)
check("old pins are removed", os.listdir(PINS) == [], os.listdir(PINS))
check("and the files stay", os.path.isfile(f"{VOL}/o.csv") and "PUBLIC" in str(sql(ALICE, f"SELECT v FROM delta_scan('{OPEN}')")))
print("the supplier portal's process (it writes nothing: its data is mounted read-only)")
COPY = f"{WH}/.portal/acme/orders"
write_deltalake(COPY, pa.table({"v": ["RELEASED"]}))
shutil.copytree(COPY, f"{WH}/.portal/acme/linked"); os.symlink(PRIV, f"{WH}/.portal/acme/linked/extra.parquet")
craft(f"{WH}/.portal/acme/foreign", PRIV)
scan_pins.prune(max_age=0); os.rmdir(PINS)
def refused(*a, **k):
    try:
        return f"not refused: {scan_pins.pin(*a, **k)}"
    except scan_pins.PinError as exc:
        return str(exc)
os.environ["DKW_STUDIO_DATA_READONLY"] = "true"
try:
    try: got = scan_pins.pin(COPY, delta=True)
    except scan_pins.PinError as exc: got = exc
    check("a released copy is checked and read where it is", got == COPY, got)
    check("a copy with a link in it is refused", "link" in refused(f"{WH}/.portal/acme/linked", delta=True), refused(f"{WH}/.portal/acme/linked", delta=True))
    check("a copy whose log names a file elsewhere is refused", "not refused" not in refused(f"{WH}/.portal/acme/foreign", delta=True))
    check("a missing copy is refused", "not refused" not in refused(f"{WH}/.portal/acme/none", delta=True))
    check("anything but a released copy is refused", all("not refused" not in refused(p, delta=d) for p, d in ((OPEN, True), (f"{VOL}/o.csv", False), (COPY, False), (f"{WH}/.portal/../dbo/people", True))))
    check("nothing was written", not os.path.exists(PINS))
finally:
    del os.environ["DKW_STUDIO_DATA_READONLY"]
print("\nALL PASS" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}", flush=True)
os._exit(1 if FAIL else 0)
