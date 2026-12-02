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
                            user=uid, group=uid, extra_groups=[], env={}, cwd=os.path.dirname(path), preexec_fn=_limits)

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


SECTIONS = {"worker": section_worker}
for name, fn in SECTIONS.items():
    if len(sys.argv) > 1 and name not in sys.argv[1:]: continue
    fn()
shutil.rmtree(TMP, ignore_errors=True)
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
