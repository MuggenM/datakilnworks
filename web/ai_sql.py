"""
SQL-Native AI & ML Model Inference Engine for Data Kiln Works.
Provides the SQL AI and model functions:
- ai_predict(model_name, features_json) -> JSON string with full prediction metadata
- ai_score(model_name, features_json)   -> DOUBLE primary score / probability
- ai_classify(model_name, features_json)-> VARCHAR predicted class / risk tier / alert level
- ai_query(model_name, input_val)       -> VARCHAR a registered model's result; with an allowed LLM model (admins and power
                                          users, SQL editor only) the local LLM's answer: execute_sql rewrites the call
                                          to ai_query_llm('<token>', model, text) with this statement's budget (web/ai_llm.py)
- ai_explain(model_name, features_json) -> VARCHAR recommendation text
A prediction that cannot be made fails the query; a sample model's result is marked DEMO.

Works natively across local DuckDB queries, clustered compute nodes, and Monaco SQL Editor.
"""

import decimal
import json
import logging
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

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


FUNCTIONS: Dict[str, str] = {"predict": "VARCHAR", "predict_score": "DOUBLE", "ai_predict": "VARCHAR", "ai_score": "DOUBLE",
                              "ai_classify": "VARCHAR", "ai_explain": "VARCHAR", "ai_query": "VARCHAR"}


def _score_many(name: str, features: List[Any]) -> Dict[str, Any]:
    """The answers for several records of one model, in one call. An error must fail the query: a placeholder in a column (0.0,
    "UNKNOWN") reads like a prediction."""
    from web.serving import PredictionError, score_model
    try:
        return score_model(name, {"dataframe_records": [parse_features(f) for f in features]})
    except PredictionError as e:
        raise PredictionError(f"No prediction from '{name}': {e}.") from None


def _pick(res: Dict[str, Any], p: Dict[str, Any], keys: List[str], what: str) -> str:
    value = next((p[k] for k in keys if p.get(k) is not None), None)
    if value is None:
        raise ValueError(f"The model '{res['model_name']}' returns no {what}.")
    return f"DEMO: {value}" if res["demo"] else str(value)


def _number(res: Dict[str, Any], p: Dict[str, Any]) -> float:
    """predict_score / ai_score: the probability, or the value of a regression. A number cannot be marked as a demo, so a sample model
    is refused here."""
    if res["demo"]:
        raise ValueError(f"'{res['model_name']}' is a demo formula, not a trained model, and a number cannot show that. Use ai_predict(), which marks its result as a demo.")
    value = p.get("score")
    if value is None:
        raise ValueError(f"The model '{res['model_name']}' returns no score, only a label. Use predict().")
    return float(value)


def _value(function: str, res: Dict[str, Any], p: Dict[str, Any]) -> Any:
    if function == "predict":
        return _pick(res, p, ["prediction", "risk_tier", "alert_level"], "prediction")
    if function in ("predict_score", "ai_score"):
        return _number(res, p)
    if function == "ai_predict":
        return json.dumps({**p, "demo": res["demo"], "model_name": res["model_name"], "model_version": res["model_version"],
                           "stage": res["stage"]}, default=lambda v: float(v) if isinstance(v, decimal.Decimal) else str(v))
    if function == "ai_classify":
        return _pick(res, p, ["risk_tier", "alert_level", "label"], "label")
    if function == "ai_explain":
        return _pick(res, p, ["recommendation"], "recommendation")
    return _pick(res, p, ["risk_tier", "alert_level", "score", "prediction"], "prediction")         # ai_query


def apply(function: str, calls: List[Tuple[Any, Any]]) -> List[Any]:
    """The values of one model function for many (model, features) calls, in order: the SQL editor's own rules, with ONE scoring call
    per model (notebooks send a whole DuckDB vector, POST /api/kernel/model-functions). A NULL model or NULL features give NULL. Any
    error fails the whole call with the text the SQL editor shows."""
    if function not in FUNCTIONS:
        raise ValueError(f"unknown model function '{function}'")
    groups: Dict[str, List[int]] = {}
    for i, (model, features) in enumerate(calls):
        if model is not None and features is not None:
            groups.setdefault(str(model).strip(), []).append(i)
    out: List[Any] = [None] * len(calls)
    for name, rows in groups.items():
        if function == "ai_query":
            from web.serving import resolve_model_and_version
            if not resolve_model_and_version(name)[0]:
                raise ValueError(f"Model '{name[:100]}' not found. ai_query() only uses registered models; it does not call an LLM.")
        res = _score_many(name, [calls[i][1] for i in rows])
        for i, p in zip(rows, res["predictions"]):
            out[i] = _value(function, res, p)
    return out


def predict_scalar(model_name: str, features_input: Any) -> str:
    """predict(model, features): the model's prediction (class, label or value) as VARCHAR; "DEMO: ..." for a sample model.
        SELECT predict('finance.risk.credit_model@champion', {'income': 75000, 'debt': 12000});"""
    return apply("predict", [(model_name, features_input)])[0]


def predict_score_scalar(model_name: str, features_input: Any) -> float:
    """predict_score(model, features): the probability, or the value of a regression, as DOUBLE; refused for a sample model."""
    return apply("predict_score", [(model_name, features_input)])[0]


def ai_predict_scalar(model_name: str, features_input: Any) -> str:
    """ai_predict(model, features): the whole prediction as JSON, with "demo": true for a sample model."""
    return apply("ai_predict", [(model_name, features_input)])[0]


def ai_score_scalar(model_name: str, features_input: Any) -> float:
    """ai_score(model, features): the same as predict_score()."""
    return apply("ai_score", [(model_name, features_input)])[0]


def ai_classify_scalar(model_name: str, features_input: Any) -> str:
    """ai_classify(model, features): the risk tier (from the probability) or the label. It does not classify text."""
    return apply("ai_classify", [(model_name, features_input)])[0]


def ai_explain_scalar(model_name: str, features_input: Any) -> str:
    """ai_explain(model, features): the recommendation text. It does not explain the model."""
    return apply("ai_explain", [(model_name, features_input)])[0]


def ai_query_scalar(model_or_prompt: str, input_val: Any) -> str:
    """ai_query(model, features): a registered model's result, or an error: there is no LLM behind this function."""
    return apply("ai_query", [(model_or_prompt, input_val)])[0]


# -- ai_query with an LLM ---------------------------------------------------------------------------------------------------------
RESERVED = "ai_query_llm"
_RESERVED_RE = re.compile(r"ai_query_llm", re.IGNORECASE)
_BUDGETS: Dict[str, Any] = {}          # statement token -> web.ai_llm.Budget, only while that statement runs
_BUDGETS_LOCK = threading.Lock()


def mentions_reserved(sql: str) -> bool:
    """The reserved function's name anywhere in a user's text (quoted, any case, even in a string or comment): refused for everyone."""
    return bool(_RESERVED_RE.search(sql or ""))


def _ai_query_calls(tree) -> List[Any]:
    from sqlglot import exp
    return [fn for fn in tree.find_all(exp.Anonymous) if fn.name.lower() == "ai_query"]


def _names_registered_model(fn) -> bool:
    from sqlglot import exp
    args = fn.expressions
    if not args or not (isinstance(args[0], exp.Literal) and args[0].is_string):
        return False
    name = args[0].this.strip()
    from web import llm_settings
    if name in (llm_settings.load_llm_config().get("ai_query_models") or []):
        return False          # an allowed LLM's name stays the LLM: a registered model of the same name never takes its rows
    from web.serving import resolve_model_and_version
    try:
        return bool(resolve_model_and_version(name)[0])
    except Exception:
        return False


def _parse(sql: str):
    import sqlglot
    trees = sqlglot.parse(sql, read="duckdb")
    if not trees or any(t is None for t in trees):
        raise ValueError("unparsable")
    return trees


def detect_llm_use(sql: str) -> bool:
    """True when the statement calls ai_query with anything but the literal name of a registered model (any case, quoted, in a CTE,
    subquery or view definition). SQL that names ai_query and cannot be parsed counts as LLM use (fail closed)."""
    if "ai_query" not in (sql or "").lower():
        return False
    try:
        trees = _parse(sql)
    except Exception:
        return True
    return any(not _names_registered_model(fn) for t in trees for fn in _ai_query_calls(t))


def llm_problem(sql: str) -> Optional[str]:
    """Why a statement that uses the LLM cannot run, or None."""
    from sqlglot import exp
    try:
        trees = _parse(sql)
    except Exception:
        return "ai_query with an LLM needs SQL that can be checked; this statement could not be parsed"
    for t in trees:
        if isinstance(t, exp.Create) and (t.args.get("kind") or "").upper() in ("VIEW", "MACRO", "FUNCTION"):
            return "ai_query with an LLM cannot be stored in a view or macro: run it in a query"
        for fn in _ai_query_calls(t):
            if not _names_registered_model(fn) and len(fn.expressions) != 2:
                return "ai_query with an LLM takes two arguments: the model and the text"
    return None


def rewrite_for_budget(sql: str, token: str) -> str:
    """Every ai_query call that uses an LLM becomes ai_query_llm('<token>', model, text); registered-model calls stay ai_query."""
    from sqlglot import exp
    trees = _parse(sql)
    for t in trees:
        for fn in _ai_query_calls(t):
            if _names_registered_model(fn):
                continue
            model, text = fn.expressions
            fn.replace(exp.Anonymous(this=RESERVED, expressions=[
                exp.Literal.string(token),
                exp.Cast(this=model.copy(), to=exp.DataType.build("VARCHAR")),
                exp.Cast(this=text.copy(), to=exp.DataType.build("VARCHAR"))]))
    return ";\n".join(t.sql(dialect="duckdb") for t in trees)


def register_budget(token: str, budget) -> None:
    with _BUDGETS_LOCK:
        _BUDGETS[token] = budget


def drop_budget(token: str) -> None:
    with _BUDGETS_LOCK:
        _BUDGETS.pop(token, None)


def ai_query_llm_scalar(token: str, model: str, text: str) -> Optional[str]:
    """The rewritten ai_query: only with the token of a statement that is running now."""
    with _BUDGETS_LOCK:
        budget = _BUDGETS.get(token)
    if budget is None:
        raise ValueError("ai_query_llm is reserved for ai_query; it cannot be called directly")
    from web import ai_llm
    try:
        return ai_llm.chat(model, text, budget)
    except ai_llm.AiQueryError as e:
        raise ValueError(f"ai_query: {e}")


def register_duckdb_ai_functions(duckdb_py_conn, llm: bool = False):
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

    if llm:          # the studio's own connection only (never a compute node): the target of the ai_query rewrite
        try:
            try:
                target_conn.remove_function(RESERVED)
            except Exception:
                pass
            target_conn.create_function(RESERVED, ai_query_llm_scalar, ["VARCHAR", "VARCHAR", "VARCHAR"], "VARCHAR")
        except Exception as e:
            logger.warning(f"Could not register DuckDB UDF '{RESERVED}': {e}")
    logger.info("Successfully registered DuckDB SQL AI UDFs: predict, predict_score, ai_predict, ai_score, ai_classify, ai_explain, ai_query")
