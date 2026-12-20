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

stop_runner()
print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
