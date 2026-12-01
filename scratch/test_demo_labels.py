#!/usr/bin/env python3
"""Invented sample data says so: the demo experiments and runs have their own DEMO experiments (never a user's), the sample traces and
their ratings are marked and nobody's account is named as their author. Samples from before are labelled once, only while unchanged.
Deleted sample traces stay deleted. Throwaway warehouse."""
import json, os, subprocess, sys, tempfile
TMP = tempfile.mkdtemp(prefix="demolab_")
WH = os.path.join(TMP, "warehouse"); os.makedirs(f"{WH}/.metadata")
os.environ.update(WAREHOUSE_DIR=WH)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from web import experiments as ex

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def q(sql, *a):
    with ex.get_exp_db() as db: return [dict(r) for r in db.execute(sql, a).fetchall()]
def w(sql, *a):
    with ex.get_exp_db() as db: db.execute(sql, a)
TRACES = {"tr_rag_agent_8f1a": "customer_support_rag_agent", "tr_sql_copilot_9e2b": "sql_copilot_pipeline", "tr_risk_doc_7c3d": "document_risk_analyzer"}

print("the sample traces")
ex.init_experiments_db()
rows = q("SELECT * FROM traces")
check("there are three, each named DEMO", len(rows) == 3 and all(r["name"] == "DEMO: " + TRACES[r["request_id"]] for r in rows), [r["name"] for r in rows])
check("their tags say demo, not production", all(json.loads(r["tags"]).get("demo") == "true" and json.loads(r["tags"]).get("environment") == "demo" for r in rows), [r["tags"] for r in rows])
got = q("SELECT * FROM trace_assessments")
check("their ratings are marked, and by nobody's account", len(got) == 2 and all(a["source_id"] == "demo" and a["rationale"].startswith("DEMO: ") for a in got), got)
check("a search and a trace show it", "DEMO: " in json.dumps(ex.mlflow_search_traces()) and ex.mlflow_get_trace("tr_rag_agent_8f1a")["name"].startswith("DEMO: "))

print("the demo experiments")
mine = ex.mlflow_create_experiment("customer_churn_prediction", user_id="alice")["experiment_id"]
own = ex.mlflow_create_run(mine, run_name="xgboost_churn_baseline", user_id="alice")["info"]["run_id"]
ex.mlflow_log_batch(own, metrics=[{"key": "roc_auc", "value": 0.7, "step": 1, "timestamp": 1}], params=[], tags=[])
res = ex.seed_demo_experiments()
check("a user's experiment of the usual name gets no demo runs", [r["run_id"] for r in q("SELECT run_id FROM runs WHERE experiment_id = ?", mine)] == [own])
demo = q("SELECT r.*, e.name AS exp FROM runs r JOIN experiments e USING (experiment_id) WHERE r.run_id != ?", own)
check("four runs in experiments named DEMO", len(demo) == 4 and all(r["exp"].startswith("DEMO: ") for r in demo), [(r["run_name"], r["exp"]) for r in demo])
check("each run is named DEMO, by nobody's account, from no notebook or job", all(r["run_name"].startswith("DEMO: ") and r["user_id"] == "demo" and r["source_name"] == "demo" for r in demo),
      [(r["run_name"], r["user_id"], r["source_name"]) for r in demo])
tags = {r["run_id"]: {t["key"]: t["value"] for t in q("SELECT key, value FROM run_tags WHERE run_id = ?", r["run_id"])} for r in demo}
check("and tagged: demo, no user, no stage", all(t.get("demo") == "true" and t.get("mlflow.user") in (None, "demo") and "candidate_stage" not in t for t in tags.values()), tags)
check("the answer says they are invented", "invented" in res["message"].lower(), res)
ex.seed_demo_experiments()
check("asking again adds no second set", len(q("SELECT 1 FROM runs")) == 5, len(q("SELECT 1 FROM runs")))

print("samples from before")
OLD_TAGS = {"tr_rag_agent_8f1a": {"framework": "langchain", "agent_type": "rag", "model": "claude-3-5-sonnet", "environment": "production"},
            "tr_sql_copilot_9e2b": {"framework": "dspy", "agent_type": "text2sql", "model": "gpt-4o", "environment": "production"},
            "tr_risk_doc_7c3d": {"framework": "openai", "model": "gpt-4o", "environment": "staging"}}
for rid, name in TRACES.items():
    w("UPDATE traces SET name = ?, tags = ? WHERE request_id = ?", name, json.dumps(OLD_TAGS[rid]), rid)
w("UPDATE traces SET name = 'renamed by a user' WHERE request_id = 'tr_risk_doc_7c3d'")
w("UPDATE traces SET tags = ? WHERE request_id = 'tr_sql_copilot_9e2b'", json.dumps({**OLD_TAGS["tr_sql_copilot_9e2b"], "team": "mine"}))
w("DELETE FROM trace_assessments")
OLD = ("INSERT INTO trace_assessments (assessment_id, trace_id, source_type, source_id, name, value, rationale, created_at) VALUES (?, 'tr_rag_agent_8f1a', 'HUMAN', 'admin', 'groundedness', 'thumbs_up', ?, 'x')")
w(OLD, "seeded", "Accurate mTLS steps with correct server.properties directive"); w(OLD, "real", "my own rating")
churn = ex.mlflow_create_experiment("old_place")["experiment_id"]
w("UPDATE experiments SET name = 'x_' || name WHERE experiment_id = ?", mine); w("UPDATE experiments SET name = 'customer_churn_prediction' WHERE experiment_id = ?", churn)
def old_run(auc, name="xgboost_churn_baseline", source="notebooks/customer_churn_ml.ipynb"):
    rid = ex.mlflow_create_run(churn, run_name=name, source_name=source)["info"]["run_id"]
    ex.mlflow_log_batch(rid, params=[{"key": "model_type", "value": "xgboost"}, {"key": "delta_source", "value": "dbo.silver_telemetry"}],
                        metrics=[{"key": k, "value": v, "step": 5, "timestamp": 1} for k, v in (("accuracy", 0.942), ("f1_score", 0.915), ("roc_auc", auc), ("latency_ms", 4.8))],
                        tags=[{"key": "mlflow.user", "value": "admin"}, {"key": "candidate_stage", "value": "Production"}])
    return rid
seeded, real, renamed = old_run(0.963), old_run(0.5), old_run(0.963, name="kept by a user")
ex.init_experiments_db(); ex.init_experiments_db()
name = lambda rid: q("SELECT name FROM traces WHERE request_id = ?", rid)[0]["name"]
check("an old trace is labelled once", name("tr_rag_agent_8f1a") == "DEMO: customer_support_rag_agent", name("tr_rag_agent_8f1a"))
t = json.loads(q("SELECT tags FROM traces WHERE request_id = 'tr_sql_copilot_9e2b'")[0]["tags"])
check("a user's extra tag on one stays", t.get("team") == "mine" and t.get("demo") == "true" and t.get("environment") == "demo", t)
check("one a user renamed stays as it is", name("tr_risk_doc_7c3d") == "renamed by a user")
a = {r["assessment_id"]: r for r in q("SELECT * FROM trace_assessments")}
check("the invented rating is no longer admin's", a["seeded"]["source_id"] == "demo" and a["seeded"]["rationale"].startswith("DEMO: ") and not a["seeded"]["rationale"].startswith("DEMO: DEMO"), a["seeded"])
check("admin's own rating is untouched", a["real"]["source_id"] == "admin" and a["real"]["rationale"] == "my own rating", a["real"])
r = {x["run_id"]: x for x in q("SELECT * FROM runs")}
check("an old demo run is labelled once", r[seeded]["run_name"] == "DEMO: xgboost_churn_baseline" and r[seeded]["user_id"] == "demo" and r[seeded]["source_name"] == "demo", r[seeded])
st = {x["key"]: x["value"] for x in q("SELECT key, value FROM run_tags WHERE run_id = ?", seeded)}
check("and its tags", st.get("demo") == "true" and st.get("mlflow.user") == "demo" and "candidate_stage" not in st, st)
check("a run with other figures, or another name, is a user's and stays", r[real]["run_name"] == "xgboost_churn_baseline" and r[real]["user_id"] == "admin" and r[renamed]["run_name"] == "kept by a user"
      and r[own]["run_name"] == "xgboost_churn_baseline")

print("deleted samples stay deleted")
for rid in [x["request_id"] for x in q("SELECT request_id FROM traces")]:
    ex.mlflow_delete_trace(rid)
left = lambda: [x["request_id"] for x in q("SELECT request_id FROM traces")]
check("the traces list stays empty after the last one is deleted", ex.mlflow_search_traces()["traces"] == [] and left() == [], left())
check("a deleted sample cannot be opened again", not ex.mlflow_get_trace("tr_rag_agent_8f1a"))
out = subprocess.run([sys.executable, "-c", "from web import experiments as ex; ex.init_experiments_db(); print('TRACES', len(ex.mlflow_search_traces()['traces']))"],
                     capture_output=True, text=True, env=os.environ, cwd=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
check("nor do they come back after a restart", "TRACES 0" in out.stdout and left() == [], (out.stdout, out.stderr[-200:], left()))
check("with their steps and ratings gone too", not q("SELECT 1 FROM spans") and not q("SELECT 1 FROM trace_assessments"))
ex.mlflow_create_trace(name="my own trace", request_id="tr_mine")
ex.init_experiments_db()
check("a user's own trace is then the only one", left() == ["tr_mine"], left())

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
