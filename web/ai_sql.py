"""
SQL-Native AI & ML Model Inference Engine for Data Kiln Works.
Provides Databricks-compatible SQL functions:
- ai_predict(model_name, features_json) -> JSON string with full prediction metadata
- ai_score(model_name, features_json)   -> DOUBLE primary score / probability
- ai_classify(model_name, features_json)-> VARCHAR predicted class / risk tier / alert level
- ai_query(model_name, input_val)       -> VARCHAR a registered model's result (no LLM)
- ai_explain(model_name, features_json) -> VARCHAR recommendation text
A prediction that cannot be made fails the query; a sample model's result is marked DEMO.

Works natively across local DuckDB queries, clustered compute nodes, and Monaco SQL Editor.
"""

import decimal
import json
import logging
from typing import Any, Dict, List

logger = logging.getLogger("localspark.ai_sql")


def parse_features(features_input: Any) -> Dict[str, Any]:
    """Safely parses dict, stringified JSON, or DuckDB struct representation into a features dictionary."""
    if isinstance(features_input, dict):
        return features_input
    if not features_input:
        return {}
    if isinstance(features_input, str):
        trimmed = features_input.strip()
        if trimmed.startswith("{") and trimmed.endswith("}"):
            # 1. Try standard JSON
            try:
                return json.loads(trimmed)
            except Exception:
                pass
            # 2. Try Python/DuckDB struct literal representation (e.g. {'salary': 85000, 'tenure': 2.0})
            try:
                import ast
                parsed = ast.literal_eval(trimmed)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        # Handle simple key=val or scalar fallback
        try:
            return json.loads(trimmed)
        except Exception:
            return {"input": trimmed}
    return {"value": features_input}


def _score(model_name: Any, features_input: Any) -> Dict[str, Any]:
    """The answer for one record. An error must fail the query: a placeholder in a column (0.0, "UNKNOWN") reads like a prediction."""
    from web.serving import PredictionError, score_model
    name = str(model_name).strip()
    try:
        return score_model(name, parse_features(features_input))
    except PredictionError as e:
        raise PredictionError(f"No prediction from '{name}': {e}.") from None


def _pick(res: Dict[str, Any], keys: List[str], what: str) -> str:
    value = next((res["predictions"][0][k] for k in keys if res["predictions"][0].get(k) is not None), None)
    if value is None:
        raise ValueError(f"The model '{res['model_name']}' returns no {what}.")
    return f"DEMO: {value}" if res["demo"] else str(value)


def predict_scalar(model_name: str, features_input: Any) -> str:
    """predict(model, features): the model's prediction (class, label or value) as VARCHAR; "DEMO: ..." for a sample model.
        SELECT predict('finance.risk.credit_model@champion', {'income': 75000, 'debt': 12000});"""
    return _pick(_score(model_name, features_input), ["prediction", "risk_tier", "alert_level"], "prediction")


def predict_score_scalar(model_name: str, features_input: Any) -> float:
    """predict_score(model, features): the probability, or the value of a regression, as DOUBLE. A number cannot be marked as a demo,
    so a sample model is refused here."""
    res = _score(model_name, features_input)
    if res["demo"]:
        raise ValueError(f"'{res['model_name']}' is a demo formula, not a trained model, and a number cannot show that. Use ai_predict(), which marks its result as a demo.")
    value = res["predictions"][0].get("score")
    if value is None:
        raise ValueError(f"The model '{res['model_name']}' returns no score, only a label. Use predict().")
    return float(value)


def ai_predict_scalar(model_name: str, features_input: Any) -> str:
    """ai_predict(model, features): the whole prediction as JSON, with "demo": true for a sample model."""
    res = _score(model_name, features_input)
    return json.dumps({**res["predictions"][0], "demo": res["demo"], "model_name": res["model_name"], "model_version": res["model_version"],
                       "stage": res["stage"]}, default=lambda v: float(v) if isinstance(v, decimal.Decimal) else str(v))


def ai_score_scalar(model_name: str, features_input: Any) -> float:
    """ai_score(model, features): the same as predict_score()."""
    return predict_score_scalar(model_name, features_input)


def ai_classify_scalar(model_name: str, features_input: Any) -> str:
    """ai_classify(model, features): the risk tier (from the probability) or the label. It does not classify text."""
    return _pick(_score(model_name, features_input), ["risk_tier", "alert_level", "label"], "label")


def ai_explain_scalar(model_name: str, features_input: Any) -> str:
    """ai_explain(model, features): the recommendation text. It does not explain the model."""
    return _pick(_score(model_name, features_input), ["recommendation"], "recommendation")


def ai_query_scalar(model_or_prompt: str, input_val: Any) -> str:
    """ai_query(model, features): a registered model's result, or an error: there is no LLM behind this function."""
    target = str(model_or_prompt).strip()
    from web.serving import resolve_model_and_version
    if resolve_model_and_version(target)[0]:
        return _pick(_score(target, input_val), ["risk_tier", "alert_level", "score", "prediction"], "prediction")
    raise ValueError(f"Model '{target[:100]}' not found. ai_query() only uses registered models; it does not call an LLM.")


def register_duckdb_ai_functions(duckdb_py_conn):
    """
    Registers the AI/ML SQL UDFs onto the provided DuckDB Python connection.
    Safe to call repeatedly; uses DuckDB create_function with native bindings.
    Supports both native DuckDB struct arguments and stringified JSON payloads.
    """
    if duckdb_py_conn is None:
        return

    # Check if conn has .con (e.g. DuckSession) or is already DuckDBPyConnection
    target_conn = getattr(duckdb_py_conn, "con", duckdb_py_conn)

    udf_specs = [
        ("predict", predict_scalar, "VARCHAR"),
        ("predict_score", predict_score_scalar, "DOUBLE"),
        ("ai_predict", ai_predict_scalar, "VARCHAR"),
        ("ai_score", ai_score_scalar, "DOUBLE"),
        ("ai_classify", ai_classify_scalar, "VARCHAR"),
        ("ai_explain", ai_explain_scalar, "VARCHAR"),
        ("ai_query", ai_query_scalar, "VARCHAR"),
    ]

    for name, fn, return_type in udf_specs:
        try:
            try:
                target_conn.remove_function(name)
            except Exception:
                pass
            # Register with dynamic parameter type inference so both STRUCT and VARCHAR are accepted
            target_conn.create_function(name, fn, return_type=return_type)
        except Exception as e:
            # Fallback for DuckDB versions requiring explicit parameter types
            try:
                target_conn.create_function(name, fn, ["VARCHAR", "VARCHAR"], return_type)
            except Exception as e2:
                logger.warning(f"Could not register DuckDB UDF '{name}': {e2}")

    logger.info("Successfully registered DuckDB SQL AI UDFs: predict, predict_score, ai_predict, ai_score, ai_classify, ai_explain, ai_query")
