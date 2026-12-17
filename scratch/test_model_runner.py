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


SECTIONS = {"worker": section_worker, "runner": section_runner, "pool": section_pool, "client": section_client}
for name, fn in SECTIONS.items():
    if len(sys.argv) > 1 and name not in sys.argv[1:]: continue
    fn()
import glob
for lg in glob.glob(os.path.join(TMP, "*", "runner.log")): print("--- " + lg + "\n" + open(lg).read()[-1500:]) if FAIL else None
shutil.rmtree(TMP, ignore_errors=True)
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
