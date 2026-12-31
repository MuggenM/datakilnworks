#!/usr/bin/env python3
"""Users' own models run only in the model runner (model_runner/): one worker process per model file, under its own uid, with an empty
environment and resource limits. Runs as root inside the studio image (ci/run_test.sh model_runner), with a throwaway directory.

Sections: worker (model_runner/worker.py on its own), runner (model_runner/runner.py over a Unix socket), client (web/serving.py through
web/model_runner_client.py)."""
import json, os, pickle, resource, shutil, struct, subprocess, sys, tempfile
import joblib, numpy as np, pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
RUNNER_DIR = os.environ.get("MODEL_RUNNER_DIR") or ("/opt/model_runner" if os.path.isdir("/opt/model_runner") else os.path.join(REPO, "model_runner"))
WORKER = os.path.join(RUNNER_DIR, "worker.py")


def _runner_worker_env():
    """The environment runner.py gives every worker (one thread per maths library), read from its source: importing runner has side
    effects. Workers started here must get it too: with an empty environment each library starts a thread per CPU core, and their
    reserved address space alone went over the 2 GB limit (xgboost 3.4 on Python 3.14 loads pandas only after its threads)."""
    import ast
    tree = ast.parse(open(os.path.join(RUNNER_DIR, "runner.py")).read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "WORKER_ENV" for t in node.targets):
            return ast.literal_eval(node.value)
    raise SystemExit("runner.py has no WORKER_ENV")


WORKER_ENV = _runner_worker_env()
TMP = tempfile.mkdtemp(prefix="mrtest_")
os.chmod(TMP, 0o711)

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


# --- helpers -----------------------------------------------------------------------------------------------------------------------
def frame_send(f, obj):
    data = json.dumps(obj).encode()
    f.write(struct.pack(">I", len(data)) + data); f.flush()

def frame_recv(f):
    head = f.read(4)
    if len(head) < 4: return None
    n = struct.unpack(">I", head)[0]
    return json.loads(f.read(n))

def _limits():
    resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))

def private_dir(uid):
    d = os.path.join(TMP, f"w{uid}")
    os.makedirs(d, exist_ok=True); os.chown(d, uid, uid); os.chmod(d, 0o700)
    return d

def place(src, uid):
    """The model file, copied into the worker's private folder, owned by its uid, read-only."""
    d = private_dir(uid); dst = os.path.join(d, "model.pkl")
    if os.path.exists(dst): os.chmod(dst, 0o600); os.unlink(dst)
    shutil.copyfile(src, dst); os.chown(dst, uid, uid); os.chmod(dst, 0o400)
    return dst

def spawn(path, uid):
    return subprocess.Popen([sys.executable, "-I", WORKER, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            user=uid, group=uid, extra_groups=[], env=dict(WORKER_ENV), cwd=os.path.dirname(path), preexec_fn=_limits)

def run_model(src, uid, requests):
    """Start a worker on a model file, return (start answer, [answers])."""
    p = spawn(place(src, uid), uid)
    try:
        start = frame_recv(p.stdout)
        answers = []
        if start and start.get("ok"):
            for req in requests:
                frame_send(p.stdin, req); answers.append(frame_recv(p.stdout))
        return start, answers
    finally:
        try: p.stdin.close()
        except Exception: pass
        try: p.wait(10)
        except subprocess.TimeoutExpired: p.kill()

def dump(obj, name):
    path = os.path.join(TMP, name); joblib.dump(obj, path); return path

class Evil:
    """A pickle that runs CODE when loaded; CODE must define `model`."""
    def __init__(self, code): self.code = code
    def __reduce__(self):
        return (eval, ("(lambda ns: (exec(%r, ns), ns['model'])[1])({'__builtins__': __builtins__})" % self.code,))

def evil(code, name):
    path = os.path.join(TMP, name)
    with open(path, "wb") as f: pickle.dump(Evil(code), f)
    return path

def nan_data(n_classes=2):
    """Trained with missing values; the query's row 2 has one (lightgbm and HistGradientBoosting route missing values themselves)."""
    from sklearn.datasets import make_classification
    Xd, yd = make_classification(200, 4, n_informative=3, n_redundant=0, n_classes=n_classes, random_state=1)
    Xd = pd.DataFrame(Xd, columns=list("abcd"))
    Xn = Xd.copy(); Xn.iloc[::7, 1] = np.nan
    q = Xd.head(6).copy(); q.iloc[2, 1] = np.nan
    return Xn, yd, q


# A forest whose explainer is wrong for every row with x0 == 99 (so a check that names the record can be tested).
OFF_ROW_MODEL = ("import shap, numpy as np, pandas as pd\n"
                 "from sklearn.ensemble import RandomForestClassifier\n"
                 "_real = shap.TreeExplainer\n"
                 "class _Off:\n"
                 "    def __init__(self, m):\n"
                 "        self.e = _real(m); self.expected_value = self.e.expected_value\n"
                 "    def shap_values(self, X, **k):\n"
                 "        v = np.array(self.e.shap_values(X, **k), dtype=float)\n"
                 "        v[np.asarray(X, dtype=float)[:, 0] == 99, 0, ...] += 1.0\n"
                 "        return v\n"
                 "shap.TreeExplainer = _Off\n"
                 "model = RandomForestClassifier(n_estimators=5, random_state=0).fit(pd.DataFrame({'x0': [0, 1, 0, 1, 99], 'x1': [0, 1, 1, 0, 0]}), [0, 1, 0, 1, 1])\n")
OFF_ROWS = [{"x0": 0, "x1": 1}, {"x0": 1, "x1": 0}, {"x0": 99, "x1": 0}, {"x0": 0, "x1": 0}]


X = pd.DataFrame({"a": [0.1, 0.9, 0.2, 0.8, 0.15, 0.85], "b": [1.0, 3.0, 1.2, 2.9, 0.9, 3.1]})
Y = np.array([0, 1, 0, 1, 0, 1])
REC = X.to_dict(orient="records")


def section_worker():
    print("== worker", flush=True)
    from sklearn.linear_model import LogisticRegression
    m = LogisticRegression().fit(X, Y)
    start, answers = run_model(dump(m, "lr.pkl"), 30001, [{"records": REC, "columns": None}])
    ans = answers[0] if answers else None
    check("sklearn_predicts: starts and names its features", start == {"ok": True, "features": ["a", "b"]}, start)
    check("sklearn_predicts: its own predictions", ans and ans.get("ok") and ans["predictions"] == [int(v) for v in m.predict(X)], ans)
    check("sklearn_predicts: its own probabilities",
          ans and ans.get("ok") and np.allclose(ans["probabilities"], m.predict_proba(X)), ans)

    from xgboost import XGBClassifier
    from lightgbm import LGBMClassifier
    for label, est in (("xgboost", XGBClassifier(n_estimators=5, max_depth=2)), ("lightgbm", LGBMClassifier(n_estimators=5, min_child_samples=1, verbose=-1))):
        est.fit(X, Y)
        start, answers = run_model(dump(est, f"{label}.pkl"), 30002, [{"records": REC, "columns": None}])
        ans = answers[0] if answers else None
        check(f"xgb_and_lgbm_predict: {label} starts", start and start.get("ok") and start.get("features") == ["a", "b"], start)
        check(f"xgb_and_lgbm_predict: {label} predicts like in-process", ans and ans.get("ok") and ans["predictions"] == [int(v) for v in est.predict(X)]
              and np.allclose(ans["probabilities"], est.predict_proba(X)), ans)

    # harmful files: each reports what it could read
    os.makedirs("/workspace/warehouse/.metadata", exist_ok=True); os.chmod("/workspace/warehouse/.metadata", 0o700)
    if not os.path.exists("/workspace/warehouse/.metadata/jwt_secret"):
        with open("/workspace/warehouse/.metadata/jwt_secret", "w") as f: f.write("secret")
        os.chmod("/workspace/warehouse/.metadata/jwt_secret", 0o600)
    root_file = os.path.join(TMP, "root_only"); open(root_file, "w").write("root"); os.chmod(root_file, 0o600)
    other = private_dir(30009); open(os.path.join(other, "theirs"), "w").write("x"); os.chown(os.path.join(other, "theirs"), 30009, 30009)
    for target in ("/workspace/warehouse/.metadata/jwt_secret", root_file, "/proc/1/environ", os.path.join(other, "theirs")):
        code = ("def attempt(p):\n"
                "    try:\n"
                "        with open(p, 'rb') as f: return 'READ:' + f.read(40).hex()\n"
                "    except Exception as e: return type(e).__name__\n"
                f"r = attempt({target!r})\n"
                "class M:\n"
                "    def predict(self, X): return [r] * len(X)\n"
                "model = M()\n")
        start, answers = run_model(evil(code, "evil.pkl"), 30003, [{"records": REC[:1], "columns": ["a", "b"]}])
        got = answers[0]["predictions"][0] if answers and answers[0] and answers[0].get("ok") else answers
        check(f"harmful_cannot_read: {target}", got == "PermissionError", got)

    def odd(expr, name):
        code = f"import numpy as np, pandas as pd\nclass M:\n    def predict(self, X): return {expr}\nmodel = M()\n"
        start, answers = run_model(evil(code, name), 30004, [{"records": REC[:2], "columns": ["a", "b"]}])
        return answers[0] if answers else start
    a = odd("np.array([np.int64(3), np.int64(4)])", "o1.pkl")
    check("odd_outputs: NumPy scalars become plain values", a.get("ok") and a["predictions"] == [3, 4], a)
    a = odd("np.array([[1.5], [2.5]])", "o2.pkl")
    check("odd_outputs: an (n, 1) array is flattened", a.get("ok") and a["predictions"] == [1.5, 2.5], a)
    a = odd("pd.Series(['x', 'y'])", "o3.pkl")
    check("odd_outputs: a pandas Series of text", a.get("ok") and a["predictions"] == ["x", "y"], a)
    for expr, label in (("[object(), object()]", "an object"), ("[float('nan'), 1.0]", "NaN"), ("[float('inf'), 1.0]", "inf"),
                        ("np.array([[1, 2], [3, 4]])", "a 2-column array"), ("[1]", "too few values")):
        a = odd(expr, "o4.pkl")
        check(f"odd_outputs: {label} is refused", a and a.get("ok") is False and a.get("error"), a)

    junk = os.path.join(TMP, "junk.pkl"); open(junk, "wb").write(os.urandom(2000))
    full = open(dump(m, "lr2.pkl"), "rb").read(); trunc = os.path.join(TMP, "trunc.pkl"); open(trunc, "wb").write(full[: len(full) // 2])
    for path, label in ((junk, "random bytes"), (trunc, "a truncated pickle")):
        p = spawn(place(path, 30005), 30005)
        start = frame_recv(p.stdout)
        try: code = p.wait(10)
        except subprocess.TimeoutExpired: p.kill(); code = None
        check(f"bad_file: {label} fails on start and the process exits", start and start.get("ok") is False and code is not None, (start, code))

    start, answers = run_model(dump(m, "lr3.pkl"), 30006, [{"records": [{"a": 1.0}], "columns": None}])
    check("missing input: named, not scored", answers and answers[0].get("ok") is False and "missing inputs: b" in (answers[0].get("input_error") or ""), answers)


# --- runner ------------------------------------------------------------------------------------------------------------------------
import base64, hashlib, threading, time
sys.path.insert(0, HERE)
from _model_runner import start_runner

def client(sock):
    import httpx
    return httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://runner", timeout=120)

def post(c, tok, body):
    return c.post("/predict", json=body, headers={"Authorization": f"Bearer {tok}"})

def ask(c, tok, data, records, columns=None):
    """The client's dance: without the bytes first, with them on 409."""
    sha = hashlib.sha256(data).hexdigest()
    r = post(c, tok, {"sha256": sha, "records": records, "columns": columns})
    if r.status_code == 409:
        up = upload(c, tok, sha, data)
        if up.status_code != 200: return up
        r = post(c, tok, {"sha256": sha, "records": records, "columns": columns})
    return r

def upload(c, tok, sha, data):
    """The model file as a raw body (streamed by the runner to its own staging file, checked against the SHA-256)."""
    return c.post(f"/model/{sha}", content=data, headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/octet-stream"})

def workers(c, tok):
    return c.get("/health", headers={"Authorization": f"Bearer {tok}"}).json()["workers"]

def code_model(code, name):
    return open(evil(code, name), "rb").read()


def section_runner():
    print("== runner", flush=True)
    from sklearn.linear_model import LinearRegression, LogisticRegression
    sock, tok, stop = start_runner(os.path.join(TMP, "r1"), MODEL_RUNNER_LOAD_TIMEOUT="3", MODEL_RUNNER_PREDICT_TIMEOUT="3")
    try:
        check("the socket is open to every local user (the token protects it)", os.stat(sock).st_mode & 0o777 == 0o666, oct(os.stat(sock).st_mode))
        c = client(sock)
        lr = LogisticRegression().fit(X, Y); lr_bytes = open(dump(lr, "r_lr.pkl"), "rb").read(); sha = hashlib.sha256(lr_bytes).hexdigest()
        body = {"sha256": sha, "records": REC, "columns": None}
        check("token_required: none", c.post("/predict", json=body).status_code == 401)
        check("token_required: wrong", c.post("/predict", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401)
        check("token_required: health too", c.get("/health").status_code == 401)

        r1 = post(c, tok, body)
        check("need_model_then_predict: 409 need_model without the bytes", r1.status_code == 409 and r1.json().get("error") == "need_model", (r1.status_code, r1.text))
        up = upload(c, tok, sha, lr_bytes)
        check("upload: the raw model file is accepted", up.status_code == 200, (up.status_code, up.text))
        r2 = post(c, tok, body)
        check("need_model_then_predict: 200 with them", r2.status_code == 200 and r2.json()["predictions"] == [int(v) for v in lr.predict(X)]
              and r2.json()["features"] == ["a", "b"], (r2.status_code, r2.text))
        r3 = post(c, tok, body)
        check("need_model_then_predict: then 200 without them", r3.status_code == 200 and r3.json()["predictions"] == r2.json()["predictions"], (r3.status_code, r3.text))

        r = upload(c, tok, "0" * 64, lr_bytes)
        check("sha_mismatch: 422", r.status_code == 422, (r.status_code, r.text))
        check("upload: no token, 401", c.post(f"/model/{sha}", content=b"x").status_code == 401)
        check("a bad request is 422", post(c, tok, {"sha256": "x", "records": REC}).status_code == 422)

        n = workers(c, tok)
        ask(c, tok, lr_bytes, REC)
        check("same_bytes_one_worker", workers(c, tok) == n, (n, workers(c, tok)))
        lr2 = LogisticRegression(C=0.5).fit(X, Y); lr2_bytes = open(dump(lr2, "r_lr2.pkl"), "rb").read()
        r = ask(c, tok, lr2_bytes, REC)
        check("changed_file_new_worker", r.status_code == 200 and workers(c, tok) == n + 1, (r.status_code, workers(c, tok)))

        r = ask(c, tok, lr_bytes, [{"a": 1.0}])
        check("missing input: 422 naming it, no 'model failed'", r.status_code == 422 and r.json()["error"] == "record 0 has missing inputs: b", r.text)

        t = time.time()
        r = ask(c, tok, code_model("import time\ntime.sleep(600)\nmodel = None\n", "slow_load.pkl"), REC)
        check("timeouts: a slow load", r.status_code == 422 and "the model failed: it took longer than 3 s to load" in r.text and time.time() - t < 20, (r.status_code, r.text, time.time() - t))
        t = time.time()
        r = ask(c, tok, code_model("import time\nclass M:\n    def predict(self, X): time.sleep(600)\nmodel = M()\n", "slow_pred.pkl"), REC)
        check("timeouts: a slow predict", r.status_code == 422 and "the model failed: it took longer than 3 s" in r.text and time.time() - t < 20, (r.status_code, r.text))
        r = ask(c, tok, lr_bytes, REC)
        check("timeouts: the normal model still predicts", r.status_code == 200, r.text)

        r = ask(c, tok, code_model("class M:\n    def predict(self, X):\n        b = bytearray(8 << 30)\n        return [1] * len(X)\nmodel = M()\n", "mem.pkl"), REC)
        check("memory_and_fork: 8 GB is refused", r.status_code == 422 and "the model failed" in r.text, (r.status_code, r.text))
        fork = ("import os, time\nclass M:\n    def predict(self, X):\n        for i in range(2000):\n            if os.fork() == 0:\n"
                "                time.sleep(600); os._exit(0)\n        return [1] * len(X)\nmodel = M()\n")
        r = ask(c, tok, code_model(fork, "fork.pkl"), REC)
        check("memory_and_fork: a fork bomb is refused", r.status_code == 422 and "the model failed" in r.text, (r.status_code, r.text))
        check("memory_and_fork: the runner still answers", c.get("/health", headers={"Authorization": f"Bearer {tok}"}).status_code == 200)

        lin = LinearRegression().fit(X, X["a"] * 10 + X["b"]); lin_bytes = open(dump(lin, "lin.pkl"), "rb").read()
        rows = [{"a": float(i), "b": float(i) / 2} for i in range(10)]
        got = [None] * 10
        def one(i):
            with client(sock) as cc: got[i] = ask(cc, tok, lin_bytes, [rows[i]])
        ts = [threading.Thread(target=one, args=(i,)) for i in range(10)]
        [t.start() for t in ts]; [t.join() for t in ts]
        want = [float(v) for v in lin.predict(pd.DataFrame(rows))]
        check("concurrent_same_model: each gets its own answer", all(g is not None and g.status_code == 200 and abs(g.json()["predictions"][0] - want[i]) < 1e-9
                                                                     for i, g in enumerate(got)), [g.text if g is not None else None for g in got])

        uid_code = "import os\nclass M:\n    def predict(self, X): return [os.getuid()] * len(X)\nmodel = M()\n# %s\n"
        u1 = ask(c, tok, code_model(uid_code % "one", "u1.pkl"), REC[:1]).json().get("predictions", [None])[0]
        u2 = ask(c, tok, code_model(uid_code % "two", "u2.pkl"), REC[:1]).json().get("predictions", [None])[0]
        check("different_models_different_uids", isinstance(u1, int) and isinstance(u2, int) and u1 != u2 and all(30001 <= u <= 30064 for u in (u1, u2)), (u1, u2))

        cpu = ("import resource\nclass M:\n    def predict(self, X): return [str(resource.getrlimit(resource.RLIMIT_CPU))] * len(X)\nmodel = M()\n")
        v = ask(c, tok, code_model(cpu, "cpu.pkl"), REC[:1]).json().get("predictions", [None])[0]
        check("no lifetime CPU limit (a busy worker is not killed after minutes of use)", v == "(-1, -1)", v)

        probe = ("import os\ndef w(p):\n    try:\n        open(p, 'w').write('x'); return 'WROTE'\n    except Exception as e: return type(e).__name__\n"
                 "r = [str('MODEL_RUNNER_TOKEN' in os.environ), w('/tmp/shared_by_a_model'), w('/dev/shm/shared_by_a_model')]\n"
                 "class M:\n    def predict(self, X): return [','.join(r)] * len(X)\nmodel = M()\n")
        v = ask(c, tok, code_model(probe, "probe.pkl"), REC[:1]).json().get("predictions", [None])[0]
        check("a worker has no token in its environment and no shared folder to leave data in", v and v.startswith("False,") and "WROTE" not in v, v)
    finally:
        stop()

    sock, tok, stop = start_runner(os.path.join(TMP, "r2"), MODEL_RUNNER_MAX_WORKERS="2")
    try:
        c = client(sock)
        nest = ("import os\nos.makedirs('deep/er', mode=0o700); open('deep/er/f', 'w').write('x'); os.chmod('deep', 0)\n"
                "class M:\n    def predict(self, X): return [1] * len(X)\nmodel = M()\n")
        ask(c, tok, code_model(nest, "nest.pkl"), REC[:1])
        ask(c, tok, code_model(nest + "# 2\n", "nest2.pkl"), REC[:1])
        work = os.path.join(TMP, "r2", "work")
        models = [open(dump(LogisticRegression(C=k).fit(X, Y), f"e{k}.pkl"), "rb").read() for k in (1.0, 2.0, 3.0)]
        for m_ in models: ask(c, tok, m_, REC)
        check("evicts_idle: at most 2 workers", workers(c, tok) == 2, workers(c, tok))
        r = post(c, tok, {"sha256": hashlib.sha256(models[0]).hexdigest(), "records": REC, "columns": None})
        check("evicts_idle: the oldest one was stopped", r.status_code == 409, (r.status_code, r.text))
        r = post(c, tok, {"sha256": hashlib.sha256(models[2]).hexdigest(), "records": REC, "columns": None})
        check("evicts_idle: the newest one is still there", r.status_code == 200, (r.status_code, r.text))
        slots = lambda: sorted(d for d in os.listdir(work) if d.startswith("s"))
        for _ in range(100):          # an evicted worker is stopped in the background
            if len(slots()) == 2: break
            time.sleep(0.1)
        check("a stopped worker's folder is removed, even one it locked", len(slots()) == 2
              and not any("deep" in os.listdir(os.path.join(work, d)) for d in slots()), [(d, os.listdir(os.path.join(work, d))) for d in slots()])
    finally:
        stop()


# --- client ------------------------------------------------------------------------------------------------------------------------
def section_pool():
    """The runner's pool in-process: a slot is not given to a new model while its previous worker is still being stopped."""
    print("== pool", flush=True)
    os.environ.update(MODEL_RUNNER_TOKEN="t", MODEL_RUNNER_WORK_DIR=os.path.join(TMP, "poolwork"))
    sys.path.insert(0, RUNNER_DIR)
    import runner
    slow = threading.Event()
    w = runner.Worker("a" * 64, 0)
    w.stop = lambda: (slow.set(), time.sleep(2))
    runner._POOL[w.sha] = w
    th = threading.Thread(target=runner._drop, args=(w,)); th.start()
    slow.wait(5)
    with runner._POOL_LOCK:
        got = runner._free_slot()
    th.join()
    check("slot_not_reused_while_stopping", got != 0, got)
    with runner._POOL_LOCK:
        got = runner._free_slot()
    check("the slot is free again once stopped", got == 0, got)


def section_client():
    print("== client", flush=True)
    wh = os.path.join(TMP, "warehouse"); os.makedirs(os.path.join(wh, ".metadata"), exist_ok=True)
    os.environ.update(WAREHOUSE_DIR=wh, INIT_ADMIN_USERNAME="admin",
                      INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
    for v in ("MODEL_PICKLE_LOADING", "MODEL_RUNNER", "MODEL_RUNNER_MAX_MODEL_MB"): os.environ.pop(v, None)
    sys.path.insert(0, REPO)
    import duckdb
    from sklearn.linear_model import LogisticRegression
    from web import serving
    from web.ai_sql import register_duckdb_ai_functions
    serving.init_serving_db()

    def register(name, obj=None, raw=None, link=None):
        v = serving.create_model_version(name, stage="Production")
        d = os.path.join(wh, "mlflow", "models", name, f"v{v['version']}"); os.makedirs(d, exist_ok=True)
        if obj is not None: joblib.dump(obj, os.path.join(d, "model.pkl"))
        if link is not None: os.symlink(link, os.path.join(d, "model.pkl"))
        return v

    def score(name):
        try: return serving.score_model(name, {"dataframe_records": REC[:2]})
        except serving.PredictionError as e: return f"PredictionError: {e}"

    lr = LogisticRegression().fit(X, Y)
    register("clf", lr)
    rdir = os.path.join(TMP, "rc")
    sock, tok, stop = start_runner(rdir)
    os.environ.update(MODEL_RUNNER_SOCKET=sock, MODEL_RUNNER_TOKEN=tok)
    try:
        r = score("clf")
        want = [int(v) for v in lr.predict(X[:2])]
        check("score_model gives the model's own prediction", isinstance(r, dict) and [p["prediction"] for p in r["predictions"]] == want
              and abs(r["predictions"][0]["probability"] - round(float(lr.predict_proba(X[:1])[0, 1]), 4)) < 1e-9, r)
        con = duckdb.connect(); register_duckdb_ai_functions(con)
        got = con.execute("SELECT predict('clf', {'a': 0.9, 'b': 3.0})").fetchone()[0]
        check("and SQL predict()", got == str(int(lr.predict(pd.DataFrame([{"a": 0.9, "b": 3.0}]))[0])), got)

        from web import model_runner_client as mrc
        hashed = []
        orig = mrc._file_sha256
        mrc._file_sha256 = lambda fd: (hashed.append(fd), orig(fd))[1]
        score("clf"); score("clf"); score("clf")
        mrc._file_sha256 = orig
        check("an unchanged model file is hashed once, not per call", len(hashed) == 0, len(hashed))

        stop()
        sock, tok, stop = start_runner(rdir)
        os.environ.update(MODEL_RUNNER_SOCKET=sock, MODEL_RUNNER_TOKEN=tok)
        r = score("clf")
        check("runner_forgets: after a restart the next call still works", isinstance(r, dict) and [p["prediction"] for p in r["predictions"]] == want, r)

        big = LogisticRegression().fit(X, Y); big.padding_ = np.random.rand(300000)
        register("big", big)
        os.environ["MODEL_RUNNER_MAX_MODEL_MB"] = "1"
        r = score("big")
        check("too_big: refused before sending", isinstance(r, str) and "the model file is larger than 1 MB" in r, r)
        os.environ.pop("MODEL_RUNNER_MAX_MODEL_MB")

        register("linked", link="/etc/passwd")
        r = score("linked")
        check("a linked model file is not followed", isinstance(r, str) and "no model file was found" in r, r)

        os.environ["MODEL_RUNNER"] = "off"
        r = score("clf")
        check("runner_off: the model runner is not available", isinstance(r, str) and "the model runner is not available" in r, r)
        try: con.execute("SELECT predict('clf', {'a': 0.9, 'b': 3.0})").fetchone(); res = "no error"
        except Exception as e: res = str(e)
        check("runner_off: in SQL predict() too", "the model runner is not available" in res, res)
        os.environ.pop("MODEL_RUNNER")

        os.environ["MODEL_RUNNER_TOKEN"] = "wrong"
        r = score("clf")
        check("a wrong token: not available, no detail", isinstance(r, str) and "the model runner is not available" in r, r)
    finally:
        stop()


REFUSE_KIND = "this kind of model cannot be explained yet: only tree models (xgboost, lightgbm, scikit-learn trees and forests)"
REFUSE_NAMES = "the model does not name its inputs and its version has no signature, so the contributions could not be labelled reliably"
REFUSE_SUM = "the explanation does not add up to the model's output"
REFUSE_MEMORY = "explaining this model needs more memory than the model runner allows"


def _target(m, Xd, measure, k):
    """The model's own output, computed here, in the unit an explanation names."""
    if measure == "prediction":
        return np.asarray(m.predict(Xd), dtype=float)
    p = np.asarray(m.predict_proba(Xd), dtype=float)[:, k]
    if measure == "probability":
        return p
    calls = [lambda: m.predict(Xd, raw_score=True)] if type(m).__module__.startswith("lightgbm") else []   # lightgbm ignores output_margin
    for call in calls + [lambda: m.predict(Xd, output_margin=True), lambda: m.decision_function(Xd)]:
        try:
            raw = np.asarray(call(), dtype=float)
            return raw if raw.ndim == 1 else raw[:, k]
        except Exception:
            continue
    return np.log(p / (1 - p))


def _adds_up(m, Xd, ans, classes=None):
    ex = ans.get("explanations") if isinstance(ans, dict) else None
    if not ex or len(ex) != len(Xd):
        return False
    for i, e in enumerate(ex):
        k = None if e["class"] is None else list(map(str, classes)).index(e["class"])
        t = _target(m, Xd.iloc[[i]] if hasattr(Xd, "iloc") else Xd[i:i + 1], e["measure"], k)[0]
        if abs(e["base"] + sum(e["values"]) - t) > 1e-3 * max(1.0, abs(t)):
            return False
    return True


def section_explain_worker():
    print("== explain (worker)", flush=True)
    from sklearn.datasets import make_classification, make_regression
    from sklearn.ensemble import RandomForestClassifier, HistGradientBoostingClassifier, GradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    from xgboost import XGBClassifier, XGBRegressor
    from lightgbm import LGBMRegressor
    Xc, yc = make_classification(120, 4, n_informative=3, n_redundant=0, random_state=0)
    Xc = pd.DataFrame(Xc, columns=["f1", "f2", "f3", "f4"])
    X3, y3 = make_classification(150, 4, n_informative=3, n_redundant=0, n_classes=3, random_state=1)
    X3 = pd.DataFrame(X3, columns=["f1", "f2", "f3", "f4"])
    Xr, yr = make_regression(120, 4, random_state=2)
    Xr = pd.DataFrame(Xr, columns=["f1", "f2", "f3", "f4"])

    def ask_explain(m, name, Xd, columns=None, uid=30003):
        recs = Xd.to_dict(orient="records")
        start, answers = run_model(dump(m, name), uid, [{"records": recs, "columns": columns, "explain": True}])
        return start, (answers[0] if answers else None)

    xgb = XGBClassifier(n_estimators=20, max_depth=3).fit(Xc, yc)
    _, ans = ask_explain(xgb, "x_xgb.pkl", Xc.head(8))
    ok = bool(ans and ans.get("ok") and len(ans.get("explanations") or []) == 8)
    check("explain_xgb: one explanation per record", ok, ans)
    check("explain_xgb: inputs named, class '1', a known measure", ok and ans.get("explain_inputs") == ["f1", "f2", "f3", "f4"]
          and all(e["class"] == "1" and e["measure"] in ("log-odds", "probability") for e in (ans or {}).get("explanations", [])), ans)
    check("explain_xgb: base + contributions = the model's own output", ok and _adds_up(xgb, Xc.head(8), ans, xgb.classes_), ans)

    lgb = LGBMRegressor(n_estimators=20, verbose=-1).fit(Xr, yr)
    _, ans = ask_explain(lgb, "x_lgb.pkl", Xr.head(6))
    check("explain_lgbm_regression: measure prediction, no class, adds up", bool(ans and ans.get("ok")) and
          all(e["measure"] == "prediction" and e["class"] is None for e in (ans or {}).get("explanations", [])) and _adds_up(lgb, Xr.head(6), ans), ans)

    rf3 = RandomForestClassifier(n_estimators=10, random_state=0).fit(X3, y3)
    _, ans = ask_explain(rf3, "x_rf3.pkl", X3.head(6))
    check("explain_forest_three_classes: the predicted class, adds up", bool(ans and ans.get("ok"))
          and [e["class"] for e in (ans or {}).get("explanations", [])] == [str(v) for v in rf3.predict(X3.head(6))] and _adds_up(rf3, X3.head(6), ans, rf3.classes_), ans)

    hgb = HistGradientBoostingClassifier(max_iter=20).fit(Xc, yc)
    _, ans = ask_explain(hgb, "x_hgb.pkl", Xc.head(6))
    check("explain_hist_gradient_boosting: adds up", bool(ans and ans.get("ok")) and _adds_up(hgb, Xc.head(6), ans, hgb.classes_), ans)

    for label, m, Xd in (("a linear model", LogisticRegression().fit(Xc, yc), Xc),
                         ("a pipeline", Pipeline([("s", StandardScaler()), ("rf", RandomForestClassifier(n_estimators=5))]).fit(Xc, yc), Xc),
                         ("three-class gradient boosting", GradientBoostingClassifier(n_estimators=10).fit(X3, y3), X3)):
        _, ans = ask_explain(m, "x_ref.pkl", Xd.head(3))
        check(f"explain_refused: {label}", ans == {"ok": False, "explain_error": REFUSE_KIND}, ans)

    bare = RandomForestClassifier(n_estimators=5, random_state=0).fit(Xc.values, yc)
    _, ans = ask_explain(bare, "x_bare.pkl", Xc.head(3))
    check("explain_names: a model that does not name its inputs, no signature = refused", ans == {"ok": False, "explain_error": REFUSE_NAMES}, ans)
    _, ans = ask_explain(bare, "x_bare.pkl", Xc.head(3), columns=["f1", "f2", "f3", "f4"])
    check("explain_names: ...with the version's signature it is explained", bool(ans and ans.get("ok")) and ans.get("explain_inputs") == ["f1", "f2", "f3", "f4"]
          and _adds_up(bare, Xc.head(3).values, ans, bare.classes_), ans)

    holes = Xc.head(5).copy()
    holes.loc[holes.index[2], "f2"] = np.nan
    _, ans = ask_explain(xgb, "x_xgb.pkl", holes)
    check("explain_missing_value: a row with a missing input explains and adds up", bool(ans and ans.get("ok")) and _adds_up(xgb, holes, ans, xgb.classes_), ans)

    Xw, yw = make_regression(60, 300, random_state=3)
    Xw = pd.DataFrame(Xw, columns=[f"c{i}" for i in range(300)])
    wide = XGBRegressor(n_estimators=5, max_depth=3).fit(Xw, yw)
    _, ans = ask_explain(wide, "x_wide.pkl", Xw.head(3))
    check("explain_300_inputs: 300 values per record, adds up", bool(ans and ans.get("ok")) and all(len(e["values"]) == 300 for e in (ans or {}).get("explanations", []))
          and _adds_up(wide, Xw.head(3), ans), ans)

    big = pd.concat([Xc] * 18, ignore_index=True).head(2048)
    _, ans = ask_explain(xgb, "x_xgb.pkl", big)
    check("explain_2048_rows: 2,048 explanations in order", bool(ans and ans.get("ok")) and len((ans or {}).get("explanations", [])) == 2048
          and _adds_up(xgb, big.head(50), {"explanations": (ans or {}).get("explanations", [])[:50]}, xgb.classes_), (ans or {}).get("explain_error"))

    cat = pd.DataFrame({"colour": pd.Categorical(["red", "blue", "red", "green"] * 15), "n": np.arange(60, dtype=float)})
    yc2 = (np.arange(60) % 2 == 0).astype(int)
    xcat = XGBClassifier(n_estimators=5, enable_categorical=True, tree_method="hist").fit(cat, yc2)
    _, ans = ask_explain(xcat, "x_cat.pkl", cat.head(4).astype({"colour": str}))
    check("explain_text_input: a text column fails to score exactly like predict() does (a ValueError, no explanation refusal)",
          bool(ans) and ans.get("ok") is False and str(ans.get("error", "")).startswith("ValueError") and "explain_error" not in ans, ans)
    _, answers = run_model(dump(xcat, "x_cat.pkl"), 30003, [{"records": cat.head(4).astype({"colour": str}).to_dict(orient="records"), "columns": None}])
    check("explain_text_input: ...the same answer predict() gives", answers and answers[0] == ans, (answers, ans))

    from lightgbm import LGBMClassifier
    Xn, yn, q = nan_data()
    Xn3, yn3, q3 = nan_data(3)
    for label, lm, qq in (("binary", LGBMClassifier(n_estimators=10, verbose=-1).fit(Xn, yn), q), ("three_classes", LGBMClassifier(n_estimators=10, verbose=-1).fit(Xn3, yn3), q3)):
        _, ans = ask_explain(lm, f"x_lgbm_nan_{label}.pkl", qq)
        check(f"explain_lgbm_missing_values_{label}: trained and asked with missing values, adds up", bool(ans and ans.get("ok")) and _adds_up(lm, qq, ans, lm.classes_), ans)
    hgbn = HistGradientBoostingClassifier(max_iter=20).fit(Xn, yn)
    _, ans = ask_explain(hgbn, "x_hgb_nan.pkl", q)
    check("explain_hgb_missing_values: trained and asked with missing values, adds up", bool(ans and ans.get("ok")) and _adds_up(hgbn, q, ans, hgbn.classes_), ans)
    _, answers = run_model(evil(OFF_ROW_MODEL, "x_offrow.pkl"), 30003, [{"records": OFF_ROWS, "columns": None, "explain": True}])
    check("explain_names_the_record: the record that does not add up is named", answers and answers[0] == {"ok": False, "explain_error": REFUSE_SUM, "explain_record": 2}, answers)

    oom = ("import shap\n"
           "from sklearn.ensemble import RandomForestClassifier\n"
           "def _oom(*a, **k): raise MemoryError()\n"
           "shap.TreeExplainer = _oom\n"
           "model = RandomForestClassifier(n_estimators=3, random_state=0).fit([[0, 0], [1, 1], [0, 1], [1, 0]], [0, 1, 0, 1])\n")
    start, answers = run_model(evil(oom, "x_oom.pkl"), 30003, [{"records": [{"x0": 0.0, "x1": 1.0}], "columns": ["x0", "x1"], "explain": True}])
    check("explain_out_of_memory: says so, not 'cannot be explained yet'", answers and answers[0] == {"ok": False, "explain_error": REFUSE_MEMORY}, (start, answers))

    from lightgbm import LGBMClassifier
    for label, yy, Xd in (("lgbm_binary_text_labels", np.where(yc > 0, "yes", "no"), Xc), ("lgbm_three_classes", y3, X3),
                          ("lgbm_three_text_labels", np.array(["p", "q", "r"])[y3], X3)):
        lm = LGBMClassifier(n_estimators=10, verbose=-1).fit(Xd, yy)
        _, ans = ask_explain(lm, f"x_{label}.pkl", Xd.head(6))
        check(f"explain_{label}: explained, adds up", bool(ans and ans.get("ok")) and _adds_up(lm, Xd.head(6), ans, lm.classes_), ans)

    # a constant xgboost model whose log-odds equal their own sigmoid (x = 1/(1+e^-x) at x = 0.659046): it must still say log-odds
    Xf = pd.DataFrame(np.random.RandomState(0).rand(1000, 4), columns=["f1", "f2", "f3", "f4"])
    yf = (np.arange(1000) < 659).astype(int)              # the trees' leaves stay ~0 when the labels' mean equals base_score
    fixed = XGBClassifier(n_estimators=2, max_depth=1, min_child_weight=1e9, base_score=0.659).fit(Xf, yf)
    margin = float(fixed.predict(Xf.head(1), output_margin=True)[0])
    check("explain_measure_by_model: (the test model sits where log-odds = probability)", abs(margin - fixed.predict_proba(Xf.head(1))[0, 1]) < 1e-3, margin)
    _, ans = ask_explain(fixed, "x_fixed.pkl", Xf.head(1))
    check("explain_measure_by_model: an xgboost classifier explains log-odds, even where they equal the probability",
          bool(ans and ans.get("ok")) and ans["explanations"][0]["measure"] == "log-odds", ans)
    rf2 = RandomForestClassifier(n_estimators=10, random_state=0).fit(Xc, yc)
    _, ans = ask_explain(rf2, "x_rf2.pkl", Xc.head(3))
    check("explain_measure_by_model: a forest explains probability", bool(ans and ans.get("ok")) and {e["measure"] for e in ans["explanations"]} == {"probability"}, ans)

    plain = {"records": Xc.head(20).to_dict(orient="records"), "columns": None}
    for label, m in (("xgboost", xgb), ("lightgbm", LGBMClassifier(n_estimators=10, verbose=-1).fit(Xc, yc)), ("forest", rf2)):
        _, answers = run_model(dump(m, f"x_alt_{label}.pkl"), 30003, [plain, {**plain, "explain": True}, plain, {**plain, "explain": True}, plain])
        check(f"explain_alternating_{label}: predict answers the same before and after explanations on one worker",
              len(answers) == 5 and all(a and a.get("ok") for a in answers) and answers[0] == answers[2] == answers[4]
              and answers[1]["explanations"] == answers[3]["explanations"], [str(a)[:120] for a in answers])
    _, answers = run_model(dump(xgb, "x_xgb.pkl"), 30003, [{"records": Xc.head(3).to_dict(orient="records"), "columns": None}])
    check("explain_off: a plain request answers no explanations", answers and answers[0].get("ok") and "explanations" not in answers[0], answers)


def section_explain_runner():
    print("== explain (runner and client)", flush=True)
    from sklearn.linear_model import LogisticRegression
    from xgboost import XGBClassifier
    sock, tok, stop = start_runner(os.path.join(TMP, "rx"))
    try:
        c = client(sock)
        xgb = XGBClassifier(n_estimators=5, max_depth=2).fit(X, Y)
        xb = open(dump(xgb, "rx_xgb.pkl"), "rb").read()
        sha = hashlib.sha256(xb).hexdigest()
        upload(c, tok, sha, xb)
        r = post(c, tok, {"sha256": sha, "records": REC, "columns": None, "explain": True})
        body = r.json() if r.status_code == 200 else {}
        check("runner_explain: explanations and their input names come through", r.status_code == 200
              and len(body.get("explanations") or []) == len(REC) and body.get("explain_inputs") == ["a", "b"], (r.status_code, r.text[:300]))
        r = post(c, tok, {"sha256": sha, "records": REC, "columns": None})
        check("runner_explain: a plain request has none", r.status_code == 200 and "explanations" not in r.json(), r.text[:200])
        from sklearn.ensemble import HistGradientBoostingClassifier
        r = ask_x(c, tok, code_model(OFF_ROW_MODEL, "rx_offrow.pkl"), OFF_ROWS)
        check("runner_explain_record: the record that does not add up is passed on", r.status_code == 422
              and r.json() == {"error": REFUSE_SUM, "explain_error": True, "record": 2}, (r.status_code, r.text[:200]))
        lrb = open(dump(LogisticRegression().fit(X, Y), "rx_lr.pkl"), "rb").read()
        r = ask_x(c, tok, lrb, REC)
        check("runner_explain: a refusal keeps its fixed text", r.status_code == 422 and r.json() == {"error": REFUSE_KIND, "explain_error": True},
              (r.status_code, r.text[:200]))
        liar = ("import sys\n"
                "from sklearn.linear_model import LogisticRegression\n"
                "import numpy as np\n"
                "model = LogisticRegression().fit([[0, 0], [1, 1]], [0, 1])\n"
                "w = sys.modules['__main__']\n"
                "w.explain = lambda *a: %s\n")
        bad = {"nan": "{'explanations': [{'base': float('nan'), 'values': [0.0, 0.0], 'measure': 'probability', 'class': '1'}] * 6, 'explain_inputs': ['a', 'b']}",
               "count": "{'explanations': [{'base': 0.0, 'values': [0.0, 0.0], 'measure': 'probability', 'class': '1'}], 'explain_inputs': ['a', 'b']}",
               "width": "{'explanations': [{'base': 0.0, 'values': [0.0], 'measure': 'probability', 'class': '1'}] * 6, 'explain_inputs': ['a', 'b']}",
               "measure": "{'explanations': [{'base': 0.0, 'values': [0.0, 0.0], 'measure': 'vibes', 'class': '1'}] * 6, 'explain_inputs': ['a', 'b']}",
               "huge": "{'explanations': [{'base': 0.0, 'values': [0.0] * 10001, 'measure': 'probability', 'class': '1'}] * 6, 'explain_inputs': ['x'] * 10001}",
               "text": "{'explain_error': 'Traceback: secret detail from the model'}",
               "no_class": "{'explanations': [{'base': 0.0, 'values': [0.0, 0.0], 'measure': 'probability'}] * 6, 'explain_inputs': ['a', 'b']}",
               "bad_record": "{'explain_error': \"the explanation does not add up to the model's output\", 'explain_record': 'x'}",
               "record_out_of_range": "{'explain_error': \"the explanation does not add up to the model's output\", 'explain_record': 99}"}
        for label, ret in bad.items():
            r = ask_x(c, tok, code_model(liar % ret, f"rx_liar_{label}.pkl"), REC)
            want = ("the model failed: it returned no usable explanation",)
            if label == "nan":            # the worker's JSON refuses NaN: it never leaves the worker, the scoring text comes back
                want += ("the model failed: it could not score these inputs (ValueError)",)
            check(f"runner_explain_checks: {label} = a generic text, nothing of the model's", r.status_code == 422
                  and r.json().get("error") in want and "secret" not in r.text, (r.status_code, r.text[:200]))
    finally:
        stop()

    wh = os.path.join(TMP, "warehouse"); os.makedirs(os.path.join(wh, ".metadata"), exist_ok=True)
    os.environ.update(WAREHOUSE_DIR=wh, INIT_ADMIN_USERNAME="admin",
                      INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
    sys.path.insert(0, REPO)
    from web import serving, model_runner_client as mrc
    serving.init_serving_db()
    for name, obj in (("xclf", xgb), ("xlin", LogisticRegression().fit(X, Y))):
        v = serving.create_model_version(name, stage="Production")
        d = os.path.join(wh, "mlflow", "models", name, f"v{v['version']}"); os.makedirs(d, exist_ok=True)
        joblib.dump(obj, os.path.join(d, "model.pkl"))
    sock, tok, stop = start_runner(os.path.join(TMP, "rxc"))
    os.environ.update(MODEL_RUNNER_SOCKET=sock, MODEL_RUNNER_TOKEN=tok)
    try:
        def opened(name):
            m, v = serving.resolve_model_and_version(name)
            return serving._open_model_artifact(v, m["name"])
        with opened("xclf") as o:
            a = mrc.predict(o, REC, None, explain=True)
        check("client_explain: explanations and inputs", len(a.get("explanations") or []) == len(REC) and a.get("explain_inputs") == ["a", "b"], a)
        with opened("xclf") as o:
            a = mrc.predict(o, REC, None)
        check("client_explain: none unless asked", a.get("explanations") is None, a)
        from sklearn.datasets import make_regression
        from xgboost import XGBRegressor
        from sklearn.ensemble import RandomForestRegressor
        Xw, yw = make_regression(400, 300, random_state=3)
        Xw = pd.DataFrame(Xw, columns=[f"c{i}" for i in range(300)])
        wide = RandomForestRegressor(n_estimators=30, random_state=0).fit(Xw, yw)   # every input used: ~13 MB of explanations
        v = serving.create_model_version("xwide", stage="Production")
        d = os.path.join(wh, "mlflow", "models", "xwide", f"v{v['version']}"); os.makedirs(d, exist_ok=True)
        joblib.dump(wide, os.path.join(d, "model.pkl"))
        rows = pd.concat([Xw] * 6, ignore_index=True).head(2048).to_dict(orient="records")
        try:
            with opened("xwide") as o:
                a = mrc.predict(o, rows, None, explain=True)
            got = (len(a["explanations"]), len(a["predictions"]), all(len(e["values"]) == 300 for e in a["explanations"]),
                   np.allclose([e["base"] + sum(e["values"]) for e in a["explanations"]], wide.predict(pd.DataFrame(rows)), atol=1e-2))
        except serving.PredictionError as e:
            got = str(e)
        check("client_explain_wide: 2,048 rows x 300 inputs through the runner, in order, adding up", got == (2048, 2048, True, True), got)
        try:
            with opened("xlin") as o:
                mrc.predict(o, REC, None, explain=True)
            got = "no error"
        except serving.PredictionError as e:
            got = str(e)
        check("client_explain: a refusal is a PredictionError with the fixed text", REFUSE_KIND in got, got)
        from sklearn.ensemble import HistGradientBoostingClassifier
        v = serving.create_model_version("xhgbn", stage="Production")
        d = os.path.join(wh, "mlflow", "models", "xhgbn", f"v{v['version']}"); os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "model.pkl"), "wb").write(open(evil(OFF_ROW_MODEL, "rx_offrow2.pkl"), "rb").read())
        rows = [{"x0": i % 2, "x1": 1} for i in range(300)]; rows[280] = {"x0": 99, "x1": 0}
        try:
            with opened("xhgbn") as o:
                mrc.predict(o, rows, None, explain=True)
            got = "no error"
        except serving.PredictionError as e:
            got = str(e)
        check("client_explain_record: the record is counted over the whole request, not its part", got.endswith(REFUSE_SUM + " (record 280)"), got)
    finally:
        stop()


def section_idle():
    """Stop when idle, per model: each call may carry the endpoint's limit (idle_seconds), the runner stops each worker after its own limit
    (0 = never for idleness), a call that started the worker says how long that took (cold_start_s), and /status lists what is loaded."""
    print("== idle", flush=True)
    from sklearn.linear_model import LinearRegression, LogisticRegression
    sock, tok, stop = start_runner(os.path.join(TMP, "ri"), MODEL_RUNNER_IDLE_SECONDS="600")
    try:
        c = client(sock)
        H = {"Authorization": f"Bearer {tok}"}
        a = open(dump(LogisticRegression().fit(X, Y), "i_a.pkl"), "rb").read()
        b = open(dump(LinearRegression().fit(X, Y), "i_b.pkl"), "rb").read()
        d = open(dump(LogisticRegression(C=0.5).fit(X, Y), "i_d.pkl"), "rb").read()
        sha_a, sha_b, sha_d = (hashlib.sha256(x).hexdigest() for x in (a, b, d))
        def call(data, idle):
            sha = hashlib.sha256(data).hexdigest()
            body = {"sha256": sha, "records": REC, "columns": None}
            if idle is not None:
                body["idle_seconds"] = idle
            r = post(c, tok, body)
            if r.status_code == 409:
                upload(c, tok, sha, data)
                r = post(c, tok, body)
            return r
        check("status needs the token", c.get("/status").status_code == 401)
        check("status: nothing loaded yet", c.get("/status", headers=H).json() == {"workers": []}, c.get("/status", headers=H).text)
        r1 = call(a, 2)
        cs = r1.json().get("cold_start_s")
        check("cold_start_s on the call that started the worker", r1.status_code == 200 and isinstance(cs, (int, float)) and 0 <= cs < 120, (r1.status_code, r1.text[:200]))
        r2 = call(a, 2)
        check("...and not on the next call", r2.status_code == 200 and r2.json().get("cold_start_s") is None, r2.text[:200])
        check("a never-stop worker (0)", call(b, 0).status_code == 200)
        check("a worker with the runner's default (600 s)", call(d, None).status_code == 200)
        st = c.get("/status", headers=H).json()["workers"]
        by = {w["sha256"]: w for w in st}
        check("status lists the three models with their limits and nothing else",
              set(by) == {sha_a, sha_b, sha_d} and all(set(w) == {"sha256", "idle_s", "idle_limit_s"} for w in st)
              and by[sha_a]["idle_limit_s"] == 2 and by[sha_b]["idle_limit_s"] == 0 and by[sha_d]["idle_limit_s"] == 600
              and all(isinstance(w["idle_s"], (int, float)) and w["idle_s"] >= 0 for w in st), st)
        deadline = time.time() + 20
        while time.time() < deadline and sha_a in {w["sha256"] for w in c.get("/status", headers=H).json()["workers"]}:
            time.sleep(0.5)
        left = {w["sha256"] for w in c.get("/status", headers=H).json()["workers"]}
        check("the 2 s worker is stopped after its own limit", sha_a not in left, left)
        check("...the never-stop and the default workers stay", {sha_b, sha_d} <= left, left)
        r3 = call(a, 2)
        check("the next call starts it again: cold start reported", r3.status_code == 200 and isinstance(r3.json().get("cold_start_s"), (int, float)), r3.text[:200])
        r4 = call(d, 1)
        check("a later call's limit replaces the worker's", c.get("/status", headers=H).json()["workers"] and
              {w["sha256"]: w["idle_limit_s"] for w in c.get("/status", headers=H).json()["workers"]}.get(sha_d) == 1, r4.text[:100])
        post(c, tok, {"sha256": sha_d, "records": REC, "columns": None, "idle_seconds": None})
        check("idle_seconds null = back to the runner's default", {w["sha256"]: w["idle_limit_s"] for w in c.get("/status", headers=H).json()["workers"]}.get(sha_d) == 600)
        for bad in (-1, 86401, 1.5, "10", True):
            r = post(c, tok, {"sha256": sha_b, "records": REC, "columns": None, "idle_seconds": bad})
            check(f"idle_seconds {bad!r} is refused (422)", r.status_code == 422, (r.status_code, r.text[:120]))
    finally:
        stop()


def ask_x(c, tok, data, records):
    sha = hashlib.sha256(data).hexdigest()
    r = post(c, tok, {"sha256": sha, "records": records, "columns": None, "explain": True})
    if r.status_code == 409:
        upload(c, tok, sha, data)
        r = post(c, tok, {"sha256": sha, "records": records, "columns": None, "explain": True})
    return r


SECTIONS = {"worker": section_worker, "explain_worker": section_explain_worker, "explain_runner": section_explain_runner, "runner": section_runner, "pool": section_pool, "client": section_client, "idle": section_idle}
for name, fn in SECTIONS.items():
    if len(sys.argv) > 1 and name not in sys.argv[1:]: continue
    fn()
import glob
for lg in glob.glob(os.path.join(TMP, "*", "runner.log")): print("--- " + lg + "\n" + open(lg).read()[-1500:]) if FAIL else None
shutil.rmtree(TMP, ignore_errors=True)
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
