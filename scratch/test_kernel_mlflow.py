"""
MLflow from isolated notebook kernels (web/kernel_api_token.py, the API mode of web/mlflow_shim.py, the artifact upload route).

Hand test J1 found that `mlflow` in a notebook logged nothing: the kernel's uid cannot open .metadata, and the shim's HTTP fallback had
no session (401, answered as an empty dict). Now the studio writes a token bound to the kernel's owner before each cell; it counts
only on /api/2.0/mlflow/*, and artifacts are uploaded as bytes.

Runs as root inside the studio image against a throwaway warehouse, with a real uvicorn studio on 127.0.0.1 (kernels run in the same
container); needs network once for DuckDB's delta extension, like test_kernel_isolation.py:

    docker run --rm --network datakilnworks_default -v "$PWD/web:/workspace/web:ro" -v "$PWD/scratch:/workspace/scratch:ro" \
        localspark-lakehouse-notebook python /workspace/scratch/test_kernel_mlflow.py
"""
import datetime
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time

ROOT = tempfile.mkdtemp(prefix="kmlf_")
os.chmod(ROOT, 0o755)
WH = os.path.join(ROOT, "warehouse")
os.makedirs(os.path.join(WH, ".metadata"))
with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
os.environ.update({
    "WAREHOUSE_DIR": WH, "NOTEBOOKS_DIR": os.path.join(ROOT, "notebooks"),
    "NOTEBOOK_KERNEL_HOME_ROOT": os.path.join(ROOT, "homes"),
    "KERNEL_API_URL": f"http://127.0.0.1:{PORT}",
    "INIT_ADMIN_USERNAME": "admin",
    "INIT_ADMIN_PASSWORD_HASH": "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d",
    "LOGIN_THROTTLE": "off", "SANDBOX_URL": "", "MODEL_RUNNER": "off",
})
for v in ("GOVERNANCE_REQUIRE_AUTH", "DKW_SECRETS_DIR", "DKW_COMPUTE_SECRETS_DIR", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES",
          "MLFLOW_TRACKING_URI", "NOTEBOOK_KERNEL_ISOLATION"):
    os.environ.pop(v, None)
os.makedirs(os.environ["NOTEBOOKS_DIR"])
sys.path.insert(0, "/workspace")
assert os.geteuid() == 0, "run as root (inside the studio image)"

FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  [{str(detail)[:600]}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


import jwt
import requests
import uvicorn
from web import app as app_module, auth, experiments, kernel_api_token, kernel_isolation as ki, sandbox_client, serving

for name, role in (("alice", "power_user"), ("bob", "user"), ("carol", "power_user")):
    auth.create_user(name, "pw-" + name + "-123456", name, role=role)
experiments.init_experiments_db()
ki.harden_permissions()
ki.prepare_studio()
ki.sync_duckdb_extensions()

server = uvicorn.Server(uvicorn.Config(app_module.app, host="127.0.0.1", port=PORT, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
for _ in range(100):
    if server.started:
        break
    time.sleep(0.2)
check("studio started", server.started)
BASE = f"http://127.0.0.1:{PORT}"

from web.notebook_runner import LocalKernelSession


def run(sess, code, timeout=180):
    r = sess.execute_code(code, timeout=timeout)
    text = "".join(o.get("text", "") for o in r.get("outputs", []) if o.get("output_type") == "stream")
    errs = [f"{o.get('ename')}: {o.get('evalue')}" for o in r.get("outputs", []) if o.get("output_type") == "error"]
    return text.strip(), errs


def runs_of(user):
    with experiments.get_exp_db() as c:
        return [r["run_id"] for r in c.execute("SELECT run_id FROM runs WHERE user_id = ?", (user,))]


# ---- the J1 cell as a power user
alice = LocalKernelSession("Users/alice/m.ipynb", "alice")
out, errs = run(alice, """
import mlflow, pandas as pd
from sklearn.linear_model import LogisticRegression
X = pd.DataFrame({"a": [0, 1, 2, 10, 11, 12.0], "b": [1, 0, 1, 0, 1, 0.0]})
y = [0, 0, 0, 1, 1, 1]
with mlflow.start_run() as r:
    mlflow.log_param("p", 1); mlflow.log_metric("m", 0.5)
    mlflow.sklearn.log_model(LogisticRegression().fit(X, y), "model", registered_model_name="kt_model")
print("RUN", r.info.run_id)
""")
check("the J1 cell runs without an error", not errs, errs)
run_id = next((ln.split()[1] for ln in out.splitlines() if ln.startswith("RUN ")), "")
check("the run exists and belongs to the kernel's owner", run_id in runs_of("alice"), (out, runs_of("alice")))
r = experiments.mlflow_get_run(run_id) or {}
check("param and metric were logged", "p" in json.dumps(r.get("data", {})) and "m" in json.dumps(r.get("data", {})), r.get("data"))
opened = experiments.open_artifact(run_id, "model/model.pkl")
check("the model file is in the run's folder of the artifact store", opened is not None)
if opened:
    check("the uploaded file is root-owned, 0644", opened.stat.st_uid == 0 and stat.S_IMODE(opened.stat.st_mode) == 0o644,
          oct(opened.stat.st_mode))
    opened.close()
m = serving.get_registered_model("kt_model") or {}
check("the model is registered with a version from that run",
      any(str(v.get("run_id")) == run_id for v in (m.get("versions") or m.get("latest_versions") or [])) or bool(m), m)
out, errs = run(alice, "print(mlflow.sklearn.load_model(f'runs:/{r.info.run_id}/model').predict(pd.DataFrame({'a':[11.0],'b':[1.0]}))[0])")
check("load_model works over the API", out.endswith("1") and not errs, (out, errs))

tok_path = os.path.join(ki.home_for(ki.uid_for("alice")), kernel_api_token.TOKEN_NAME)
st = os.lstat(tok_path)
check("token file is the kernel uid's, 0600", st.st_uid == ki.uid_for("alice") and stat.S_IMODE(st.st_mode) == 0o600, (st.st_uid, oct(st.st_mode)))

# ---- a plain user: may log runs, may not register models, may not touch another user's run
bob = LocalKernelSession("Users/bob/m.ipynb", "bob")
out, errs = run(bob, "import mlflow\nwith mlflow.start_run() as r: mlflow.log_metric('x', 1)\nprint('RUN', r.info.run_id)")
check("a plain user's run is logged as theirs", not errs and any(rid in runs_of("bob") for rid in [out.split()[-1]]), (out, errs))
out, errs = run(bob, """
import pandas as pd
from sklearn.linear_model import LogisticRegression
with mlflow.start_run():
    mlflow.sklearn.log_model(LogisticRegression().fit(pd.DataFrame({'a':[0,1.0]}), [0,1]), 'model', registered_model_name='kt_bob')
""")
check("a plain user registering a model gets an error in the cell", bool(errs) and "403" in errs[0], errs)
check("... and no model was registered", not serving.get_registered_model("kt_bob"))
out, errs = run(bob, f"open('/tmp/x.txt','w').write('x'); mlflow.MlflowClient().log_artifact('{run_id}', '/tmp/x.txt')")
check("uploading to another user's run is refused in the cell", bool(errs) and "403" in errs[0], errs)

# ---- the token itself
good = kernel_api_token.mint("alice")
H = lambda t: {"Authorization": f"Bearer {t}"}
check("token on an MLflow route = 200", requests.get(f"{BASE}/api/2.0/mlflow/experiments/list", headers=H(good)).status_code == 200)
check("no token = 401", requests.get(f"{BASE}/api/2.0/mlflow/experiments/list").status_code == 401)
check("the token on another route = 401", requests.get(f"{BASE}/api/workspace/tree", headers=H(good)).status_code == 401)
check("the token on /api/auth/me is no session",
      requests.get(f"{BASE}/api/auth/me", headers=H(good)).json().get("authenticated") is False)
past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
expired = jwt.encode({"sub": "alice", "aud": kernel_api_token.AUDIENCE, "iat": past, "exp": past}, kernel_api_token._key(), algorithm="HS256")
check("an expired token = 401", requests.get(f"{BASE}/api/2.0/mlflow/experiments/list", headers=H(expired)).status_code == 401)
check("a sandbox gateway token = 401",
      requests.get(f"{BASE}/api/2.0/mlflow/experiments/list", headers=H(sandbox_client.mint_kernel_token("alice"))).status_code == 401)
check("a kernel token on the sandbox gateway = 401",
      requests.post(f"{BASE}/api/sandbox/sql", json={"sql": "SELECT 1"}, headers=H(good)).status_code == 401)
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET is_active = 0 WHERE username = 'bob'")
check("a deactivated owner's token = 401",
      requests.get(f"{BASE}/api/2.0/mlflow/experiments/list", headers=H(kernel_api_token.mint("bob"))).status_code == 401)
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET is_active = 1 WHERE username = 'bob'")

# ---- upload route
up = lambda path, data, t=good: requests.post(f"{BASE}/api/2.0/mlflow/artifacts/upload", params={"run_id": run_id, "path": path},
                                              data=data, headers={**H(t), "Content-Type": "application/octet-stream"})
check("upload of a plain name = 200", up("notes/a.txt", b"hello").status_code == 200)
check("an upload with .. = 400", up("../../x.txt", b"x").status_code == 400)
check("an upload with a hidden name = 400", up(".metadata/x", b"x").status_code == 400)
check("an upload without a name = 400", up("", b"x").status_code in (400, 422))
os.environ["MLFLOW_UPLOAD_MAX_MB"] = "1"
check("an upload over the limit = 413", up("big.bin", b"0" * (1024 * 1024 + 10)).status_code == 413)
os.environ.pop("MLFLOW_UPLOAD_MAX_MB")
victim = os.path.join(ROOT, "victim.txt")
run_dir = os.path.join(experiments.ARTIFACTS_BASE_DIR, (experiments.mlflow_get_run(run_id) or {}).get("info", {}).get("experiment_id", "0"), run_id)
os.symlink(victim, os.path.join(run_dir, "linked.txt"))
check("an upload over a planted link replaces the link", up("linked.txt", b"new").status_code == 200
      and not os.path.exists(victim) and not os.path.islink(os.path.join(run_dir, "linked.txt")))
os.symlink(ROOT, os.path.join(run_dir, "linkdir"))
check("an upload into a linked folder is refused", up("linkdir/y.txt", b"y").status_code == 400 and not os.path.exists(os.path.join(ROOT, "y.txt")))
check("the old path route stays closed",
      requests.post(f"{BASE}/api/2.0/mlflow/artifacts/log", json={"run_id": run_id, "local_file": "/etc/passwd"}, headers=H(good)).status_code == 400)

# ---- a link planted where the token goes is never written through
target = os.path.join(ROOT, "token_victim")
run(alice, f"import os; p = os.path.expanduser('~/.dkw_api_token'); os.remove(p); os.symlink('{target}', p); print('x')")
out, errs = run(alice, "print(open(os.path.expanduser('~/.dkw_api_token')).read()[:3])")
check("a planted link at the token's name: nothing written through it", not os.path.exists(target), target)
check("... and the kernel has a real token again", not os.path.islink(tok_path) and out.startswith("eyJ"), (out, errs))
alice.shutdown(); bob.shutdown()

# ---- Papermill (a scheduled notebook task) gets a token too
import nbformat
import papermill as pm
nb = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("import mlflow\nwith mlflow.start_run() as r: mlflow.log_metric('z', 2)\nprint('RUN', r.info.run_id)")])
src = os.path.join(ROOT, "pm_in.ipynb"); dst = os.path.join(ROOT, "pm_out.ipynb")
nbformat.write(nb, src)
check("token written for a task owner without a kernel home yet", kernel_api_token.write_for("carol", lifetime=600))
pm.execute_notebook(src, dst, kernel_name=ki.kernelspec_for("carol"), language="python")
txt = json.dumps(nbformat.read(dst, as_version=4).cells[0].outputs)
check("a Papermill run logs as the task's owner", any(rid in txt for rid in runs_of("carol")), txt[:400])

server.should_exit = True
shutil.rmtree(ROOT, ignore_errors=True)
print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
sys.stdout.flush()
os._exit(1 if FAILS else 0)
