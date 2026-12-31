#!/usr/bin/env python3
"""Stop idle model endpoints (docs/superpowers/specs/2026-12-31-idle-model-endpoints-design.md): a paused endpoint refuses every call
(the score route, SQL, the notebooks' model functions), an endpoint's own idle limit reaches the model runner, a call that started the
model says how long that took, and the model's answer says whether its model is loaded. Throwaway warehouse, a real model runner."""
import os, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="idleep_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "MODEL_RUNNER"): os.environ.pop(v, None)
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, ".."))); sys.path.insert(0, HERE)
import duckdb, joblib, numpy as np, pandas as pd
from fastapi.testclient import TestClient
from sklearn.linear_model import LogisticRegression
from web import ai_sql, auth, experiments, serving, model_runner_client
import web.app as app_module
from _model_runner import start_runner

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

experiments.init_experiments_db(); serving.init_serving_db()
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
auth.create_user("pat", "patpass12345", "Pat", role="power_user"); auth.create_user("uma", "umapass12345", "Uma", role="user")
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
def client_for(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl
ADMIN, PAT, UMA = client_for("admin"), client_for("pat"), client_for("uma")
con = duckdb.connect(); ai_sql.register_duckdb_ai_functions(con)

X = pd.DataFrame({"a": [0.0, 1.0, 2.0, 10.0, 11.0, 12.0], "b": [1.0, 0.0, 1.0, 0.0, 1.0, 0.0]})
y = np.array([0, 0, 0, 1, 1, 1])
REC = {"a": 11.0, "b": 1.0}
v = serving.create_model_version("clf", stage="Production")
os.makedirs(f"{WH}/mlflow/models/clf/v{v['version']}")
joblib.dump(LogisticRegression().fit(X, y), f"{WH}/mlflow/models/clf/v{v['version']}/model.pkl")

def score(name="clf"): return ADMIN.post(f"/api/models/{name}/score", json={"dataframe_records": [REC]})
def sql(q):
    try: return True, con.execute("SELECT " + q).fetchone()[0]
    except Exception as e: return False, str(e)
def endpoint(): return serving.get_serving_endpoint("clf")
def model_view(cl=ADMIN):
    return next((m for m in cl.get("/api/2.0/mlflow/registered-models").json()["registered_models"] if m["name"] == "clf"), {})
def runtime(cl=ADMIN): return (model_view(cl).get("serving_endpoint") or {}).get("runtime")

print("runner unreachable", flush=True)
os.environ.update(MODEL_RUNNER_SOCKET=f"{TMP}/none.sock", MODEL_RUNNER_TOKEN="t")
check("no endpoint yet: a model without an endpoint row has no serving_endpoint", model_view().get("serving_endpoint") is None, model_view())
r = ADMIN.post("/api/models/clf/serving", json={})
check("an endpoint is configured (READY, no idle setting)", r.status_code == 200 and r.json()["endpoint"]["state"] == "READY"
      and r.json()["endpoint"].get("idle_stop_minutes") is None, r.text)
check("runtime unknown while the runner does not answer", (runtime() or {}).get("state") == "unknown", runtime())

sock, tok, stop = start_runner(f"{TMP}/runner", MODEL_RUNNER_IDLE_SECONDS="600")
os.environ.update(MODEL_RUNNER_SOCKET=sock, MODEL_RUNNER_TOKEN=tok)
try:
    print("cold start and runtime", flush=True)
    check("runtime stopped before the first call (not loaded)", (runtime() or {}).get("state") == "stopped", runtime())
    r1 = score()
    check("the first call answers with cold_start_s", r1.status_code == 200 and isinstance(r1.json().get("cold_start_s"), (int, float)), r1.text[:300])
    r2 = score()
    check("...the next one with none", r2.status_code == 200 and r2.json().get("cold_start_s") is None, r2.text[:300])
    ep = endpoint()
    check("the endpoint keeps the last cold start", isinstance(ep.get("last_cold_start_s"), (int, float)) and ep.get("last_cold_start_at"), ep)
    rt = runtime()
    check("runtime running, with seconds since the last call and the limit", (rt or {}).get("state") == "running"
          and isinstance(rt.get("last_call_s"), (int, float)) and rt.get("idle_limit_s") == 600, rt)
    check("the runtime names no path, uid or SHA", bool(rt) and not any(k in str(rt) for k in ("/", "uid", "sha")), rt)

    print("idle setting", flush=True)
    r = ADMIN.post("/api/models/clf/serving", json={"version": 1, "stage": "Staging"})
    check("stage and version saved", r.status_code == 200 and r.json()["endpoint"]["version"] == 1 and r.json()["endpoint"]["stage"] == "Staging", r.text)
    r = PAT.post("/api/models/clf/serving", json={"idle_stop_minutes": 1})
    check("a power user sets the idle limit", r.status_code == 200 and r.json()["endpoint"]["idle_stop_minutes"] == 1, r.text)
    ep = endpoint()
    check("...and the rest of the endpoint stays (state, stage, version)", (ep["state"], ep["stage"], ep["version"]) == ("READY", "Staging", 1), ep)
    check("a plain user may not", UMA.post("/api/models/clf/serving", json={"idle_stop_minutes": 5}).status_code == 403)
    for bad in (-1, 1441, 2.5, "10", True):
        r = ADMIN.post("/api/models/clf/serving", json={"idle_stop_minutes": bad})
        check(f"idle_stop_minutes {bad!r} refused (400)", r.status_code == 400, (r.status_code, r.text[:150]))
    for bad in ("PAUSED", "", 1):
        r = ADMIN.post("/api/models/clf/serving", json={"state": bad})
        check(f"state {bad!r} refused (400)", r.status_code == 400, (r.status_code, r.text[:150]))
    check("a bad request changed nothing", endpoint()["idle_stop_minutes"] == 1 and endpoint()["state"] == "READY", endpoint())
    score()
    check("the endpoint's limit reaches the runner (60 s)", (runtime() or {}).get("idle_limit_s") == 60, runtime())
    r = ADMIN.post("/api/models/clf/serving", json={"idle_stop_minutes": 0})
    score()
    check("Off (0): the runner never stops it for idleness", r.status_code == 200 and (runtime() or {}).get("idle_limit_s") == 0, runtime())
    r = ADMIN.post("/api/models/clf/serving", json={"idle_stop_minutes": None})
    score()
    check("back to the default (null): the runner's own limit", r.status_code == 200 and endpoint()["idle_stop_minutes"] is None
          and (runtime() or {}).get("idle_limit_s") == 600, runtime())

    print("paused refuses calls", flush=True)
    r = ADMIN.post("/api/models/clf/serving", json={"state": "STOPPED"})
    ep = endpoint()
    check("paused, stage and version kept", r.status_code == 200 and (ep["state"], ep["stage"], ep["version"]) == ("STOPPED", "Staging", 1), ep)
    before = endpoint()["request_count"]
    r = score()
    check("the score route refuses: 422 'the endpoint for clf is paused'", r.status_code == 422 and "the endpoint for clf is paused" in r.text
          and "predictions" not in r.text, (r.status_code, r.text))
    r = ADMIN.post("/api/models/clf@champion/score", json={"dataframe_records": [REC]})
    check("...also by alias or full name", r.status_code in (404, 422) and "predictions" not in r.text, (r.status_code, r.text[:200]))
    for f in ("predict", "predict_score", "ai_predict", "ai_score", "ai_explain"):
        ok, res = sql(f"{f}('clf', {{'a': 11.0, 'b': 1.0}})")
        check(f"{f}() in SQL fails with the paused reason", not ok and "paused" in res, res)
    try:
        ai_sql.apply("predict", [("clf", {"a": 11.0, "b": 1.0})]); got = "no error"
    except Exception as e:
        got = str(e)
    check("the notebooks' model functions (ai_sql.apply) refuse too", "paused" in got, got)
    check("a refused call counts no request", endpoint()["request_count"] == before, endpoint())
    check("runtime of a paused endpoint is still reported", (runtime() or {}).get("state") in ("running", "stopped"), runtime())
    r = ADMIN.post("/api/models/clf/serving", json={"state": "READY"})
    check("resumed: calls answer again", r.status_code == 200 and score().status_code == 200)

    print("stopped when idle, started by the next call", flush=True)
    sha = model_runner_client.status()
    check("the client's status() gives the loaded models", isinstance(sha, dict) and len(sha) == 1, sha)
    import httpx
    with httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://r", timeout=30) as c:
        c.post("/predict", json={"sha256": next(iter(sha)), "records": [REC], "columns": None, "idle_seconds": 1},
               headers={"Authorization": f"Bearer {tok}"})
    deadline = time.time() + 20
    while time.time() < deadline and (runtime() or {}).get("state") != "stopped":
        time.sleep(0.5)
    check("after its idle limit the model is reported stopped", (runtime() or {}).get("state") == "stopped", runtime())
    r = score()
    check("the next call starts it again and says so", r.status_code == 200 and isinstance(r.json().get("cold_start_s"), (int, float)), r.text[:200])

    print("demo formulas", flush=True)
    demo = next((m for m in ADMIN.get("/api/2.0/mlflow/registered-models").json()["registered_models"]
                 if m["name"] == "employee_turnover_predictor"), None)
    ep = (demo or {}).get("serving_endpoint") or {}
    check("a sample formula's runtime is 'formula'", (ep.get("runtime") or {}).get("state") == "formula", ep)
finally:
    stop()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
