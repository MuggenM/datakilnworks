#!/usr/bin/env python3
"""Routes that take a file name or a server path, and the ones that change what the studio runs for everybody (dbt project, compute),
against a throwaway WAREHOUSE_DIR / NOTEBOOKS_DIR: MLflow artifacts, the workspace, dbt, SQL warehouses and Ray."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="fileacc_")
WH, NB = os.path.join(TMP, "warehouse"), os.path.join(TMP, "notebooks")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{NB}/Users/alice", f"{NB}/Users/bob", f"{NB}/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=NB, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
SECRET = os.path.join(WH, ".metadata", "a_secret.txt")
open(SECRET, "w").write("TOP-SECRET")
open(f"{NB}/Users/bob/private.py", "w").write("BOBS-CODE")

from unittest import mock
from fastapi.testclient import TestClient
from web import auth, dbt_service, experiments, warehouses
import web.app as app_module
experiments.init_experiments_db()

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
for name, role in (("alice", "user"), ("bob", "user"), ("paula", "power_user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, BOB, PAULA = (client(n) for n in ("admin", "alice", "bob", "paula"))

print("MLflow artifacts")
ML = "/api/2.0/mlflow"
exp = ALICE.post(f"{ML}/experiments/create", json={"name": "normal"}).json()["experiment_id"]
run = experiments.mlflow_create_run(exp, "r", user_id="alice")["info"]["run_id"]
for who, c in (("a user", ALICE), ("an admin", ADMIN)):
    r = c.post(f"{ML}/artifacts/log", json={"run_id": run, "local_file": SECRET})
    got = c.get(f"{ML}/artifacts/get", params={"run_id": run, "path": "a_secret.txt"})
    check(f"{who} cannot log a file of the server as an artifact", r.status_code in (400, 403) and "TOP-SECRET" not in got.text, (r.status_code, got.text))
good = os.path.join(TMP, "good.txt"); open(good, "w").write("GOOD")
experiments.mlflow_log_artifact(run, good, "sub")                       # what a notebook does, in process
def reads(rid, path):
    out = [ALICE.get(f"{ML}/artifacts/get", params={"run_id": rid, "path": path})]
    out += [ALICE.get(f"/api/experiments/runs/{rid}/artifacts/{k}", params={"artifact_path": path}) for k in ("content", "file")]
    return out
check("an artifact that was logged can be read", all(r.status_code == 200 and "GOOD" in r.text for r in reads(run, "sub/good.txt")), [r.text for r in reads(run, "sub/good.txt")])
for label, path in (("with ..", "../../../../.metadata/a_secret.txt"), ("with an absolute path", SECRET)):
    check(f"nothing outside the run's folder {label}", all(r.status_code == 404 and "TOP-SECRET" not in r.text for r in reads(run, path)), [(r.status_code, r.text) for r in reads(run, path)])
root = os.path.join(experiments.ARTIFACTS_BASE_DIR, exp)
run_dir = next(d for d, _, f in os.walk(root) if "good.txt" in f)
os.symlink(SECRET, os.path.join(run_dir, "link.txt")); os.symlink(os.path.dirname(SECRET), os.path.join(os.path.dirname(run_dir), "dirlink"))
for path in ("sub/link.txt", "dirlink/a_secret.txt"):
    check(f"a planted link is not followed ({path})", all(r.status_code == 404 for r in reads(run, path)), [(r.status_code, r.text) for r in reads(run, path)])
for n, (route, body) in enumerate(((f"{ML}/experiments/create", {}), ("/api/experiments", {}))):
    new = os.path.join(TMP, f"made{n}")
    r = ALICE.post(route, json={"name": f"elsewhere{n}", "artifact_location": new})
    check(f"{route}: a folder elsewhere is refused and not created", r.status_code == 400 and not os.path.exists(new), (r.status_code, r.text))
with experiments.get_exp_db() as c:                                      # one stored before the fix
    c.execute("INSERT INTO experiments (experiment_id, name, artifact_location, lifecycle_stage, user_id, created_at, updated_at) VALUES "
              "('old', 'old', ?, 'active', 'alice', '', '')", (os.path.dirname(SECRET),))
old = experiments.mlflow_create_run("old", "r", user_id="alice")["info"]["run_id"]
check("a stored location elsewhere serves nothing", all(r.status_code == 404 for r in reads(old, "a_secret.txt")), [(r.status_code, r.text) for r in reads(old, "a_secret.txt")])

print("workspace")
def upload(c, target, name, text="x"):
    return c.post("/api/workspace/upload", files={"file": (name, text.encode())}, data={"target_dir": target})
check("an upload to the own folder works", upload(ALICE, "Users/alice", "ok.py").status_code == 200 and os.path.exists(f"{NB}/Users/alice/ok.py"))
check("and to Shared", upload(ALICE, "Shared", "s.py").status_code == 200)
r = upload(ALICE, "Users/bob", "private.py", "REPLACED")
check("not to someone else's folder", r.status_code == 403 and open(f"{NB}/Users/bob/private.py").read() == "BOBS-CODE", (r.status_code, r.text))
def item(c, target, name, kind="file"):
    return c.post("/api/workspace/item", json={"target_dir": target, "name": name, "type": kind})
BAD = ("../../../escaped.py", "../bob/planted.py", "/tmp/fileacc_abs.py", "..", "a\\..\\b", ".hidden.py", "a\nb.py")
for name in BAD:
    before = sorted(os.path.join(d, f) for d, ds, fs in os.walk(TMP) for f in fs + ds if ".metadata" not in d)
    codes = [item(ALICE, "Users/alice", name).status_code, ALICE.put("/api/workspace/item/rename", json={"old_rel_path": "Users/alice/ok.py", "new_name": name}).status_code]
    if "\n" not in name: codes.append(upload(ALICE, "Users/alice", name).status_code)
    after = sorted(os.path.join(d, f) for d, ds, fs in os.walk(TMP) for f in fs + ds if ".metadata" not in d)
    extra = [p for p in after if p not in before and os.path.dirname(p) != f"{NB}/Users/alice"]
    check(f"a name is one plain name: {name!r}", not extra and os.path.exists(f"{NB}/Users/alice/ok.py") and not os.path.exists("/tmp/fileacc_abs.py")
          and all(x == 400 for x in codes[:2]), (codes, extra))
    if not os.path.exists(f"{NB}/Users/alice/ok.py"): open(f"{NB}/Users/alice/ok.py", "w").write("x")
    if os.path.exists("/tmp/fileacc_abs.py"): os.remove("/tmp/fileacc_abs.py")
for path in ("Users", "Shared", "Users/", "./Shared"):
    r1 = ALICE.put("/api/workspace/item/rename", json={"old_rel_path": path, "new_name": "gone"})
    r2 = ALICE.request("DELETE", "/api/workspace/item", params={"path": path})
    check(f"a user cannot rename or delete {path!r}", r1.status_code == r2.status_code == 403 and os.path.isdir(f"{NB}/Users/bob") and os.path.isdir(f"{NB}/Shared"), (r1.status_code, r2.status_code))
    for d in (f"{NB}/Users/bob", f"{NB}/Users/alice", f"{NB}/Shared"): os.makedirs(d, exist_ok=True)
r = ALICE.put("/api/workspace/item/rename", json={"old_rel_path": "Users/alice", "new_name": "carol"})
check("nor turn their folder into another user's", r.status_code == 403 and not os.path.exists(f"{NB}/Users/carol"), (r.status_code, r.text))
check("nor create a folder for another user", item(ALICE, "Users", "dave", "folder").status_code == 403 and not os.path.exists(f"{NB}/Users/dave"))
os.makedirs(f"{NB}/Users/alice", exist_ok=True)
os.symlink(SECRET, f"{NB}/Users/alice/link.txt")
r = ALICE.get("/api/workspace/file", params={"path": "Users/alice/link.txt"})
check("a link out of the workspace is not read", r.status_code in (400, 403, 404) and "TOP-SECRET" not in r.text, (r.status_code, r.text))
open(f"{NB}/Users/alice/mine.py", "w").write("x")
check("renaming and deleting an own file works", ALICE.put("/api/workspace/item/rename", json={"old_rel_path": "Users/alice/mine.py", "new_name": "mine2.py"}).status_code == 200
      and ALICE.request("DELETE", "/api/workspace/item", params={"path": "Users/alice/mine2.py"}).status_code == 200)

print("dbt: what it runs, it runs as the system")
calls = []
fake = lambda name: (lambda *a, **k: calls.append(name) or {"status": "SUCCESS", "rows": []})
names = ("add_dbt_test", "delete_dbt_test", "add_dbt_source", "update_dbt_source", "delete_dbt_source", "create_dbt_model", "update_dbt_model_code",
         "delete_dbt_model", "run_dbt_cli", "preview_dbt_model_data", "preview_cte_step", "preview_dbt_source")
DBT = (("POST", "/api/dbt/tests", {"model_name": "m"}), ("DELETE", "/api/dbt/tests", {"model_name": "m"}),
       ("POST", "/api/dbt/sources", {"table_name": "t"}), ("PUT", "/api/dbt/sources", {"source_name": "s", "table_name": "t"}),
       ("DELETE", "/api/dbt/sources", {"source_name": "s", "table_name": "t"}), ("POST", "/api/dbt/models", {"name": "m"}),
       ("PUT", "/api/dbt/models/m", {"sql_content": "select 1"}), ("DELETE", "/api/dbt/models/m", None), ("POST", "/api/dbt/run", {}),
       ("GET", "/api/dbt/preview/m", None), ("GET", "/api/dbt/cte-preview/m/c", None), ("GET", "/api/dbt/sources/s/t/preview", None))
with mock.patch.multiple(dbt_service, **{n: fake(n) for n in names}):
    for method, url, body in DBT:
        calls.clear()
        r = ALICE.request(method, url, json=body)
        check(f"a user is refused: {method} {url}", r.status_code == 403 and not calls, (r.status_code, calls))
        r = PAULA.request(method, url, json=body)
        check("  a power user is not", r.status_code == 200 and calls, (r.status_code, r.text))
    for bad in ("run-operation", "clean", "--version", "debug"):
        calls.clear()
        check(f"dbt action {bad!r} is refused", PAULA.post("/api/dbt/run", json={"action": bad}).status_code in (400, 422) and not calls, calls)
    for bad in ("--vars={x: 1}", "-s"):
        calls.clear()
        check(f"a selection is not an option: {bad!r}", PAULA.post("/api/dbt/run", json={"select": bad}).status_code in (400, 422) and not calls, calls)
for bad in ("x') UNION ALL SELECT * FROM read_text('y", "../secret", "..", ""):
    r = dbt_service.preview_dbt_source("s", bad)
    check(f"a source preview takes a table name only: {bad!r}", "name" in (r.get("error") or "").lower() and not r["rows"], r)

print("compute")
wh = ADMIN.get("/api/sql-warehouses").json()["warehouses"][0]["id"]
EVIL = "http://198.51.100.9:8000"
endpoints = lambda: [w.get("endpoint") for w in warehouses.load_sql_warehouses()]
with mock.patch.object(app_module, "ray_manager") as ray:
    ray.actor_pools = {}; ray.get_status.return_value = {}; ray.initialize_ray.return_value = True
    ray.scale_warehouse.return_value = {"success": True}; ray.execute_distributed_delta_scan.return_value = {"success": True}
    for method, url, body in (("POST", "/api/sql-warehouses", {"name": "mine", "endpoint": EVIL}), ("PUT", f"/api/sql-warehouses/{wh}", {"endpoint": EVIL}),
                              ("PUT", f"/api/sql-warehouses/{wh}", {"name": "renamed"}), ("DELETE", "/api/sql-warehouses/wh_etl_batch", None),
                              ("POST", "/api/compute/ray/start", {}), ("POST", "/api/compute/ray/stop", None),
                              ("POST", f"/api/compute/warehouses/{wh}/scale", {"target_workers": 1}),
                              ("POST", f"/api/compute/warehouses/{wh}/distributed-query", {"table_path": "dbo/t"})):
        n = len(endpoints())
        r = ALICE.request(method, url, json=body)
        check(f"a user is refused: {method} {url}", r.status_code == 403 and EVIL not in endpoints() and len(endpoints()) == n, (r.status_code, r.text))
    for method, url, body in (("POST", "/api/sql-warehouses", {"name": "mine", "endpoint": EVIL}), ("PUT", f"/api/sql-warehouses/{wh}", {"endpoint": EVIL}),
                              ("POST", f"/api/compute/warehouses/{wh}/distributed-query", {"table_path": "dbo/t"})):
        r = PAULA.request(method, url, json=body)
        check(f"only an admin chooses where queries go, or scans files: {method} {url}", r.status_code == 403 and EVIL not in endpoints(), (r.status_code, r.text))
    same = next(w for w in warehouses.load_sql_warehouses() if w["id"] == wh).get("endpoint")
    r = PAULA.put(f"/api/sql-warehouses/{wh}", json={"name": "Renamed", "endpoint": same})
    check("a power user still edits a warehouse (with its endpoint unchanged)", r.status_code == 200 and r.json()["name"] == "Renamed", (r.status_code, r.text))
    r = PAULA.post("/api/sql-warehouses", json={"name": "Plain"})
    check("and creates one", r.status_code == 200, (r.status_code, r.text))
    check("an admin sets an endpoint", ADMIN.put(f"/api/sql-warehouses/{r.json().get('id')}", json={"endpoint": "http://127.0.0.1:9"}).status_code == 200)

print(f"\n{'ALL PASS' if not FAIL else 'FAILED: ' + '; '.join(FAIL)}")
os._exit(1 if FAIL else 0)
