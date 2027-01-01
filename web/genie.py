"""
Genie: conversational text-to-SQL for the lakehouse.
Provides natural language querying over local Delta Lakehouse tables using
local Ollama models or remote LLM APIs (Gemini/OpenAI/Anthropic). Without a model it answers that none is available:
it never invents a query (the rule-based engine that guessed one was removed, like the copilot's).
"""

import os
import sys
import json
import time
import re
import uuid
import logging
import datetime
import threading
from typing import Dict, Any, List, Optional, Tuple
import requests

logger = logging.getLogger("localspark.genie")

WAREHOUSE_DIR = os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
CHATS_FILE = os.path.join(METADATA_DIR, "genie_chats.json")
DB_PATH = os.path.join(METADATA_DIR, "history.db")

os.makedirs(METADATA_DIR, exist_ok=True)

# Candidate host addresses for Ollama (handles host networking, docker rootless, bridge)
OLLAMA_CANDIDATE_HOSTS = [
    os.environ.get("OLLAMA_HOST", ""),
    "http://10.0.2.2:11434",        # Docker rootless default host gateway
    "http://host.docker.internal:11434",
    "http://172.17.0.1:11434",      # Standard docker0 host gateway
    "http://localhost:11434",       # Direct host / port forward
    "http://127.0.0.1:11434"
]

def detect_ollama() -> Tuple[Optional[str], List[str]]:
    """Detects active Ollama server and lists available models."""
    for host in OLLAMA_CANDIDATE_HOSTS:
        if not host:
            continue
        host = host.rstrip("/")
        if not host.startswith("http"):
            host = f"http://{host}"
        try:
            res = requests.get(f"{host}/api/tags", timeout=1.5)
            if res.status_code == 200:
                data = res.json()
                models = [m["name"] for m in data.get("models", [])]
                return host, models
        except Exception:
            continue
    return None, []

# Candidate host addresses for LM Studio (port 1234)
LMSTUDIO_CANDIDATE_HOSTS = [
    os.environ.get("LMSTUDIO_HOST", ""),
    os.environ.get("LM_STUDIO_HOST", ""),
    "http://10.0.2.2:1234",          # Docker rootless default host gateway
    "http://host.docker.internal:1234",
    "http://172.17.0.1:1234",        # Standard docker0 host gateway
    "http://localhost:1234",         # Direct host / port forward
    "http://127.0.0.1:1234"
]

def detect_lmstudio() -> Tuple[Optional[str], List[str], List[str]]:
    """Detects active LM Studio server, listing loaded and available models."""
    for host in LMSTUDIO_CANDIDATE_HOSTS:
        if not host:
            continue
        host = host.rstrip("/")
        if not host.startswith("http"):
            host = f"http://{host}"
        try:
            # Try LM Studio native /api/v0/models to check loaded state
            res = requests.get(f"{host}/api/v0/models", timeout=1.5)
            if res.status_code == 200:
                data = res.json()
                raw_models = data.get("data", [])
                loaded_models = [m["id"] for m in raw_models if m.get("state") == "loaded"]
                other_models = [m["id"] for m in raw_models if m.get("state") != "loaded"]
                all_models = loaded_models + other_models
                return host, all_models, loaded_models
            
            # Fallback to standard OpenAI-compatible /v1/models
            res = requests.get(f"{host}/v1/models", timeout=1.5)
            if res.status_code == 200:
                data = res.json()
                models = [m["id"] for m in data.get("data", [])]
                return host, models, []
        except Exception:
            continue
    return None, [], []

LOCAL_PROVIDER = "local"
LLM_ROLES = ("admin", "power_user")       # the same people as ai_query with an LLM


class ModelUnavailableError(RuntimeError):
    """The model's machine is busy or a pinned model is in the way: the text is the whole message for the user."""


def local_provider(user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Kept for older callers: the first OpenAI-compatible server this user may pick from, as a provider (see web/llm_catalogue.py)."""
    from web import llm_catalogue
    for p in llm_catalogue.picker(user, probe_timeout=1.0)["providers"]:
        if p.get("type") in llm_catalogue.RESTRICTED_TYPES:
            return p
    return None


def providers_for_user(user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The models this user may pick (web/llm_catalogue.py picker): one entry per LLM server, its ticked models by alias. Asks each
    server what is loaded: call it off the event loop."""
    from web import llm_catalogue
    return llm_catalogue.picker(user)


def call_model(alias: str, messages: List[Dict[str, str]], budget=None, user=None, feature: str = "ask_data",
               raw: bool = False, max_input: Optional[int] = None) -> Dict[str, Any]:
    """One chat with the model of this alias, on its server: local servers through web/ai_llm.py (address checks, the catalogue's
    loading, the gateway), cloud providers through call_openai / call_gemini / call_anthropic. RuntimeError with the reason."""
    from web import llm_catalogue
    try:
        entry = llm_catalogue.resolve(alias)
    except llm_catalogue.UnknownModel:
        raise RuntimeError(f"the model {alias} is not offered")
    if not llm_catalogue.may_use(entry, user):
        raise RuntimeError(f"the model {entry.alias} is not available to your role")
    cloud = {"cloud_openai": call_openai, "cloud_gemini": call_gemini, "cloud_anthropic": call_anthropic}.get(entry.server["type"])
    if cloud:
        return cloud(entry.model_id, messages, raw=raw, user=user, feature=feature, alias=entry.alias)   # the gateway sees the alias
    return call_local(entry.alias, messages, budget, user=user, feature=feature, raw=raw, max_input=max_input)


def call_local(model: str, messages: List[Dict[str, str]], budget=None, user=None, feature: str = "ask_data",
               raw: bool = False, max_input: Optional[int] = None) -> Dict[str, Any]:
    """Ask Data through the ai_query server: `messages` = system, earlier turns, question (the shape call_ollama gets). The same
    address checks, allowed models, no proxy and no redirect as ai_query (web/ai_llm.py)."""
    from web import ai_llm
    system = messages[0]["content"] if messages and messages[0].get("role") == "system" else None
    rest = messages[1:] if system is not None else list(messages)
    try:
        answer = ai_llm.chat(model, rest[-1]["content"], budget or ai_llm.new_budget(), system=system, history=rest[:-1],
                             user=user, feature=feature, **({"max_input": max_input} if max_input else {}))
    except ai_llm.ModelUnavailable as e:
        raise ModelUnavailableError(str(e))
    except ai_llm.AiQueryError as e:
        raise RuntimeError(str(e))
    if raw:
        return {"_raw": answer or ""}
    return extract_json_from_text(answer or "")


def get_available_providers() -> Dict[str, Any]:
    """Returns detected LLM providers and configuration status."""
    ollama_host, ollama_models = detect_ollama()
    lmstudio_host, lmstudio_models, lmstudio_loaded = detect_lmstudio()
    
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()

    providers = []
    default_provider = ""          # no model: Ask Data says so, it never guesses a query
    default_model = ""

    # 1. Ollama (Local)
    if ollama_host and ollama_models:
        providers.append({
            "id": "ollama",
            "name": "Ollama (Local LLM)",
            "available": True,
            "host": ollama_host,
            "models": ollama_models
        })
        default_provider = "ollama"
        preferred = ["qwen2.5-coder:latest", "llama3.2:3b", "qwen3.6:latest", "deepseek-r1:latest"]
        for p in preferred:
            if p in ollama_models:
                default_model = p
                break
        else:
            default_model = ollama_models[0]

    # 2. LM Studio (Local)
    if lmstudio_host and lmstudio_models:
        providers.append({
            "id": "lmstudio",
            "name": "LM Studio (Local Server)",
            "available": True,
            "host": lmstudio_host,
            "models": lmstudio_models,
            "loaded_models": lmstudio_loaded
        })
        # If no default set yet or if user prefers LM Studio
        if not default_provider:
            default_provider = "lmstudio"
            default_model = lmstudio_loaded[0] if lmstudio_loaded else lmstudio_models[0]

    # 3. Cloud Providers
    if openai_key:
        providers.append({
            "id": "openai",
            "name": "OpenAI",
            "available": True,
            "models": ["gpt-4o-mini", "gpt-4o"]
        })
        if not default_provider:
            default_provider = "openai"
            default_model = "gpt-4o-mini"

    if gemini_key:
        providers.append({
            "id": "gemini",
            "name": "Google Gemini",
            "available": True,
            "models": ["gemini-1.5-flash", "gemini-1.5-pro"]
        })

    if anthropic_key:
        providers.append({
            "id": "anthropic",
            "name": "Anthropic Claude",
            "available": True,
            "models": ["claude-3-5-sonnet-20241022", "claude-3-haiku-20240307"]
        })

    # Check if a custom default provider has been configured in platform settings
    try:
        from web.llm_settings import load_llm_config
        cfg = load_llm_config()
        configured_default = cfg.get("default_provider")
        if configured_default and configured_default != "auto":
            for p in providers:
                if p["id"] == configured_default:
                    default_provider = configured_default
                    if p.get("loaded_models"):
                        default_model = p["loaded_models"][0]
                    elif p.get("models"):
                        default_model = p["models"][0]
                    break
    except Exception:
        pass

    return {
        "providers": providers,
        "default_provider": default_provider,
        "default_model": default_model,
        "ollama_host": ollama_host,
        "ollama_models": ollama_models,
        "lmstudio_host": lmstudio_host,
        "lmstudio_models": lmstudio_models,
        "lmstudio_loaded": lmstudio_loaded
    }

# ==================== CHAT STORAGE ====================
# ask_genie runs in a worker thread (the LLM call must not block the event loop), so every read-modify-write of the chats file
# holds this lock, and the file is replaced atomically: a reader never sees a half-written file (load_chats would return [] and the
# next save would wipe every chat).
_CHATS_LOCK = threading.RLock()

def load_chats(user: Optional[str] = None, is_admin: bool = True) -> List[Dict[str, Any]]:
    if not os.path.exists(CHATS_FILE):
        return []
    try:
        with open(CHATS_FILE, "r") as f:
            data = json.load(f)
            all_chats = data.get("chats", [])
            if not is_admin:
                return [c for c in all_chats if c.get("user", "admin") == user]
            elif user and user != "all":
                return [c for c in all_chats if c.get("user", "admin") == user]
            return all_chats
    except Exception as e:
        logger.error(f"Failed to load genie chats: {e}")
        return []

def save_chats(chats: List[Dict[str, Any]]):
    tmp = f"{CHATS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with _CHATS_LOCK:
            with open(tmp, "w") as f:
                json.dump({"chats": chats}, f, indent=2)
            os.replace(tmp, CHATS_FILE)
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        logger.error(f"Failed to save genie chats: {e}")

def get_chat(chat_id: str, user: Optional[str] = None, is_admin: bool = True) -> Optional[Dict[str, Any]]:
    chats = load_chats(user=None, is_admin=True)
    for c in chats:
        if c["id"] == chat_id:
            if not is_admin and user and c.get("user", "admin") != user:
                return None
            return c
    return None

def create_chat(title: str = "New Exploration", user: str = "admin") -> Dict[str, Any]:
    with _CHATS_LOCK:
        return _create_chat_locked(title, user)


def _create_chat_locked(title: str, user: str) -> Dict[str, Any]:
    chats = load_chats(user=None, is_admin=True)
    new_chat = {
        "id": f"genie_{uuid.uuid4().hex[:8]}",
        "title": title,
        "user": user or "admin",
        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "messages": []
    }
    chats.insert(0, new_chat)
    save_chats(chats)
    return new_chat

def delete_chat(chat_id: str, user: Optional[str] = None, is_admin: bool = True) -> bool:
    with _CHATS_LOCK:
        return _delete_chat_locked(chat_id, user, is_admin)


def _delete_chat_locked(chat_id: str, user: Optional[str], is_admin: bool) -> bool:
    chats = load_chats(user=None, is_admin=True)
    orig_len = len(chats)
    if is_admin or not user:
        chats = [c for c in chats if c["id"] != chat_id]
    else:
        chats = [c for c in chats if not (c["id"] == chat_id and c.get("user", "admin") == user)]
    if len(chats) != orig_len:
        save_chats(chats)
        return True
    return False

# ==================== SCHEMA CONTEXT BUILDER ====================

def _tags_in_use() -> bool:
    try:
        from web.governance import tags
        return tags.has_any_tags()
    except Exception:
        return True          # if governance state cannot be read, assume tags exist (mask/omit samples)


def extract_schema_context(conn=None, can_read=None) -> Dict[str, Any]:
    """
    Extracts table schemas, column data types, and sample rows
    from the DuckDB warehouse and all attached catalogs to inject into LLM prompts.
    """
    from web.warehouses import sync_catalogs_with_duckrun
    if conn is None:
        import duckrun
        conn = duckrun.connect(WAREHOUSE_DIR, read_only=True)
        sync_catalogs_with_duckrun(conn)

    tables_info = []
    system_prompt_parts = []

    try:
        # Discover all tables across all attached catalogs in DuckDB
        raw_tables = conn.sql("SHOW ALL TABLES").fetchall()

        for row in raw_tables:
            cat_name = row[0]
            schema_name = row[1]
            tbl_name = row[2]
            col_names = row[3]
            col_types = row[4]

            # Skip internal or temp tables, and (names, columns and sample rows alike) what the asking user may not read
            if tbl_name.startswith("__") or tbl_name.startswith("sqlite_") or (can_read is not None and not can_read(cat_name, schema_name, tbl_name)):
                continue

            # Always catalog.schema.table: the prompt asks for full names, and a bare name for the default catalog's tables made
            # models conclude there was no `warehouse` catalog and hid the schema (warehouse.dbt tables are not in dbo).
            full_ident = f"{cat_name}.{schema_name}.{tbl_name}"
            columns = [{"name": cname, "type": ctype, "nullable": True} for cname, ctype in zip(col_names, col_types)]
            col_defs = ", ".join([f"{c['name']} {c['type']}" for c in columns])

            sample_rows = []
            try:
                sample_sql = f'SELECT * FROM "{cat_name}"."{schema_name}"."{tbl_name}" LIMIT 2'
                if _tags_in_use():
                    # Samples go into LLM prompts: compute them as the LLM-context principal so tagged values are masked.
                    from web.governance import gateway
                    gateway.ensure_masks(conn)
                    gov = gateway.govern_sql(sample_sql, gateway.LLM_CONTEXT, con=conn.con.cursor(), trusted=True)
                    sample_sql = None if gov.blocked else gov.sql
                if sample_sql:
                    samples = conn.sql(sample_sql).fetchall()
                    sample_rows = [list(sr) for sr in samples]
            except Exception:
                pass

            tables_info.append({
                "table_name": full_ident,
                "catalog": cat_name,
                "schema": schema_name,
                "name": tbl_name,
                "columns": columns,
                "sample_rows": sample_rows
            })

            sample_text = ""
            if sample_rows:
                sample_text = f" -- Sample row: {sample_rows[0]}"
            system_prompt_parts.append(f"Table: {full_ident} ({col_defs}){sample_text}")

    except Exception as e:
        logger.error(f"Error extracting schema context: {e}")

    schema_summary = "\n".join(system_prompt_parts)
    return {
        "tables": tables_info,
        "schema_summary": schema_summary
    }

# ==================== LLM INFERENCE ====================

GENIE_SYSTEM_PROMPT = """You are an expert SQL data assistant for a local Delta Lakehouse powered by DuckDB.
Your task is to convert natural language questions into fast, accurate, DuckDB-compatible SQL queries.

Database Schema Information:
{schema_summary}

Rules & Guidelines:
1. Return ONLY valid DuckDB SQL. Query the listed tables by their full catalog.schema.table names, exactly as listed.
   For questions about the catalogue itself (which catalogs, schemas or tables exist), query information_schema.tables: its
   columns are table_catalog, table_schema, table_name and table_type (lakehouse tables are of type 'VIEW'), and
   information_schema.columns for columns. It holds no row counts: count rows with COUNT(*) per table.
2. Use appropriate DuckDB SQL functions: `COUNT(*)`, `ROUND(val, 2)`, `AVG(val)`, `SUM(val)`, `DATE_TRUNC('month', dt)`, `CASE WHEN ... END`.
   Time spans and periods: hours between two timestamps a and b = epoch(b - a) / 3600 or date_diff('hour', a, b) (whole hours);
   never strftime('%s', ...), which DuckDB does not know. A period such as the year 2025 is ts >= '2025-01-01' AND ts < '2026-01-01'
   (or year(ts) = 2025), never <= its last day, which drops everything after midnight of that day.
3. For aggregations and rankings, always include appropriate `GROUP BY` and `ORDER BY` clauses.
4. Default to read-only `SELECT` queries. Do NOT write DROP, DELETE, or destructive queries unless explicitly instructed.
5. If the user asks for a chart or visualization, specify the best visualization type: 'bar', 'line', 'pie', or 'table', along with the suggested x_axis and y_axis column names.
6. Provide a concise, friendly explanation of how the query works and what it computes.
7. When business definitions are listed, use their join columns, the SQL of their terms and the style of their example SQL.
8. Return your response strictly as a JSON object matching this schema:
{{
  "sql": "SELECT ...",
  "explanation": "...",
  "suggested_visualization": "bar" | "line" | "pie" | "table",
  "x_axis": "column_name",
  "y_axis": "column_name"
}}
"""

def extract_json_from_text(text: str) -> Dict[str, Any]:
    """Robustly extracts JSON object from LLM output (handles code fences, raw text)."""
    text = text.strip()
    
    # Try direct parse
    try:
        return json.loads(text)
    except Exception:
        pass

    # Try markdown json fence: ```json ... ```
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass

    # Try finding outermost { ... }
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end+1])
        except Exception:
            pass

    # Fallback: extract raw SQL if enclosed in ```sql ... ```
    sql_match = re.search(r"```(?:sql)?\s*(SELECT.*?;?)\s*```", text, re.IGNORECASE | re.DOTALL)
    if sql_match:
        sql = sql_match.group(1).strip()
        return {
            "sql": sql,
            "explanation": "Extracted SQL query from response.",
            "suggested_visualization": "table",
            "x_axis": "",
            "y_axis": ""
        }

    raise ValueError(f"Could not parse valid JSON or SQL from response: {text[:200]}")

def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name, "") or default)))
    except ValueError:
        return default


def llm_timeout() -> int:
    """Seconds to wait for a local model's answer (LLM_TIMEOUT_SECONDS, default 300): a model that thinks before it answers,
    on a slow machine, needs minutes (hand test N36: 60 s ran out while it was still thinking)."""
    return _env_int("LLM_TIMEOUT_SECONDS", 300, 1, 3600)


def llm_max_tokens() -> int:
    """Tokens a local model may write, its thinking included (LLM_MAX_TOKENS, default 4096; 512 was used up by thinking alone)."""
    return _env_int("LLM_MAX_TOKENS", 4096, 256, 65536)


def _ran_out(content: str, stop_reason: Any) -> None:
    if not (content or "").strip() and stop_reason == "length":
        raise RuntimeError(f"The model used all of its {llm_max_tokens()} tokens (most likely thinking) before it wrote an answer. "
                           "Raise LLM_MAX_TOKENS, or use a model without a thinking step.")


def _sent(messages: List[Dict[str, str]]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


def _guarded_post(user, feature: str, provider: str, model: str, messages, url: str, tokens, **kw):
    """One direct-route request through the LLM gateway (web/llm_gateway.py): limits checked before anything is sent, one usage row
    after. `tokens(data)` = (tokens in, tokens out) from the provider's answer. Returns (response, data or None)."""
    from web import llm_gateway
    with llm_gateway.guard(user, feature, provider, model) as ticket:
        res = requests.post(url, **kw)
        data = None
        if res.status_code == 200:
            try:
                data = res.json()
            except ValueError:
                data = None
        try:
            t_in, t_out = tokens(data) if isinstance(data, dict) else (None, None)
        except Exception:          # noqa: BLE001  a provider's odd answer shape must not lose the record
            t_in, t_out = None, None
        ticket.usage(t_in, t_out, _sent(messages), len(res.text or "") if data is None else len(json.dumps(data)))
        if res.status_code != 200:          # the message as before; the usage row keeps only the class (RuntimeError)
            label = {"ollama": "Ollama", "lmstudio": "LM Studio", "openai": "OpenAI", "gemini": "Gemini", "anthropic": "Anthropic"}[provider]
            raise RuntimeError(f"{label} error {res.status_code}: {res.text}")
        return res, data


def call_ollama(host: str, model: str, messages: List[Dict[str, str]], raw: bool = False, user: Optional[Dict[str, Any]] = None,
                feature: str = "ask_data") -> Dict[str, Any]:
    url = f"{host.rstrip('/')}/api/chat"
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {
            "temperature": 0.1,
            "num_predict": llm_max_tokens()
        }
    }
    res, data = _guarded_post(user, feature, "ollama", model, messages, url,
                              lambda d: (d.get("prompt_eval_count"), d.get("eval_count")), json=payload, timeout=llm_timeout())
    content = data.get("message", {}).get("content", "")
    _ran_out(content, data.get("done_reason"))
    return {"_raw": content} if raw else extract_json_from_text(content)

def call_lmstudio(host: str, model: str, messages: List[Dict[str, str]], raw: bool = False, user: Optional[Dict[str, Any]] = None,
                feature: str = "ask_data") -> Dict[str, Any]:
    url = f"{host.rstrip('/')}/v1/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": llm_max_tokens()
    }
    res, data = _guarded_post(user, feature, "lmstudio", model, messages, url,
                              lambda d: ((d.get("usage") or {}).get("prompt_tokens"), (d.get("usage") or {}).get("completion_tokens")),
                              json=payload, timeout=llm_timeout())
    choices = data.get("choices", [])
    if not choices:
        raise RuntimeError(f"LM Studio returned empty choices: {res.text}")
    content = choices[0].get("message", {}).get("content", "") or ""
    _ran_out(content, choices[0].get("finish_reason"))
    return {"_raw": content} if raw else extract_json_from_text(content)

def call_openai(model: str, messages: List[Dict[str, str]], raw: bool = False, user: Optional[Dict[str, Any]] = None,
                feature: str = "ask_data", alias: Optional[str] = None) -> Dict[str, Any]:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ValueError("OPENAI_API_KEY environment variable not set")
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    payload = {
        "model": model or "gpt-4o-mini",
        "messages": messages,
        "temperature": 0.1,
        "response_format": {"type": "json_object"}
    }
    res, data = _guarded_post(user, feature, "openai", alias or payload["model"], messages, url,
                              lambda d: ((d.get("usage") or {}).get("prompt_tokens"), (d.get("usage") or {}).get("completion_tokens")),
                              json=payload, headers=headers, timeout=30)
    content = data["choices"][0]["message"]["content"]
    return {"_raw": content} if raw else extract_json_from_text(content)

def call_gemini(model: str, messages: List[Dict[str, str]], raw: bool = False, user: Optional[Dict[str, Any]] = None,
                feature: str = "ask_data", alias: Optional[str] = None) -> Dict[str, Any]:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise ValueError("GEMINI_API_KEY environment variable not set")
    model_name = model or "gemini-1.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={key}"
    
    # Format messages for Gemini
    gemini_contents = []
    for m in messages:
        role = "user" if m["role"] == "user" else "model"
        if m["role"] == "system":
            role = "user"
        gemini_contents.append({"role": role, "parts": [{"text": m["content"]}]})

    payload = {
        "contents": gemini_contents,
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json"
        }
    }
    res, data = _guarded_post(user, feature, "gemini", alias or model_name, messages, url,
                              lambda d: ((d.get("usageMetadata") or {}).get("promptTokenCount"),
                                         (d.get("usageMetadata") or {}).get("candidatesTokenCount")), json=payload, timeout=30)
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return {"_raw": text} if raw else extract_json_from_text(text)

def call_anthropic(model: str, messages: List[Dict[str, str]], raw: bool = False, user: Optional[Dict[str, Any]] = None,
                feature: str = "ask_data", alias: Optional[str] = None) -> Dict[str, Any]:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise ValueError("ANTHROPIC_API_KEY environment variable not set")
    model_name = model or "claude-3-5-sonnet-20241022"
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json"
    }
    sys_msgs = [m["content"] for m in messages if m.get("role") == "system"]
    conv_msgs = [
        {"role": "user" if m.get("role") == "user" else "assistant", "content": m.get("content", "")}
        for m in messages if m.get("role") in ("user", "assistant")
    ]
    payload = {
        "model": model_name,
        "messages": conv_msgs,
        "max_tokens": 1024,
        "temperature": 0.1
    }
    if sys_msgs:
        payload["system"] = "\n\n".join(sys_msgs)
    res, data = _guarded_post(user, feature, "anthropic", alias or model_name, messages, url,
                              lambda d: ((d.get("usage") or {}).get("input_tokens"), (d.get("usage") or {}).get("output_tokens")),
                              json=payload, headers=headers, timeout=30)
    text = "".join([block.get("text", "") for block in data.get("content", [])])
    return {"_raw": text} if raw else extract_json_from_text(text)

def execute_genie_sql(sql: str, conn=None, principal=None) -> Dict[str, Any]:
    """
    Executes generated SQL in DuckDB and formats results for table & chart rendering.
    The SQL runs as `principal` (a user dict or Principal; None means least privilege): LLM-written SQL gets no extra rights.
    """
    if conn is None:
        import duckrun
        from web.warehouses import sync_catalogs_with_duckrun
        conn = duckrun.connect(WAREHOUSE_DIR, read_only=True)
        sync_catalogs_with_duckrun(conn)   # every catalog, as in the prompt: with `warehouse` alone a query on another one failed

    start_time = time.perf_counter()
    try:
        clean_sql = sql.strip().rstrip(";")
        # the editor's catalog rule on the model's SQL: governance only masks and filters, it does not check catalogs (all of them are
        # attached above). No account = the rules of a plain user without one (least privilege), never the shared admin.
        from web.permissions import enforce_sql_permissions
        asker = principal if isinstance(principal, dict) and principal.get("role") else {"username": "", "role": "user"}
        try:
            enforce_sql_permissions(clean_sql, asker, action="READ")
        except Exception as e_perm:
            raise ValueError(str(getattr(e_perm, "detail", None) or e_perm))
        from web.governance import gateway
        gateway.ensure_masks(conn)
        governed = gateway.govern_sql(clean_sql, principal, client="genie", con=conn.con.cursor())
        if governed.blocked:
            raise ValueError(f"Blocked by governance: {governed.blocked}")
        cursor = conn.sql(governed.sql)
        duration_ms = round((time.perf_counter() - start_time) * 1000, 2)

        desc = cursor.description or []
        columns = [{"name": d[0], "type": str(d[1])} for d in desc]
        rows = cursor.fetchall()

        # Serialize rows
        serialized_rows = []
        for row in rows[:200]:  # Limit UI preview to 200 rows
            row_dict = {}
            for i, col in enumerate(columns):
                val = row[i]
                if isinstance(val, (datetime.date, datetime.datetime)):
                    val = str(val)
                row_dict[col["name"]] = val
            serialized_rows.append(row_dict)

        # Log into query audit history
        log_to_history(clean_sql, duration_ms, len(rows), "SUCCESS", client="GENIE")

        return {
            "success": True,
            "columns": columns,
            "rows": serialized_rows,
            "row_count": len(rows),
            "duration_ms": duration_ms,
            "error": None
        }

    except Exception as e:
        duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
        err_msg = str(e)
        log_to_history(sql, duration_ms, 0, "FAILED", error_message=err_msg, client="GENIE")
        return {
            "success": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "duration_ms": duration_ms,
            "error": err_msg
        }

def log_to_history(query_text: str, duration_ms: float, rows: int, status: str, error_message: str = None, client: str = "GENIE"):
    """Helper to record query executions in history.db without importing web.app cycle."""
    try:
        import sqlite3
        with sqlite3.connect(DB_PATH) as sconn:
            qid = f"qry_{uuid.uuid4().hex[:8]}"
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sconn.execute("""
                INSERT INTO query_history (
                    query_id, query_text, executed_at, duration_ms, rows_produced,
                    status, error_message, client, is_mutation, user
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (qid, query_text, now, duration_ms, rows, status, error_message, client, 0, "genie"))
    except Exception as e:
        logger.debug(f"Could not log query to history: {e}")

# ==================== MAIN GENIE PIPELINE ====================

def ask_genie(
    chat_id: str,
    user_prompt: str,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    user: str = "admin",
    is_admin: bool = True,
    principal=None
) -> Dict[str, Any]:
    """
    Main conversational pipeline:
    1. Loads chat session history.
    2. Extracts Unity Catalog schema context.
    3. Calls the LLM with schema context (no model or a failed call: no SQL, the reason instead).
    4. Executes generated SQL query.
    5. Appends user & assistant messages to chat session and returns response.
    """
    chat = get_chat(chat_id, user=user, is_admin=is_admin)
    if not chat:
        chat = create_chat(title=user_prompt[:35] + ("..." if len(user_prompt) > 35 else ""), user=user)

    # Extract schema context
    from web.permissions import table_reader
    schema_info = extract_schema_context(can_read=table_reader(principal))
    from web import semantics
    from web import vector_search_sql
    sys_prompt = GENIE_SYSTEM_PROMPT.format(schema_summary=schema_info["schema_summary"]
                                            + semantics.block_for(principal, user_prompt, schema_info)
                                            + vector_search_sql.prompt_block(principal, user_prompt, schema_info))

    # The model: the one asked for when this user may pick it (a chat keeps its model), else the studio's default
    config = providers_for_user(principal)
    aliases = [m for p in config.get("providers", []) for m in p.get("models") or []]
    from web import llm_catalogue
    model = llm_catalogue.canonical(model)
    chosen_model = model if model in aliases else config.get("default_model") or ""
    chosen_provider = next((p["id"] for p in config.get("providers", []) if chosen_model in (p.get("models") or [])), "")

    # Build multi-turn messages
    llm_messages = [{"role": "system", "content": sys_prompt}]
    
    # Inject up to last 4 conversation turns for context
    for msg in chat.get("messages", [])[-4:]:
        if msg["role"] == "user":
            llm_messages.append({"role": "user", "content": msg["content"]})
        elif msg["role"] == "assistant" and msg.get("sql"):
            llm_messages.append({
                "role": "assistant",
                "content": json.dumps({
                    "sql": msg["sql"],
                    "explanation": msg.get("explanation", "")
                })
            })

    llm_messages.append({"role": "user", "content": user_prompt})

    # Call Model
    generated_plan = None
    generation_error = None
    gen_start = time.perf_counter()

    from web import ai_llm
    local_budget = ai_llm.new_budget()      # one budget for the question and its one self-correction
    call_model_fn = (lambda msgs: call_model(chosen_model, msgs, local_budget, user=principal, feature="ask_data")) if chosen_model else None
    if call_model_fn is None:
        generation_error = ("No language model is available for Ask Data. An administrator can tick models under Platform Settings > "
                            "AI > LLM servers.")
    else:
        try:
            generated_plan = call_model_fn(llm_messages)
        except ModelUnavailableError as e:
            generation_error = str(e)
        except Exception as e:
            logger.warning(f"Ask Data: {chosen_model} call failed ({e.__class__.__name__}); no query is made up in its place.")
            generation_error = f"The model could not answer ({chosen_model}): {e}"
        else:
            if not (generated_plan or {}).get("sql", "").strip():
                generation_error = "The model gave no SQL for this question. Try rephrasing it."

    gen_duration_sec = round(time.perf_counter() - gen_start, 2)

    generated_plan = generated_plan or {}
    sql_query = "" if generation_error else generated_plan.get("sql", "").strip()
    explanation = generation_error or generated_plan.get("explanation", "Query generated based on schema analysis.")
    if not generation_error and local_budget.loaded:
        alias, secs = local_budget.loaded[0]
        explanation += f" ({alias} was loaded first: {secs:.0f} s)"
    vis_type = generated_plan.get("suggested_visualization", "table")
    x_col = generated_plan.get("x_axis", "")
    y_col = generated_plan.get("y_axis", "")

    # Execute query
    exec_result = execute_genie_sql(sql_query, principal=principal) if sql_query else None

    # If first query fails and we were using an LLM, attempt 1 quick self-correction
    if exec_result and not exec_result["success"] and call_model_fn is not None:
        try:
            fix_messages = list(llm_messages)
            fix_messages.append({"role": "assistant", "content": json.dumps({"sql": sql_query})})
            fix_messages.append({
                "role": "user",
                "content": f"The query failed with DuckDB error: {exec_result['error']}. Please fix the SQL statement and return JSON."
            })
            fixed_plan = call_model_fn(fix_messages)

            if fixed_plan.get("sql"):
                sql_query = fixed_plan["sql"]
                explanation = fixed_plan.get("explanation", explanation) + " (Auto-corrected)"
                exec_result = execute_genie_sql(sql_query, principal=principal)
        except Exception:
            pass

    # Auto-infer visualization if missing
    if vis_type not in ["bar", "line", "pie", "table"]:
        vis_type = "table"
    if exec_result and exec_result["success"] and len(exec_result["columns"]) >= 2 and not x_col:
        x_col = exec_result["columns"][0]["name"]
        y_col = exec_result["columns"][1]["name"]

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Record messages in chat thread
    user_msg = {
        "id": f"msg_{uuid.uuid4().hex[:6]}",
        "role": "user",
        "content": user_prompt,
        "created_at": now_str
    }

    assistant_msg = {
        "id": f"msg_{uuid.uuid4().hex[:6]}",
        "role": "assistant",
        "content": explanation,
        "sql": sql_query,
        "explanation": explanation,
        "provider": chosen_provider,
        "model": chosen_model,
        "gen_duration_sec": gen_duration_sec,
        "query_result": exec_result,
        "suggested_visualization": vis_type,
        "x_axis": x_col,
        "y_axis": y_col,
        "created_at": now_str
    }

    # Append to the chat as it is stored NOW, not to the copy loaded before the LLM call: another question in the same chat may have
    # been answered meanwhile (asks run concurrently in worker threads), and writing the stale copy back would drop its messages.
    with _CHATS_LOCK:
        chats = load_chats(user=None, is_admin=True)
        stored = next((c for c in chats if c["id"] == chat["id"]), None)
        if stored is None:          # not in the file (as before this change, the chat is saved with this exchange)
            stored = chat
            chats.insert(0, stored)
        stored["messages"].extend([user_msg, assistant_msg])
        stored["updated_at"] = now_str
        # Update title if it was default
        if stored["title"] == "New Exploration" or stored["title"].startswith("New "):
            stored["title"] = user_prompt[:40] + ("..." if len(user_prompt) > 40 else "")
        save_chats(chats)
        chat = stored

    return {
        "chat_id": chat["id"],
        "user_message": user_msg,
        "assistant_message": assistant_msg
    }
