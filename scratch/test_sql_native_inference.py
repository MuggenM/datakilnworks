#!/usr/bin/env python3
"""
Verification script for SQL-native ML inference.
Tests:
1. Native DuckDB UDF registration of `predict` and `predict_score`.
2. Flexible feature parsing (DuckDB struct literals, json_object, and raw JSON strings).
3. 3-level namespace & alias resolution in SQL: 'catalog.schema.model', 'model@champion', 'model@v1'.
4. Actual trained Scikit-learn model logging, registration, artifact persistence, and dynamic SQL execution.
5. All 7 inference functions: predict, predict_score, ai_predict, ai_score, ai_classify, ai_explain, ai_query.
"""

import os
import sys
import json
import tempfile

# A throwaway warehouse: every module reads WAREHOUSE_DIR at import, and the default is the live one in the studio container.
_TMP = tempfile.mkdtemp(prefix="sni_test_")
os.environ["WAREHOUSE_DIR"] = _TMP
# Model files are opened only in the model runner (model_runner/): a throwaway one on a socket in the temp dir.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _model_runner import start_runner
_SOCK, _TOK, _stop_runner = start_runner(os.path.join(tempfile.mkdtemp(prefix="sni_runner_"), "r"))
os.environ.update(MODEL_RUNNER_SOCKET=_SOCK, MODEL_RUNNER_TOKEN=_TOK)

import duckdb
import numpy as np
import pandas as pd

# Add repo to sys.path
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from web.ai_sql import register_duckdb_ai_functions, parse_features
from web.serving import score_model, init_serving_db
from web import mlflow_shim as mlflow
from web.experiments import init_experiments_db

def run_tests():
    print("================================================================")
    print("  Testing SQL-native ML inference")
    print("================================================================")

    init_serving_db()
    # The studio creates the experiments DB at startup. Without it mlflow.start_run fails quietly (the shim then invents a run id
    # nothing is stored under), the trained model is never saved and predict() has no model file.
    init_experiments_db()
    con = duckdb.connect()
    register_duckdb_ai_functions(con)

    # -------------------------------------------------------------
    # 1. Test Feature Parsing (JSON, Struct literal, dict)
    # -------------------------------------------------------------
    print("\n--- 1. Testing parse_features ---")
    p1 = parse_features({"salary": 85000, "tenure": 2.5})
    assert p1 == {"salary": 85000, "tenure": 2.5}, f"Failed dict: {p1}"
    print("✓ Direct dict parsed:", p1)

    p2 = parse_features('{"salary": 85000, "tenure": 2.5}')
    assert p2 == {"salary": 85000, "tenure": 2.5}, f"Failed json: {p2}"
    print("✓ JSON string parsed:", p2)

    p3 = parse_features("{'salary': 85000, 'tenure': 2.5}")
    assert p3 == {"salary": 85000, "tenure": 2.5}, f"Failed struct literal: {p3}"
    print("✓ DuckDB struct literal string parsed:", p3)

    # -------------------------------------------------------------
    # 2. Test predict() and predict_score() with Demonstration Models
    # -------------------------------------------------------------
    print("\n--- 2. Testing predict() and predict_score() SQL UDFs ---")

    # The sample models are formulas: marked as a demo, and refused where a bare number cannot show that (test_honest_predictions.py).
    args = "'salary', 40000, 'tenure_years', 0.5, 'satisfaction_score', 0.2, 'overtime_hours', 20.0"
    struct = "{'salary': 40000, 'tenure_years': 0.5, 'satisfaction_score': 0.2, 'overtime_hours': 20.0}"
    for features in (struct, f"json_object({args})"):
        assert con.execute(f"SELECT predict('employee_turnover_predictor', {features})").fetchone()[0] == "DEMO: HIGH"
        for fn in ("predict_score", "ai_score"):
            try:
                con.execute(f"SELECT {fn}('employee_turnover_predictor', {features})").fetchall()
            except duckdb.Error as exc:
                assert "demo" in str(exc), exc
            else:
                raise AssertionError(f"{fn}() gave a bare number for a demo formula")
    print("✓ struct and json_object")

    print("\n--- 3. Testing 3-Level Namespace & Aliases in SQL ---")
    for name in ("employee_turnover_predictor@champion", "employee_turnover_predictor@challenger", "warehouse.dbo.employee_turnover_predictor"):
        assert con.execute(f"SELECT predict('{name}', {struct})").fetchone()[0] == "DEMO: HIGH", name
    print("✓ names and aliases")

    print("\n--- 4. Testing ai_predict, ai_classify, ai_explain, ai_query ---")
    assert json.loads(con.execute(f"SELECT ai_predict('employee_turnover_predictor', {struct})").fetchone()[0])["demo"] is True
    for fn in ("ai_classify", "ai_query"):
        assert con.execute(f"SELECT {fn}('employee_turnover_predictor', {struct})").fetchone()[0].startswith("DEMO: "), fn
    try:
        con.execute(f"SELECT ai_explain('employee_turnover_predictor', {struct})").fetchall()
    except duckdb.Error as exc:
        assert "nothing to explain" in str(exc), exc
    else:
        raise AssertionError("ai_explain() explained a demo formula")
    print("✓ all marked as a demo, and ai_explain refuses it")

    # -------------------------------------------------------------
    # 5. Train an Actual Scikit-Learn Model, Register in Unity Catalog,
    #    and Execute Real Trained Artifact Inference in SQL!
    # -------------------------------------------------------------
    print("\n--- 5. Testing True Trained Model Artifact Inference in SQL ---")
    from sklearn.ensemble import RandomForestClassifier

    # Synthetic credit risk dataset
    X_train = pd.DataFrame({
        "income": [25000, 30000, 45000, 80000, 110000, 140000],
        "debt_to_income": [0.65, 0.55, 0.40, 0.20, 0.15, 0.10],
        "credit_score": [580, 610, 640, 720, 780, 810]
    })
    y_train = np.array([1, 1, 1, 0, 0, 0]) # 1 = Default risk, 0 = Safe

    clf = RandomForestClassifier(n_estimators=10, random_state=42)
    clf.fit(X_train, y_train)

    trained_model_name = "finance.risk.credit_default_model"

    with mlflow.start_run(run_name="credit_default_training") as run:
        mlflow.log_params({"n_estimators": 10, "algorithm": "RandomForest"})
        mlflow.log_metric("train_accuracy", 1.0)
        mlflow.sklearn.log_model(
            sk_model=clf,
            artifact_path="model",
            registered_model_name=trained_model_name
        )
        print(f"✓ Trained model logged and registered as '{trained_model_name}' (Run ID: {run.info.run_id})")

    # Now execute SQL inference against this newly trained real model!
    res_trained = con.execute(f"""
        SELECT 
            predict('{trained_model_name}', {{'income': 150000, 'debt_to_income': 0.12, 'credit_score': 800}}) AS safe_pred,
            predict_score('{trained_model_name}', {{'income': 150000, 'debt_to_income': 0.12, 'credit_score': 800}}) AS safe_prob,
            predict('{trained_model_name}', {{'income': 22000, 'debt_to_income': 0.70, 'credit_score': 550}}) AS risk_pred,
            predict_score('{trained_model_name}', {{'income': 22000, 'debt_to_income': 0.70, 'credit_score': 550}}) AS risk_prob
    """).fetchall()

    print("✓ Real Trained Scikit-Learn Model SQL Inference Result:", res_trained)
    row = res_trained[0]
    # safe_pred should be '0' (Safe) and risk_pred should be '1' (Default risk)
    assert str(row[0]) == "0", f"Expected safe_pred 0, got {row[0]}"
    assert str(row[2]) == "1", f"Expected risk_pred 1, got {row[2]}"
    print("✓ Model predicted safe customer as:", row[0], "with default probability:", row[1])
    print("✓ Model predicted high risk customer as:", row[2], "with default probability:", row[3])
    ex = json.loads(con.execute(f"SELECT ai_explain('{trained_model_name}', {{'income': 22000, 'debt_to_income': 0.70, 'credit_score': 550}})").fetchone()[0])
    assert ex["prediction"] == 1 and ex["explains"] == {"measure": "probability", "class": "1"}, ex
    assert sorted(c["input"] for c in ex["contributions"]) == ["credit_score", "debt_to_income", "income"], ex
    total = ex["base_value"] + sum(c["contribution"] for c in ex["contributions"])
    assert abs(total - float(clf.predict_proba(pd.DataFrame([{"income": 22000, "debt_to_income": 0.70, "credit_score": 550}]))[0, 1])) < 1e-3, ex
    print("✓ ai_explain: the forest's own contributions, adding up to its probability:", ex["contributions"])

    # -------------------------------------------------------------
    # 6. Test Batch Table Inference via SQL
    # -------------------------------------------------------------
    print("\n--- 6. Testing Batch Table Inference via SQL ---")
    con.execute("""
        CREATE TEMP TABLE applicants AS 
        SELECT 101 AS app_id, 135000 AS income, 0.15 AS debt_to_income, 790 AS credit_score
        UNION ALL
        SELECT 102 AS app_id, 28000 AS income, 0.62 AS debt_to_income, 595 AS credit_score
    """)

    batch_res = con.execute(f"""
        SELECT 
            app_id,
            income,
            predict('{trained_model_name}', {{'income': income, 'debt_to_income': debt_to_income, 'credit_score': credit_score}}) AS decision,
            predict_score('{trained_model_name}', {{'income': income, 'debt_to_income': debt_to_income, 'credit_score': credit_score}}) AS default_prob
        FROM applicants
        ORDER BY app_id ASC
    """).fetchall()

    print("✓ Batch Table Query Result:")
    for r in batch_res:
        print("   Record:", r)
    assert len(batch_res) == 2
    assert str(batch_res[0][2]) == "0"
    assert str(batch_res[1][2]) == "1"

    print("\n================================================================")
    print("  ALL SQL-NATIVE ML INFERENCE PARITY TESTS PASSED SUCCESSFULLY!")
    print("================================================================")

if __name__ == "__main__":
    import shutil
    try:
        run_tests()
    finally:
        _stop_runner()
        shutil.rmtree(_TMP, ignore_errors=True)
