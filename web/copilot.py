"""
SQL Copilot & context-aware autocomplete for the studio.
Provides:
1. In-memory cached Unity Catalog autocomplete metadata for Monaco SQL Editor
   (catalogs, schemas, tables, columns with data types, SQL keywords, DuckDB functions).
2. Inline Copilot (Ctrl+I) natural-language-to-SQL generation with schema injection,
   multi-model provider support (Ollama, LM Studio, Cloud APIs), and offline heuristic fallback.
"""

import os
import time
import json
import re
import logging
from typing import Dict, Any, List, Optional, Tuple

logger = logging.getLogger("localspark.copilot")

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
if not os.path.exists(WAREHOUSE_DIR):
    local_alt = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "warehouse"))
    if os.path.exists(local_alt):
        WAREHOUSE_DIR = local_alt

# ==================== AUTOCOMPLETE METADATA ====================

_AUTOCOMPLETE_CACHE: Dict[str, Any] = {"data": None, "cached_at": 0.0}
AUTOCOMPLETE_CACHE_TTL = 10.0  # seconds

DUCKDB_KEYWORDS = [
    "SELECT", "FROM", "WHERE", "GROUP BY", "ORDER BY", "HAVING", "LIMIT", "OFFSET",
    "JOIN", "INNER JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL OUTER JOIN", "CROSS JOIN",
    "ON", "USING", "AS", "AND", "OR", "NOT", "IN", "BETWEEN", "LIKE", "ILIKE",
    "IS NULL", "IS NOT NULL", "DISTINCT", "ALL", "UNION", "UNION ALL", "INTERSECT", "EXCEPT",
    "WITH", "CREATE TABLE", "CREATE VIEW", "INSERT INTO", "MERGE INTO", "UPDATE", "DELETE",
    "DROP TABLE", "ALTER TABLE", "SHOW TABLES", "DESCRIBE", "EXPLAIN", "PRAGMA",
    "CASE", "WHEN", "THEN", "ELSE", "END", "CAST", "TRUE", "FALSE", "NULL", "ASC", "DESC"
]

DUCKDB_FUNCTIONS = [
    {"name": "COUNT", "signature": "COUNT(*)", "detail": "Aggregate: Counts rows or non-null values", "snippet": "COUNT(${1:*})"},
    {"name": "SUM", "signature": "SUM(col)", "detail": "Aggregate: Computes sum of numeric column", "snippet": "SUM(${1:column})"},
    {"name": "AVG", "signature": "AVG(col)", "detail": "Aggregate: Computes arithmetic mean", "snippet": "AVG(${1:column})"},
    {"name": "MIN", "signature": "MIN(col)", "detail": "Aggregate: Returns minimum value", "snippet": "MIN(${1:column})"},
    {"name": "MAX", "signature": "MAX(col)", "detail": "Aggregate: Returns maximum value", "snippet": "MAX(${1:column})"},
    {"name": "ROUND", "signature": "ROUND(val, [decimals])", "detail": "Math: Rounds numeric expression", "snippet": "ROUND(${1:val}, ${2:2})"},
    {"name": "COALESCE", "signature": "COALESCE(val1, val2, ...)", "detail": "Conditional: Returns first non-null argument", "snippet": "COALESCE(${1:val1}, ${2:val2})"},
    {"name": "NULLIF", "signature": "NULLIF(val1, val2)", "detail": "Conditional: Returns null if arguments are equal", "snippet": "NULLIF(${1:val1}, ${2:val2})"},
    {"name": "DATE_TRUNC", "signature": "DATE_TRUNC('part', timestamp)", "detail": "Date: Truncates timestamp to specified granularity", "snippet": "DATE_TRUNC('${1:month}', ${2:timestamp})"},
    {"name": "DATE_DIFF", "signature": "DATE_DIFF('part', start, end)", "detail": "Date: Computes difference between dates", "snippet": "DATE_DIFF('${1:day}', ${2:start_date}, ${3:end_date})"},
    {"name": "STRFTIME", "signature": "STRFTIME(ts, 'format')", "detail": "Date: Formats timestamp as string", "snippet": "STRFTIME(${1:timestamp}, '${2:%Y-%m-%d}')"},
    {"name": "NOW", "signature": "NOW()", "detail": "Date: Returns current date and time", "snippet": "NOW()"},
    {"name": "CONCAT", "signature": "CONCAT(str1, str2, ...)", "detail": "String: Concatenates string arguments", "snippet": "CONCAT(${1:str1}, ${2:str2})"},
    {"name": "SUBSTRING", "signature": "SUBSTRING(str, start, [len])", "detail": "String: Extracts substring", "snippet": "SUBSTRING(${1:str}, ${2:1}, ${3:10})"},
    {"name": "UPPER", "signature": "UPPER(str)", "detail": "String: Converts string to uppercase", "snippet": "UPPER(${1:str})"},
    {"name": "LOWER", "signature": "LOWER(str)", "detail": "String: Converts string to lowercase", "snippet": "LOWER(${1:str})"},
    {"name": "TRIM", "signature": "TRIM(str)", "detail": "String: Strips leading and trailing whitespace", "snippet": "TRIM(${1:str})"},
    {"name": "REGEXP_MATCHES", "signature": "REGEXP_MATCHES(str, 'regex')", "detail": "Regex: Pattern matching predicate", "snippet": "REGEXP_MATCHES(${1:str}, '${2:pattern}')"},
    {"name": "ROW_NUMBER", "signature": "ROW_NUMBER() OVER (...)", "detail": "Window: Assigns sequential integer per partition", "snippet": "ROW_NUMBER() OVER (PARTITION BY ${1:dept} ORDER BY ${2:salary} DESC)"},
    {"name": "DENSE_RANK", "signature": "DENSE_RANK() OVER (...)", "detail": "Window: Assigns rank without gaps", "snippet": "DENSE_RANK() OVER (ORDER BY ${1:salary} DESC)"},
    {"name": "delta_scan", "signature": "delta_scan(path, [version => N])", "detail": "Delta Lake: Vectorized Delta table scan with optional time-travel", "snippet": "delta_scan('${1:path}', version => ${2:0})"},
    {"name": "read_parquet", "signature": "read_parquet('path/*.parquet')", "detail": "DuckDB: Direct scan of Parquet files", "snippet": "read_parquet('${1:path/*.parquet}')"},
    {"name": "predict", "signature": "predict('model_name', features)", "detail": "MLflow: Evaluates model and returns predicted class or regression value as VARCHAR", "snippet": "predict('${1:model_name}', {'${2:input}': ${3:1.0}})"},
    {"name": "predict_score", "signature": "predict_score('model_name', features)", "detail": "MLflow: Evaluates model and returns primary probability or score as DOUBLE", "snippet": "predict_score('${1:model_name}', {'${2:input}': ${3:1.0}})"},
    {"name": "ai_predict", "signature": "ai_predict('model_name', json_object(...))", "detail": "MLflow Inference: Runs model prediction and returns JSON result with metadata", "snippet": "ai_predict('${1:model_name}', json_object('${2:key}', ${3:val}))"},
    {"name": "ai_score", "signature": "ai_score('model_name', json_object(...))", "detail": "MLflow Inference: Returns primary continuous probability/score as DOUBLE", "snippet": "ai_score('${1:model_name}', json_object('${2:key}', ${3:val}))"},
    {"name": "ai_classify", "signature": "ai_classify('model_name', json_object(...))", "detail": "MLflow Inference: Returns predicted category or risk tier as VARCHAR", "snippet": "ai_classify('${1:model_name}', json_object('${2:key}', ${3:val}))"},
    {"name": "ai_explain", "signature": "ai_explain('model_name', json_object(...))", "detail": "JSON: the prediction and each input's contribution (tree models only)", "snippet": "ai_explain('${1:model_name}', json_object('${2:key}', ${3:val}))"},
    {"name": "ai_query", "signature": "ai_query('model_or_endpoint', json_object(...))", "detail": "A registered model's result; does not call an LLM", "snippet": "ai_query('${1:model_name}', json_object('${2:key}', ${3:val}))"}
]


def invalidate_autocomplete_cache():
    """Invalidates the in-memory autocomplete cache."""
    _AUTOCOMPLETE_CACHE["data"] = None
    _AUTOCOMPLETE_CACHE["cached_at"] = 0.0


def autocomplete_for(user: Dict[str, Any], conn=None) -> Dict[str, Any]:
    """The autocomplete metadata limited to what `user` may read (the cache behind it holds every catalog)."""
    from web.permissions import table_reader
    can_read = table_reader(user)
    data = get_autocomplete_metadata(conn)
    tables = [t for t in data["tables"] if can_read(t["catalog"], t["schema"], t["name"])]
    names = {t["canonical_name"] for t in tables}
    catalogs = []
    for cat in data["catalogs"]:
        schemas = [{"name": s["name"], "tables": kept} for s in cat["schemas"]
                   if (kept := [t for t in s["tables"] if f"{cat['id']}.{s['name']}.{t}" in names]) or can_read(cat["id"])]
        if schemas or can_read(cat["id"]):
            catalogs.append({**cat, "schemas": schemas})
    return {**data, "catalogs": catalogs, "tables": tables, "columns": [c for c in data["columns"] if c["canonical_table_name"] in names]}


def get_autocomplete_metadata(conn=None) -> Dict[str, Any]:
    """
    Returns complete Unity Catalog metadata structured for Monaco's completion provider:
    - catalogs: List of registered catalogs and their schemas
    - tables: List of table objects with column schemas and data types
    - columns: Unique column index mapping columns to parent tables
    - keywords: DuckDB SQL keywords
    - functions: Analytical, date, window, and delta functions with snippets
    """
    now = time.time()
    if _AUTOCOMPLETE_CACHE["data"] is not None and (now - _AUTOCOMPLETE_CACHE["cached_at"]) < AUTOCOMPLETE_CACHE_TTL:
        return _AUTOCOMPLETE_CACHE["data"]

    from web.warehouses import sync_catalogs_with_duckrun, load_catalogs

    should_close = False
    if conn is None:
        try:
            import duckrun
            conn = duckrun.connect(WAREHOUSE_DIR, read_only=True)
            sync_catalogs_with_duckrun(conn)
            should_close = True
        except Exception as e:
            logger.warning(f"Could not open duckrun connection for autocomplete: {e}")
            conn = None

    catalogs_dict: Dict[str, Dict[str, Any]] = {}
    tables_list: List[Dict[str, Any]] = []
    columns_flat: List[Dict[str, Any]] = []

    # Initialize registered catalogs
    try:
        registered_catalogs = load_catalogs()
        for cat in registered_catalogs:
            cat_id = cat.get("id", "warehouse")
            catalogs_dict[cat_id] = {
                "id": cat_id,
                "name": cat.get("name", cat_id),
                "schemas": {}
            }
    except Exception:
        catalogs_dict["warehouse"] = {"id": "warehouse", "name": "Local Warehouse", "schemas": {}}

    if "warehouse" not in catalogs_dict:
        catalogs_dict["warehouse"] = {"id": "warehouse", "name": "Local Warehouse", "schemas": {}}

    if conn is not None:
        try:
            rows = conn.sql("SHOW ALL TABLES").fetchall()
            for row in rows:
                cat_name = row[0]
                schema_name = row[1]
                tbl_name = row[2]
                col_names = row[3]
                col_types = row[4]

                if tbl_name.startswith("__") or tbl_name.startswith("sqlite_"):
                    continue

                full_ident = f"{cat_name}.{schema_name}.{tbl_name}" if cat_name != "warehouse" else tbl_name
                canonical_ident = f"{cat_name}.{schema_name}.{tbl_name}"

                cols = []
                for cname, ctype in zip(col_names, col_types):
                    clean_type = str(ctype).upper()
                    col_obj = {"name": cname, "type": clean_type}
                    cols.append(col_obj)
                    columns_flat.append({
                        "name": cname,
                        "type": clean_type,
                        "table_name": tbl_name,
                        "full_table_name": full_ident,
                        "canonical_table_name": canonical_ident
                    })

                tbl_obj = {
                    "name": tbl_name,
                    "full_name": full_ident,
                    "canonical_name": canonical_ident,
                    "catalog": cat_name,
                    "schema": schema_name,
                    "columns": cols,
                    "column_count": len(cols)
                }
                tables_list.append(tbl_obj)

                if cat_name not in catalogs_dict:
                    catalogs_dict[cat_name] = {"id": cat_name, "name": cat_name, "schemas": {}}
                if schema_name not in catalogs_dict[cat_name]["schemas"]:
                    catalogs_dict[cat_name]["schemas"][schema_name] = []
                catalogs_dict[cat_name]["schemas"][schema_name].append(tbl_name)

        except Exception as e:
            logger.error(f"Error executing SHOW ALL TABLES for autocomplete: {e}")
        finally:
            if should_close:
                try:
                    conn.close()
                except Exception:
                    pass

    # Transform catalogs to nested list
    catalogs_list = []
    for cat_id, cat_info in catalogs_dict.items():
        schemas_list = []
        for s_name, s_tables in cat_info["schemas"].items():
            schemas_list.append({"name": s_name, "tables": s_tables})
        catalogs_list.append({
            "id": cat_id,
            "name": cat_info["name"],
            "schemas": schemas_list
        })

    result = {
        "catalogs": catalogs_list,
        "tables": tables_list,
        "columns": columns_flat,
        "keywords": DUCKDB_KEYWORDS,
        "functions": DUCKDB_FUNCTIONS
    }

    _AUTOCOMPLETE_CACHE["data"] = result
    _AUTOCOMPLETE_CACHE["cached_at"] = now
    return result


# ==================== INLINE COPILOT (Ctrl+I) ====================

from web.genie import LOCAL_PROVIDER, LLM_ROLES, local_provider  # noqa: E402  (one rule for the copilot and Ask Data)
NO_LLM = ("No LLM is set up for the SQL copilot. An administrator can set up the local server under Settings > LLM "
          "(ai_query, for administrators and power users) or an Ollama / LM Studio server.")


def providers_for(user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The LLMs this user's copilot can use: the detected ones (Ollama, LM Studio, cloud keys) and, for administrators and power
    users, the ai_query server with its allowed models. Never a keyword engine, never a server address."""
    from web.genie import get_available_providers
    info = get_available_providers()
    providers = [{k: v for k, v in p.items() if k != "host"} for p in info.get("providers", []) if p.get("id") != "heuristic"]
    default_provider = info.get("default_provider") if info.get("default_provider") != "heuristic" else ""
    default_model = info.get("default_model") if default_provider else ""
    local = local_provider(user)
    if local:
        providers.insert(0, local)
        default_provider, default_model = LOCAL_PROVIDER, local["models"][0]
    return {"providers": providers, "default_provider": default_provider, "default_model": default_model}


def _sql_from_answer(text: str) -> Dict[str, Any]:
    """The model's JSON answer, or the SQL of a fenced code block. No SQL = ValueError (never a guessed query)."""
    from web.genie import extract_json_from_text
    try:
        out = extract_json_from_text(text or "")
    except ValueError:
        out = {}
    if not (isinstance(out, dict) and str(out.get("sql") or "").strip()):
        m = re.search(r"```(?:sql)?\s*(.+?)\s*```", text or "", re.IGNORECASE | re.DOTALL)
        if not m:
            raise ValueError("the model did not return a SQL statement")
        out = {"sql": m.group(1).strip(), "explanation": ""}
    return out


def generate_copilot_sql(
    prompt: str,
    current_query: Optional[str] = None,
    selection: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    conn=None,
    user: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """DuckDB SQL for a request in plain words, from an LLM. Without a usable LLM, or when it fails, an error: the copilot never
    invents a query (hand test J2: a keyword engine answered with `SELECT * FROM <first table>` and dev-only demo tables)."""
    from web.genie import extract_schema_context, call_ollama, call_lmstudio, call_openai, call_gemini, call_anthropic
    from web.permissions import table_reader

    available = providers_for(user)
    ids = {p["id"]: p for p in available["providers"]}
    selected_provider = provider or available["default_provider"]
    selected_model = model or (available["default_model"] if selected_provider == available["default_provider"] else "") \
        or ((ids.get(selected_provider) or {}).get("models") or [""])[0]

    def fail(msg: str) -> Dict[str, Any]:
        return {"success": False, "error": msg, "provider": selected_provider or None, "model": selected_model or None}

    if not selected_provider:
        return fail(NO_LLM)
    if selected_provider == LOCAL_PROVIDER and (user or {}).get("role") not in LLM_ROLES:
        return fail("The local LLM server (ai_query) is for administrators and power users.")
    if selected_provider not in ids:
        return fail(f"The LLM provider '{selected_provider}' is not available for the SQL copilot.")

    schema_info = extract_schema_context(conn, can_read=table_reader(user))
    from web import semantics
    logger.info(f"Copilot generating SQL with provider={selected_provider}, model={selected_model}")

    context_text = ""
    if selection and selection.strip():
        context_text = f"\nUser has highlighted the following query selection in editor:\n```sql\n{selection.strip()}\n```\n"
    elif current_query and current_query.strip():
        context_text = f"\nCurrent query in editor:\n```sql\n{current_query.strip()}\n```\n"

    system_prompt = f"""You are the SQL copilot of a local Delta Lakehouse whose engine is DuckDB.
Write or edit DuckDB SQL for the user's request.

Tables the user can read (catalog.schema.table, columns and a few sample rows):
{schema_info.get('schema_summary', '')}{semantics.block_for(user, prompt, schema_info)}
Rules:
1. Use ONLY the tables and columns listed above, with their exact names; prefer fully qualified names (catalog.schema.table).
   If the request names a table that is not listed, say so in the explanation and do not invent one.
2. Write valid DuckDB SQL.
3. When editing the current query, keep what the user did not ask to change.
4. For questions about the catalogue itself (which catalogs, schemas or tables exist), query information_schema.tables: its
   columns are table_catalog, table_schema, table_name and table_type (lakehouse tables are of type 'VIEW'), and
   information_schema.columns for columns. It holds no row counts: count rows with COUNT(*) per table.
5. Time spans and periods: hours between two timestamps a and b = epoch(b - a) / 3600 or date_diff('hour', a, b) (whole hours);
   never strftime('%s', ...), which DuckDB does not know. A period such as the year 2025 is ts >= '2025-01-01' AND ts < '2026-01-01'
   (or year(ts) = 2025), never <= its last day, which drops everything after midnight of that day.
6. When business definitions are listed, use their join columns, the SQL of their terms and the style of their example SQL.
7. Answer with ONLY a JSON object, no markdown fence: {{"sql": "...", "explanation": "one sentence", "tables_used": ["catalog.schema.table"]}}
"""
    user_message = f"{prompt.strip()}{context_text}"
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}]

    try:
        if selected_provider == LOCAL_PROVIDER:
            from web import ai_llm
            answer = ai_llm.chat(selected_model, user_message, ai_llm.new_budget(), system=system_prompt, user=user, feature="copilot")
            raw = _sql_from_answer(answer or "")
        else:
            from web.genie import get_available_providers
            info = get_available_providers()
            if selected_provider == "ollama" and info.get("ollama_host"):
                raw = call_ollama(info["ollama_host"], selected_model, messages, user=user, feature="copilot")
            elif selected_provider == "lmstudio" and info.get("lmstudio_host"):
                raw = call_lmstudio(info["lmstudio_host"], selected_model, messages, user=user, feature="copilot")
            elif selected_provider == "openai":
                raw = call_openai(selected_model, messages, user=user, feature="copilot")
            elif selected_provider == "gemini":
                raw = call_gemini(selected_model, messages, user=user, feature="copilot")
            elif selected_provider == "anthropic":
                raw = call_anthropic(selected_model, messages, user=user, feature="copilot")
            else:
                return fail(f"The LLM provider '{selected_provider}' is not available for the SQL copilot.")
        sql = str(raw.get("sql") or "").strip()
        if not sql:
            raise ValueError("the model did not return a SQL statement")
    except Exception as e:
        logger.warning(f"Copilot LLM call failed: {e}")
        return fail(f"The copilot could not get SQL from {selected_provider} / {selected_model}: {e}")

    tables_used = []
    for t in schema_info.get("tables", []):
        t_name = t.get("name", "")
        if t_name and re.search(rf"\b{re.escape(t_name)}\b", sql, re.IGNORECASE) and t_name not in tables_used:
            tables_used.append(t_name)
    return {
        "success": True,
        "sql": sql,
        "explanation": str(raw.get("explanation") or ""),
        "tables_used": tables_used or list(raw.get("tables_used") or []),
        "provider": selected_provider,
        "model": selected_model,
    }
