#!/usr/bin/env python3
"""Model functions (predict, predict_score, ai_predict, ai_score, ai_classify, ai_explain, ai_query) in notebooks: the studio scores
many calls at once (`ai_sql.apply`, `POST /api/kernel/model-functions`, reachable with the kernel API token and from the sandbox),
and `web/kernel_model_functions.py` registers vectorised functions of the same names in a kernel, one studio call per vector.
    ci/run_test.sh model_functions_notebooks
Throwaway warehouse, real scikit-learn models through the model runner (as scratch/test_honest_predictions.py), the two demo models."""
import json, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="mfnb_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "MODEL_PICKLE_LOADING"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import joblib, numpy as np, pandas as pd  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sklearn.linear_model import LinearRegression, LogisticRegression  # noqa: E402
from web import ai_sql, auth, experiments, kernel_api_token, sandbox_client, serving  # noqa: E402
import web.app as app_module  # noqa: E402

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def err(fn, *a):
    try:
        fn(*a); return ""
    except Exception as e:
        return str(e)

experiments.init_experiments_db(); serving.init_serving_db()
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
C = TestClient(app_module.app, client=("203.0.113.7", 50000))
C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))

def model(name, obj):
    v = serving.create_model_version(name, stage="Production")
    d = f"{WH}/mlflow/models/{name}/v{v['version']}"; os.makedirs(d, exist_ok=True)
    joblib.dump(obj, f"{d}/model.pkl")
X = pd.DataFrame({"a": [0.0, 1.0, 2.0, 10.0, 11.0, 12.0], "b": [1.0, 0.0, 1.0, 0.0, 1.0, 0.0]})
y = np.array([0, 0, 0, 1, 1, 1])
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _model_runner import start_runner  # noqa: E402
_sock, _tok, stop_runner = start_runner(f"{TMP}/runner")
os.environ.update(MODEL_RUNNER_SOCKET=_sock, MODEL_RUNNER_TOKEN=_tok)
model("clf", LogisticRegression().fit(X, y))
model("reg", LinearRegression().fit(X, X["a"] * 2 + X["b"]))
R1, R2 = {"a": 11.0, "b": 1.0}, {"a": 0.0, "b": 1.0}
TURN = {"tenure_years": 0.5, "salary": 40000, "satisfaction_score": 0.2, "overtime_hours": 20}

calls = []
_real_score = serving.score_model
def _counting(*a, **k):
    calls.append(a[0]); return _real_score(*a, **k)
serving.score_model = _counting

try:
    print("apply: the SQL editor's rules, many calls at once")
    calls.clear()
    out = ai_sql.apply("predict", [("clf", R1), ("clf", R2)])
    check("two rows of one model: one value each", out == ["1", "0"], out)
    check("...scored with ONE call", calls == ["clf"], calls)
    check("...the same as the scalar function", out == [ai_sql.predict_scalar("clf", R1), ai_sql.predict_scalar("clf", R2)])
    calls.clear()
    out = ai_sql.apply("predict_score", [("clf", R1), ("reg", R1), ("clf", R2)])
    want = [ai_sql.predict_score_scalar("clf", R1), ai_sql.predict_score_scalar("reg", R1), ai_sql.predict_score_scalar("clf", R2)]
    check("two models mixed: each row by its own model, in order", out == want, (out, want))
    check("...one call per model", sorted(calls[:2]) == ["clf", "reg"] and len(calls) == 2 + 3, calls)
    calls.clear()
    check("a NULL model or NULL features give NULL", ai_sql.apply("predict", [("clf", None), (None, R1)]) == [None, None])
    check("...without scoring anything", calls == [], calls)
    out = ai_sql.apply("predict", [("clf", "{'a': 11.0, 'b': 1.0}"), ("clf", '{"a": 11.0, "b": 1.0}')])
    check("features as struct text or JSON text", out == ["1", "1"], out)
    e1 = err(ai_sql.apply, "ai_explain", [("employee_turnover_predictor", TURN)])
    check("ai_explain on a demo model: the SQL editor's refusal", e1 and "nothing to explain" in e1 and e1 == err(ai_sql.ai_explain_scalar, "employee_turnover_predictor", TURN), e1)
    for f in ("predict", "predict_score", "ai_predict", "ai_score", "ai_classify", "ai_explain", "ai_query"):
        a, s = err(ai_sql.apply, f, [("clf", R1)]) or ai_sql.apply(f, [("clf", R1)]), None
        try:
            s = getattr(ai_sql, f"{f}_scalar")("clf", R1)
        except Exception as e:
            s = str(e)
        check(f"{f}: apply gives what the SQL editor gives", a == [s] or a == s, (a, s))
    e1, e2 = err(ai_sql.apply, "predict", [("clf", {"a": 11.0})]), err(ai_sql.predict_scalar, "clf", {"a": 11.0})
    check("a missing input fails with the SQL editor's text", e1 and e1 == e2, (e1, e2))
    e1 = err(ai_sql.apply, "ai_query", [("summarise this", "x")])
    check("ai_query with a text that is no model: the 'does not call an LLM' error", "does not call an LLM" in e1, e1)
    e1 = err(ai_sql.apply, "predict_score", [("employee_turnover_predictor", TURN)])
    check("predict_score on a demo model is refused as in the SQL editor", e1 and e1 == err(ai_sql.predict_score_scalar, "employee_turnover_predictor", TURN), e1)
    out = ai_sql.apply("predict", [("employee_turnover_predictor", TURN)])
    check("predict on a demo model is marked DEMO", out and str(out[0]).startswith("DEMO: "), out)
    check("an unknown function is a ValueError", "unknown" in err(ai_sql.apply, "drop_table", [("clf", R1)]).lower())
    check("FUNCTIONS names the seven with their types", ai_sql.FUNCTIONS == {"predict": "VARCHAR", "predict_score": "DOUBLE", "ai_predict": "VARCHAR",
          "ai_score": "DOUBLE", "ai_classify": "VARCHAR", "ai_explain": "VARCHAR", "ai_query": "VARCHAR"}, getattr(ai_sql, "FUNCTIONS", None))

    print("SQL the studio rewrites keeps predict() (sqlglot read it as BigQuery's ML.PREDICT and wrote PREDICT(MODEL ...))")
    import sqlglot  # noqa: E402
    import web.governance  # noqa: E402,F401
    ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    LATE_SCRIPT = """
import sys, importlib.util, sqlglot
sys.path.insert(0, %r)
q = "select predict('m', {'a': 1}) as p"
qs = "select predict('m', named_struct('a', 1)) as p"
qb = "SELECT * FROM ML.PREDICT(MODEL `m`, (SELECT 1 AS a))"
sqlglot.parse_one(q, read="duckdb").sql("duckdb"); sqlglot.parse_one(qs, read="spark").sql("spark"); sqlglot.parse_one(qb, read="bigquery").sql("bigquery")
from sqlframe.duckdb import DuckDBSession
import duckdb; c = duckdb.connect(); s = DuckDBSession(conn=c); s.sql("select 1 as x").collect()
if sys.argv[1] == "studio":
    import web.governance
else:
    spec = importlib.util.spec_from_file_location("k", %r); k = importlib.util.module_from_spec(spec); spec.loader.exec_module(k)
print("D", sqlglot.parse_one(q, read="duckdb").sql("duckdb"))
print("S", sqlglot.parse_one(qs, read="spark").sql("spark"))
c.create_function("predict", lambda m, x: str(x), ["VARCHAR", "VARCHAR"], "VARCHAR")
print("F", s.sql("select predict('m', 'x') as p").collect())
print("B", sqlglot.parse_one(qb, read="bigquery").sql("bigquery"))
""" % (ROOT_DIR, os.path.join(ROOT_DIR, "web", "kernel_model_functions.py"))
    for src, want in (("select predict('m', {'a': 1}) from t", "SELECT PREDICT('m', {'a': 1}) FROM t"),
                      ("select predict(m, x) as p from t where predict(m, x) = '1'", "SELECT PREDICT(m, x) AS p FROM t WHERE PREDICT(m, x) = '1'")):
        got = sqlglot.parse_one(src, read="duckdb").sql("duckdb")
        check(f"rewritten predict() stays a plain call: {want}", got == want, got)

    # The correction must also hold when sqlglot already wrote SQL before it was loaded: sqlglot 30 caches each generator's
    # dispatch table at first use (_DISPATCH_CACHE), and both shims make their SQLFrame session before the model functions load.
    import subprocess  # noqa: E402
    for who in ("studio", "kernel"):
        r = subprocess.run([sys.executable, "-c", LATE_SCRIPT, who], capture_output=True, text=True)
        out = r.stdout + r.stderr[-600:]
        check(f"{who}: predict() stays a plain call in DuckDB SQL written after the correction loads late", "D SELECT PREDICT('m', {'a': 1}) AS p" in out, out)
        check(f"{who}: ...and in Spark SQL (SQLFrame's spark.sql)", "S SELECT PREDICT('m', STRUCT(1 AS a)) AS p" in out, out)
        check(f"{who}: ...and a SQLFrame session made BEFORE the correction runs predict()", "F [Row(p='x')]" in out, out)
        check(f"{who}: BigQuery keeps its own ML.PREDICT form", "B SELECT * FROM ML.PREDICT(MODEL `m`, (SELECT 1 AS a))" in out, out)

    print("the route")
    post = lambda body, cl=C, **kw: cl.post("/api/kernel/model-functions", json=body, **kw)
    r = post({"function": "predict", "calls": [["clf", R1], ["clf", R2], [None, R1]]})
    check("a signed-in user gets the values", r.status_code == 200 and r.json() == {"values": ["1", "0", None]}, (r.status_code, r.text))
    r = post({"function": "predict", "calls": [["clf", {"a": 11.0}]]})
    check("an error is 422 with the SQL editor's text", r.status_code == 422 and r.json().get("detail") == err(ai_sql.predict_scalar, "clf", {"a": 11.0}), (r.status_code, r.text))
    for label, body in (("an unknown function", {"function": "drop_table", "calls": [["clf", R1]]}),
                        ("calls that are no list", {"function": "predict", "calls": "x"}),
                        ("a call that is no pair", {"function": "predict", "calls": [["clf"]]}),
                        ("more than 5,000 calls", {"function": "predict", "calls": [["clf", R1]] * 5001})):
        r = post(body)
        check(f"{label} is 400", r.status_code == 400, (r.status_code, r.text[:200]))
    anon = TestClient(app_module.app, client=("203.0.113.7", 50000))
    check("without a session: 401", post({"function": "predict", "calls": [["clf", R1]]}, cl=anon).status_code == 401)
    tok = {"Authorization": "Bearer " + kernel_api_token.mint("admin")}
    r = post({"function": "predict", "calls": [["clf", R1]]}, cl=anon, headers=tok)
    check("a kernel's API token is accepted", r.status_code == 200 and r.json() == {"values": ["1"]}, (r.status_code, r.text))
    r = anon.post("/api/models/clf/score", json={"dataframe_records": [R1]}, headers=tok)
    check("...but still nowhere else (the scoring route itself)", r.status_code == 401, (r.status_code, r.text[:200]))
    real_peer = sandbox_client.is_sandbox_peer
    sandbox_client.is_sandbox_peer = lambda ip: ip == "172.30.0.5"
    try:
        sb = TestClient(app_module.app, client=("172.30.0.5", 40000))
        r = sb.post("/api/kernel/model-functions", json={"function": "predict", "calls": [["clf", R1]]}, headers=tok)
        check("a sandboxed kernel reaches the route", r.status_code == 200 and r.json() == {"values": ["1"]}, (r.status_code, r.text))
        rc = sb.get("/api/catalogs", headers=tok)
        check("...and still no other studio route", rc.status_code in (401, 403), (rc.status_code, rc.text[:200]))
    finally:
        sandbox_client.is_sandbox_peer = real_peer
finally:
    serving.score_model = _real_score

print("in a kernel: web/kernel_model_functions.py against a live studio")
import datetime, decimal, importlib.util, threading, time  # noqa: E402
import duckdb, requests, uvicorn  # noqa: E402
PORT = 18000 + os.getpid() % 1000
server = uvicorn.Server(uvicorn.Config(app_module.app, host="127.0.0.1", port=PORT, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
deadline = time.time() + 180          # the studio's start (databases, background loops) took over 20 s on a busy gate machine
while True:
    try:
        if requests.get(f"http://127.0.0.1:{PORT}/healthz", timeout=1).ok: break
    except requests.RequestException: pass
    if time.time() > deadline:
        check("the live studio started (within 180 s)", False); sys.exit(1)
    time.sleep(0.2)
HOME = f"{TMP}/kernelhome"; os.makedirs(HOME)
with open(f"{HOME}/.dkw_api_token", "w") as fh: fh.write(kernel_api_token.mint("admin"))
os.environ.update(HOME=HOME, DKW_KERNEL_API_URL=f"http://127.0.0.1:{PORT}")
spec = importlib.util.spec_from_file_location("kmf", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "kernel_model_functions.py"))
kmf = importlib.util.module_from_spec(spec); spec.loader.exec_module(kmf)
k = duckdb.connect(); kmf.register(k)
seen = []
_real_apply = ai_sql.apply
def _recording(function, calls):
    seen.append((function, list(calls))); return _real_apply(function, calls)
ai_sql.apply = _recording
def q(sql):
    try: return True, k.execute(sql).fetchall()
    except Exception as e: return False, str(e)
try:
    check("predict on plain values", q("SELECT predict('clf', {'a': 11.0, 'b': 1.0})") == (True, [("1",)]), q("SELECT predict('clf', {'a': 11.0, 'b': 1.0})"))
    ok, rows = q("SELECT predict_score('clf', {'a': 11.0, 'b': 1.0})")
    check("predict_score is a DOUBLE with the studio's value", ok and isinstance(rows[0][0], float) and abs(rows[0][0] - ai_sql.predict_score_scalar("clf", R1)) < 1e-9, rows)
    seen.clear()
    ok, rows = q("SELECT predict('clf', {'a': (i % 13)::DOUBLE, 'b': (i % 2)::DOUBLE}) AS p FROM range(5000) t(i) ORDER BY i")
    want = _real_apply("predict", [("clf", {"a": float(i % 13), "b": float(i % 2)}) for i in range(5000)])
    check("5,000 rows of a STRUCT column: the studio's values, in order", ok and [r[0] for r in rows] == want, (ok, str(rows)[:200]))
    check("...in a few batches, never one call per row", 1 <= len(seen) <= 5 and sum(len(c) for _, c in seen) == 5000, [len(c) for _, c in seen])
    seen.clear()
    ok, rows = q("SELECT predict('clf', {'a': 11.0::DECIMAL(10,2), 'b': 1.0, 'd': DATE '2026-01-02', 't': TIMESTAMP '2026-01-02 03:04:05'})")
    sent = seen[0][1][0][1] if seen else {}
    check("a DECIMAL arrives as a number, a DATE and a TIMESTAMP as ISO text", isinstance(sent.get("a"), float) and sent.get("d") == "2026-01-02"
          and str(sent.get("t", "")).startswith("2026-01-02T03:04:05"), (sent, rows))
    ok, rows = q("SELECT m, predict_score(m, {'a': 11.0, 'b': 1.0}) FROM (VALUES ('clf'), ('reg'), ('clf')) v(m)")
    check("a model-name column: each row by its own model", ok and [r[1] for r in rows] == [ai_sql.predict_score_scalar(m, R1) for m in ("clf", "reg", "clf")], rows)
    ok, rows = q("SELECT predict(m, f) FROM (VALUES ('clf', {'a': 11.0, 'b': 1.0}), (NULL, {'a': 1.0, 'b': 1.0}), ('clf', NULL)) v(m, f)")
    check("NULL model or features give NULL, the other rows are scored", ok and [r[0] for r in rows] == ["1", None, None], rows)
    seen.clear()
    check("...and a vector of NULLs calls nothing", q("SELECT predict(NULL::VARCHAR, NULL::VARCHAR)") == (True, [(None,)]) and seen == [], seen)
    df = pd.DataFrame({"a": [11.0, 0.0], "b": [1.0, 1.0]})
    k.register("df_view", df)
    ok, rows = q("SELECT predict('clf', {'a': a, 'b': b}) FROM df_view")
    check("a DataFrame is scored", ok and [r[0] for r in rows] == ["1", "0"], rows)
    ok, rows = q("SELECT predict('clf', '{\"a\": 11.0, \"b\": 1.0}')")
    check("features as JSON text", ok and rows == [("1",)], rows)
    ok, msg = q("SELECT predict('clf', {'a': 11.0})")
    check("a missing input fails the query with the SQL editor's text", not ok and err(ai_sql.predict_scalar, "clf", {"a": 11.0}) in msg, msg)
    ok, msg = q("SELECT ai_query('summarise this text', 'x')")
    check("ai_query never calls an LLM from a notebook", not ok and "does not call an LLM" in msg, msg)
    for f, typ in ai_sql.FUNCTIONS.items():
        ok, rows = q(f"SELECT typeof({f}('employee_turnover_predictor', NULL::VARCHAR))")
        check(f"{f} exists in the kernel as {typ}", ok and rows == [(typ,)], rows)
finally:
    ai_sql.apply = _real_apply
    server.should_exit = True

stop_runner()
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
