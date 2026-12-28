#!/usr/bin/env python3
"""A prediction comes from the registered model itself or is an error, through the API and in SQL: no formula, no made-up input, no
placeholder that looks like a result, no file of another version. The two sample models are formulas and say so in every answer.
Throwaway warehouse, real scikit-learn models."""
import json, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="honest_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "MODEL_PICKLE_LOADING"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import duckdb, joblib, numpy as np, pandas as pd
from fastapi.testclient import TestClient
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.svm import LinearSVC
from web import auth, experiments, saved_queries, serving
import web.app as app_module
from web.ai_sql import register_duckdb_ai_functions

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
experiments.init_experiments_db(); serving.init_serving_db()
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
C = TestClient(app_module.app, client=("203.0.113.7", 50000))
C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
con = duckdb.connect(); register_duckdb_ai_functions(con)

def score(name, rec, **kw): return C.post(f"/api/models/{name}/score", json={"dataframe_records": [rec]}, **kw)
def sql(q):
    try: return True, con.execute("SELECT " + q).fetchone()[0]
    except Exception as e: return False, str(e)
FUNCS = ("predict", "predict_score", "ai_predict", "ai_score", "ai_classify", "ai_explain", "ai_query")
def model(name, obj=None, where=None, **kw):
    v = serving.create_model_version(name, stage="Production", **kw)
    if obj is not None:
        d = f"{WH}/mlflow/models/{name}/{where if where is not None else 'v' + str(v['version'])}"; os.makedirs(d, exist_ok=True)
        if isinstance(obj, bytes): open(f"{d}/model.pkl", "wb").write(obj)
        else: joblib.dump(obj, f"{d}/model.pkl")
    return v
X = pd.DataFrame({"a": [0.0, 1.0, 2.0, 10.0, 11.0, 12.0], "b": [1.0, 0.0, 1.0, 0.0, 1.0, 0.0]})
y = np.array([0, 0, 0, 1, 1, 1])
REC = {"a": 11.0, "b": 1.0}
STRUCT = "{'a': 11.0, 'b': 1.0}"

print("no model file: an error, whatever the name")
for name in ("my_churn", "sensor_model", "plain_model"):
    model(name)
    r = score(name, {"salary": 1, "temperature_c": 2, "a": 3})
    check(f"{name}: the API answers 422, no prediction", r.status_code == 422 and "no model file" in r.text.lower() and "predictions" not in r.text, (r.status_code, r.text))
for f in FUNCS:
    ok, res = sql(f"{f}('plain_model', {STRUCT})")
    check(f"{f}() fails the query and says why", not ok and "no model file" in res.lower(), res)
    ok, res = sql(f"{f}('my_churn', {STRUCT})")
    check(f"{f}() has no formula for a churn model either", not ok, res)
for args in ("'llama3.2:3b', 'What is 2+2?'", "'What is 2+2?', ''", "'', 'x'"):
    ok, res = sql(f"ai_query({args})")
    check(f"ai_query({args}) gives no answer of its own, and says it has no LLM", not ok and "not found" in res and "LLM" in res, res)
for f in FUNCS:
    ok, res = sql(f"{f}('nosuch_model', {STRUCT})")
    check(f"{f}() fails for an unknown model", not ok and "not found" in res, res)
check("an unknown model stays 404", score("nosuch_model", REC).status_code == 404)

print("no model runner")
os.environ["MODEL_RUNNER_SOCKET"] = f"{TMP}/no-runner.sock"
model("clf", LogisticRegression().fit(X, y))
r = score("clf", REC)
check("the API says the model runner is not available", r.status_code == 422 and "the model runner is not available" in r.text, (r.status_code, r.text))
ok, res = sql(f"predict('clf', {STRUCT})")
check("so does SQL", not ok and "the model runner is not available" in res, res)
os.environ["MODEL_PICKLE_LOADING"] = "on"
r = score("clf", REC)
check("MODEL_PICKLE_LOADING=on no longer loads a model in the studio", r.status_code == 422 and "the model runner is not available" in r.text, (r.status_code, r.text))
os.environ["MODEL_RUNNER"] = "off"
r = score("clf", REC)
check("MODEL_RUNNER=off: not available either", r.status_code == 422 and "the model runner is not available" in r.text, (r.status_code, r.text))
os.environ.pop("MODEL_RUNNER")

print("with the model runner")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _model_runner import start_runner
_sock, _tok, stop_runner = start_runner(f"{TMP}/runner")
os.environ.update(MODEL_RUNNER_SOCKET=_sock, MODEL_RUNNER_TOKEN=_tok)
real = LogisticRegression().fit(X, y)
r = score("clf", REC); p = (r.json().get("predictions") or [{}])[0]
check("the real model answers, not marked as a demo", r.status_code == 200 and p.get("prediction") == 1 and r.json().get("demo") is False, r.text)
check("with its own probability", abs((p.get("probability") or 0) - real.predict_proba(pd.DataFrame([REC]))[0, 1]) < 1e-3, p)
ok, res = sql(f"predict_score('clf', {STRUCT})")
check("and in SQL", ok and abs(res - p["probability"]) < 1e-6 and sql(f"predict('clf', {STRUCT})") == (True, "1"), res)
for key in ("inputs", "instances"):
    r = C.post("/api/models/clf/score", json={key: [REC]})
    check(f"a payload with {key}", r.status_code == 200 and r.json()["predictions"][0]["prediction"] == 1, r.text)
check("a SQL NULL gives NULL", sql("predict('clf', NULL)") == (True, None), sql("predict('clf', NULL)"))
for label, rec, word in (("a missing input", {"a": 11.0}, "b"), ("a misspelled input", {"a": 11.0, "bb": 1.0}, "b"), ("no inputs", {}, "a")):
    r = score("clf", rec)
    check(f"{label} is named, never filled in", r.status_code == 422 and "missing" in r.text.lower() and f"{word}" in r.json().get("detail", "").split(":")[-1], (r.status_code, r.text))
ok, res = sql("predict('clf', {'a': 11.0})")
check("in SQL too", not ok and "missing" in res.lower(), res)
r = C.post("/api/models/clf/score", json={"dataframe_records": [REC, {"a": 1.0}]})
check("one bad record refuses the request, no half answer", r.status_code == 422 and "predictions" not in r.text, (r.status_code, r.text))
r = score("clf", {"a": "eleven", "b": 1.0})
check("text where the model needs a number is an error, not a missing value", r.status_code == 422, (r.status_code, r.text))
check("numbers sent as text still work", score("clf", {"a": "11", "b": "1"}).status_code == 200)
for label, body in (("no records", {"dataframe_records": []}), ("a record that is no object", {"dataframe_records": [1]}), ("records that are no list", {"dataframe_records": "x"})):
    r = C.post("/api/models/clf/score", json=body)
    check(f"{label}: 422", r.status_code == 422, (r.status_code, r.text))
model("broken", b"not a pickle")
r = score("broken", REC)
check("a file that does not load is an error without its path", r.status_code == 422 and "could not be loaded" in r.text and WH not in r.text, (r.status_code, r.text))
class_names = np.array(["no", "no", "no", "yes", "yes", "yes"])
model("labels", LinearSVC().fit(X, class_names))
r = score("labels", REC); p = (r.json().get("predictions") or [{}])[0]
check("without a probability: the label, and no invented score, confidence or alert", p.get("prediction") == "yes" and all(p.get(k) is None for k in ("score", "probability", "confidence", "alert_level")), p)
ok, res = sql(f"predict_score('labels', {STRUCT})")
check("predict_score() then fails instead of 0.0", not ok and "score" in res, res)
check("predict() gives the label", sql(f"predict('labels', {STRUCT})") == (True, "yes"), sql(f"predict('labels', {STRUCT})"))
reg = LinearRegression().fit(X, np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.5]))
model("reg", reg)
want = float(reg.predict(pd.DataFrame([REC]))[0])
r = score("reg", REC); p = (r.json().get("predictions") or [{}])[0]
check("a regression: its value, no confidence, no alert", abs((p.get("score") or 0) - want) < 1e-3 and p.get("confidence") is None and p.get("alert_level") is None, p)
check("and as a score in SQL", abs((sql(f"ai_score('reg', {STRUCT})")[1] or 0) - want) < 1e-3, sql(f"ai_score('reg', {STRUCT})"))
print("ai_explain")
from xgboost import XGBClassifier
XE = pd.DataFrame({"a": np.linspace(0, 12, 60), "b": np.tile([0.0, 1.0], 30)})
ye = ((XE["a"] > 6) ^ (XE["b"] > 0.5) & (XE["a"] > 9)).astype(int).values
xgbm = XGBClassifier(n_estimators=10, max_depth=3).fit(XE, ye)
model("xgbm", xgbm)
ok, res = sql(f"ai_explain('xgbm', {STRUCT})")
try: ex = json.loads(res) if ok else {}
except Exception: ex = {}
check("ai_explain(): JSON with the model's prediction and what it explains", ok and ex.get("model_name") == "xgbm" and ex.get("prediction") == int(xgbm.predict(pd.DataFrame([REC]))[0])
      and (ex.get("explains") or {}).get("class") == "1" and (ex.get("explains") or {}).get("measure") in ("log-odds", "probability"), res)
cs = ex.get("contributions") or []
check("...every input, sorted by size, each with the record's own value", [c.get("input") for c in cs] and sorted(c["input"] for c in cs) == ["a", "b"]
      and [abs(c["contribution"]) for c in cs] == sorted((abs(c["contribution"]) for c in cs), reverse=True) and all(c["value"] == REC[c["input"]] for c in cs), cs)
if cs:
    m = ex["explains"]["measure"]
    want = float(xgbm.predict(pd.DataFrame([REC]), output_margin=True)[0]) if m == "log-odds" else float(xgbm.predict_proba(pd.DataFrame([REC]))[0, 1])
    check("...base + contributions = the model's own output in that measure", abs(ex["base_value"] + sum(c["contribution"] for c in cs) - want) < 1e-3, (ex, want))
ok, res = sql("ai_explain('clf', " + STRUCT + ")")
check("ai_explain() on a linear model: refused with the fixed text", not ok
      and "this kind of model cannot be explained yet: only tree models (xgboost, lightgbm, scikit-learn trees and forests)" in res, res)
check("ai_explain() with NULL features: NULL", sql("ai_explain('xgbm', NULL)") == (True, None), sql("ai_explain('xgbm', NULL)"))
check("predict() on the same model is unchanged", sql(f"predict('xgbm', {STRUCT})") == (True, str(int(xgbm.predict(pd.DataFrame([REC]))[0]))), sql(f"predict('xgbm', {STRUCT})"))
r = score("xgbm", REC)
check("the REST answer asks for no explanation", r.status_code == 200 and "explanation" not in r.json()["predictions"][0], r.text[:300])
v1 = model("versions", real, where="")                                     # a file without a version, next to no v1 file
r = score("versions", REC)
check("a file that belongs to no version is not used", r.status_code == 422, (r.status_code, r.text))

print("the sample models")
TURN = {"tenure_years": 0.5, "salary": 40000, "satisfaction_score": 0.2, "overtime_hours": 20}
EQUIP = {"vibration_rms": 5.4, "temperature_c": 89, "pressure_psi": 138, "operating_hours": 7400}
TS = "{'tenure_years': 0.5, 'salary': 40000, 'satisfaction_score': 0.2, 'overtime_hours': 20}"
for name, rec in (("employee_turnover_predictor", TURN), ("equipment_failure_forecaster", EQUIP)):
    r = score(name, rec); j = r.json()
    check(f"{name}: the answer and each prediction say demo", r.status_code == 200 and j.get("demo") is True and all(q.get("demo") is True for q in j["predictions"])
          and "formula" in (j.get("notice") or "").lower(), r.text)
    check(f"{name}: no default for a missing input", score(name, dict(list(rec.items())[1:])).status_code == 422)
    check(f"{name}: text is no number", score(name, {**rec, list(rec)[0]: "x"}).status_code == 422)
    m = serving.get_registered_model(name)
    for v in m["latest_versions"]:
        check(f"{name} v{v['version']}: no invented accuracy or algorithm", not v["metrics"] and "demo" in v["algorithm"].lower(), (v["metrics"], v["algorithm"]))
    check(f"{name}: the description says so", "demo" in m["description"].lower(), m["description"])
for f in ("predict", "ai_classify", "ai_query"):
    ok, res = sql(f"{f}('employee_turnover_predictor', {TS})")
    check(f"{f}(): the text starts with DEMO", ok and str(res).startswith("DEMO: "), res)
ok, res = sql(f"ai_explain('employee_turnover_predictor', {TS})")
check("ai_explain() on a demo formula: refused, nothing to explain", not ok
      and "employee_turnover_predictor is a demo formula, not a trained model: there is nothing to explain" in res, res)
ok, res = sql(f"ai_predict('employee_turnover_predictor', {TS})")
check("ai_predict(): the JSON says demo", ok and json.loads(res).get("demo") is True, res)
for f in ("predict_score", "ai_score"):
    ok, res = sql(f"{f}('employee_turnover_predictor', {TS})")
    check(f"{f}() cannot carry the label, so it refuses", not ok and "demo" in res.lower(), res)
with serving.get_db() as db:
    counts = dict(db.execute("SELECT model_name, request_count FROM serving_endpoints").fetchall())
check("request counts are real", counts["equipment_failure_forecaster"] == 1, counts)
v3 = model("employee_turnover_predictor")
check("a new version of a sample model without a file has no formula", score("employee_turnover_predictor", TURN, params={"version": v3["version"]}).status_code == 422)
model("employee_turnover_predictor", real)
r = score("employee_turnover_predictor", REC, params={"version": v3["version"] + 1})
check("one with a file is a real model", r.status_code == 200 and r.json().get("demo") is False, r.text)

print("the sample queries")
wrong = []
for q in saved_queries.get_default_saved_queries():
    if "ai_" not in q["query_text"]: continue
    text = q["query_text"].replace("warehouse.dbo.silver_employees", "(SELECT 'Ann' AS full_name, 'IT' AS department, 50000 AS salary)")
    try:
        rows = con.execute(text).fetchall()
        if not rows or not all("demo" in str(row).lower() or "true" in str(row).lower() for row in rows): wrong.append((q["id"], rows))
    except Exception as e: wrong.append((q["id"], str(e)[:200]))
check("they run, and every row says demo", not wrong, wrong)
html = open(os.path.join(os.path.dirname(app_module.__file__), "templates", "index.html")).read()
part = html[html.index("getModelSqlSnippet(model, type)"):html.index("runModelSnippetInEditor(model, type)")]
check("the studio's snippets use real input names", "vibration_amplitude" not in part and "temperature_celsius" not in part)

print("a registry from before")
OLD = json.dumps({"accuracy": 0.946, "auc_roc": 0.968, "f1_score": 0.938})
with serving.get_db() as db:
    db.execute("UPDATE model_versions SET algorithm='XGBClassifier', metrics=?, description='Fine-tuned' WHERE name='employee_turnover_predictor' AND version=2", (OLD,))
    db.execute("UPDATE model_versions SET algorithm='MyOwn', metrics=? WHERE name='employee_turnover_predictor' AND version=1", (json.dumps({"accuracy": 0.5}),))
    db.execute("UPDATE serving_endpoints SET request_count=150 WHERE model_name='employee_turnover_predictor'")
serving.init_serving_db(); serving.init_serving_db()
v2, v1 = (serving.get_model_version("employee_turnover_predictor", n) for n in (2, 1))
check("the invented figures are removed", not v2["metrics"] and "demo" in v2["algorithm"].lower(), (v2["metrics"], v2["algorithm"]))
check("what somebody changed stays", v1["algorithm"] == "MyOwn" and v1["metrics"] == {"accuracy": 0.5}, (v1["metrics"], v1["algorithm"]))
with serving.get_db() as db:
    n = db.execute("SELECT request_count FROM serving_endpoints WHERE model_name='employee_turnover_predictor'").fetchone()[0]
check("the invented part of the count is taken off once", n == 2, n)

old_id, edited_id = "sq_ai_employee_turnover_scoring", "sq_ai_predictive_maintenance_forecasting"
stored = saved_queries.load_saved_queries()
for q in stored:
    if q["id"] == old_id: q["query_text"] = "OLD SAMPLE"
    if q["id"] == edited_id: q["query_text"] = "SELECT 'edited by a user'"
saved_queries.save_saved_queries(stored)
import hashlib
saved_queries._OLD_AI_SAMPLES[old_id] = hashlib.sha256(b"OLD SAMPLE").hexdigest()
texts = {q["id"]: q["query_text"] for q in saved_queries.load_saved_queries()}
check("an untouched old sample query is replaced, an edited one is not", "is_demo" in texts[old_id] and texts[edited_id] == "SELECT 'edited by a user'", texts[old_id][:80])

stop_runner()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
