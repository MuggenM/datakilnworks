"""The notebook assistant (design docs/superpowers/specs/2026-12-29-notebook-assistant-design.md).

*Ask AI* turns a request in plain words into ONE new code cell; *Fix with AI* turns a failed cell and its error into a corrected
version of that cell. The LLM gets the request, the code cells above (their source only: never an output, never a Markdown cell),
the tables the user may read with masked samples (as the SQL copilot) and, for a fix only, the cell's current text and its error.
The answer is code as TEXT: it is never run, imported or parsed as code here, and nothing usable is an error, never a made-up cell.
Providers and their rules are the SQL copilot's (`copilot.providers_for`: the ai_query server only for admins and power users).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional

logger = logging.getLogger("localspark.notebook_assistant")

NO_LLM = ("No LLM is set up for the notebook assistant. An administrator can set up the local server under Settings > LLM "
          "(for administrators and power users) or an Ollama / LM Studio server.")
NO_ROUTE = "You cannot run notebook code, so the notebook assistant is off"
NO_CODE = "the model did not return code"
TOO_LONG = "the answer is too long"
CELL_GONE = "the cell is no longer in the notebook"

MAX_REQUEST = 2000           # characters of the user's request
MAX_CELLS = 12000            # characters of code cells sent (whole cells, the newest first)
MAX_ERROR = 4000             # characters of an error (the end of the traceback is kept)
MAX_ANSWER = 64 * 1024       # bytes of the model's answer
MAX_MESSAGE = 20000          # characters of the user message: cells + error + request + the framing around them
CALLS_PER_MINUTE = 20

_CALLS: Dict[str, deque] = {}
_CALLS_LOCK = threading.Lock()


class AssistantError(Exception):
    """A refusal with its HTTP status (the route turns it into an HTTPException)."""
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


SYSTEM = """You write ONE notebook cell for a local lakehouse notebook (Python 3, Jupyter-style). Answer with a JSON object
{{"code": "<the whole cell>", "explanation": "<one short sentence>"}} and nothing else (a single fenced ```python block is also read).

What the notebook offers, and the only ways that work for every user:
- `spark` is a Spark-style session over DuckDB: `spark.sql("SELECT ...")` and `spark.table("catalog.schema.table")` return DataFrames
  (`.toPandas()`, `.show()`); `display(df)` shows one. Read tables by their full name `catalog.schema.table`; never open a table's
  files directly.
- A cell whose first line is `%sql` holds one SQL statement (DuckDB SQL; tables by full name). Write such a cell when the request is
  plain SQL.
- Files only under `/Volumes/<catalog>/<schema>/<volume>/...`, through `kiln.fs.ls / cp / mv / rm / put` or `spark.read`.
- Write tables only with `df.write.saveAsTable("catalog.schema.table")` / `insertInto(...)` or SQL (`CREATE TABLE ... AS`, `INSERT`).
- Models: train scikit-learn, xgboost or lightgbm on a pandas DataFrame (so the model knows its input names) and register it with
  `import mlflow` + `with mlflow.start_run(): mlflow.sklearn.log_model(sk_model=model, artifact_path="model", registered_model_name="<name>")`
  (also for xgboost / lightgbm models); `mlflow.log_param` / `mlflow.log_metric` work.
- Installed: pandas, numpy, scikit-learn, xgboost, lightgbm, shap, matplotlib. There is no `pip install`: never write one.
- Variables defined in the earlier cells below can be used.
- Write the code only; do not run anything, do not invent tables: use only the tables listed below.

Tables you may use:
{schema}{semantics}"""


def _check_rate(username: str) -> None:
    now = time.monotonic()
    with _CALLS_LOCK:
        q = _CALLS.setdefault(username, deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= CALLS_PER_MINUTE:
            raise AssistantError(429, "Too many notebook assistant requests: wait a minute and try again.")
        q.append(now)


def _is_sql(source: str) -> bool:
    return (source or "").lstrip().startswith("%sql")


_SQL_START = re.compile(r"^\s*(select|with|insert|update|delete|create|drop|alter|merge|describe|show|explain|values|from|refresh|"
                        r"restore|grant|revoke|copy|pivot|unpivot|table)\b", re.IGNORECASE)


def _with_magic(code: str, sql: bool) -> str:
    """`%sql` put back in front of SQL meant for a %sql cell. Code that starts with a magic (`%sql`, `%%sql`) or is not SQL (a
    model that answered a %sql cell with Python) is left as it is: `%sql` in front of Python is a broken cell."""
    if not sql or code.lstrip().startswith("%") or not _SQL_START.match(code):
        return code
    return "%sql\n" + code


_FENCE = re.compile(r"```([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)
_CODE_LANGS = ("", "python", "py", "python3", "ipython", "sql")


def _json_code(text: str) -> Optional[Dict[str, str]]:
    candidates = [text]
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        candidates.append(m.group(1))
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("code"), str) and obj["code"].strip():
            return {"code": obj["code"], "explanation": str(obj.get("explanation") or "")}
    return None


def parse_answer(text: str, sql_cell: bool) -> Dict[str, str]:
    """The cell's code and the model's one-line explanation from its answer, as text. `sql_cell`: the answer replaces a %sql cell,
    so its %sql line is put back when the model left it out. Raises ValueError(NO_CODE / TOO_LONG)."""
    text = text or ""
    if len(text.encode("utf-8", "replace")) > MAX_ANSWER:
        raise ValueError(TOO_LONG)
    # thinking: complete <think>...</think> pairs, and everything up to the LAST </think> (chat templates such as Qwen3's leave out
    # the opening tag): a draft in the thinking must never become the cell
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    end = text.lower().rfind("</think>")
    if end != -1:
        text = text[end + len("</think>"):]
    text = text.strip()
    found = _json_code(text)
    if found:
        found["code"] = _with_magic(found["code"].strip("\n"), sql_cell)
        return found
    for lang, body in _FENCE.findall(text):
        lang = lang.lower()
        if lang in _CODE_LANGS and body.strip():
            body = body.strip("\n")
            if lang == "sql":
                code = body if body.lstrip().startswith("%") else "%sql\n" + body
            elif lang:                       # python / py / ipython: Python, whatever cell it replaces
                code = body
            else:
                code = _with_magic(body, sql_cell)
            return {"code": code, "explanation": ""}
    raise ValueError(NO_CODE)


def _read_cells(path: str) -> List[Any]:
    """The notebook's cells, read under the lock every notebook write of this process holds. A file that cannot be read right now
    (caught half-written, or not a notebook) is a 409 with a reason, never a 500."""
    import nbformat
    from web.notebook_runner import _NB_FILE_LOCK, get_safe_path
    full = get_safe_path(path)
    with _NB_FILE_LOCK:
        try:
            return nbformat.read(full, as_version=4).cells
        except FileNotFoundError:
            raise
        except Exception:
            raise AssistantError(409, "The notebook could not be read right now (it may be being saved): try again.")


def _earlier_cells(cells: List[Any], budget: int) -> List[str]:
    """Code cells' source, the newest first while whole cells fit `budget`; returned oldest first."""
    kept: List[str] = []
    for cell in reversed(cells):
        if cell.cell_type != "code" or not (cell.source or "").strip():
            continue
        if len(cell.source) > budget:
            break
        kept.append(cell.source)
        budget -= len(cell.source)
    return list(reversed(kept))


def _error_text(error: Optional[Dict[str, Any]]) -> str:
    error = error or {}
    head = f"{str(error.get('ename') or 'Error')[:200]}: {str(error.get('evalue') or '')[:500]}"
    tb = "\n".join(str(l) for l in (error.get("traceback") or []) if l is not None)
    room = max(0, MAX_ERROR - len(head) - 1)
    return head + ("\n" + tb[-room:] if tb and room else "")


def _call(provider: str, model: str, system: str, user_message: str, user: Optional[Dict[str, Any]] = None) -> str:
    from web import genie
    if provider == "local":
        from web import ai_llm
        return ai_llm.chat(model, user_message, ai_llm.new_budget(), system=system, max_input=MAX_MESSAGE, user=user,
                           feature="notebook_assistant") or ""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user_message}]
    info = genie.get_available_providers()
    if provider == "ollama" and info.get("ollama_host"):
        raw = genie.call_ollama(info["ollama_host"], model, messages, raw=True, user=user, feature="notebook_assistant")
    elif provider == "lmstudio" and info.get("lmstudio_host"):
        raw = genie.call_lmstudio(info["lmstudio_host"], model, messages, raw=True, user=user, feature="notebook_assistant")
    elif provider == "openai":
        raw = genie.call_openai(model, messages, raw=True, user=user, feature="notebook_assistant")
    elif provider == "gemini":
        raw = genie.call_gemini(model, messages, raw=True, user=user, feature="notebook_assistant")
    elif provider == "anthropic":
        raw = genie.call_anthropic(model, messages, raw=True, user=user, feature="notebook_assistant")
    else:
        raise ValueError(f"the LLM provider '{provider}' is not available")
    return str(raw.get("_raw") or "")


def generate(user: Dict[str, Any], path: str, mode: str, cell_id: Optional[str], request: str = "", source: Optional[str] = None,
             error: Optional[Dict[str, Any]] = None, provider: Optional[str] = None, model: Optional[str] = None) -> Dict[str, Any]:
    """One Ask AI (`mode` write) or Fix with AI (`mode` fix) call. Runs in a worker thread. Raises AssistantError for a refusal."""
    from web import genie, permissions, semantics
    from web.copilot import LLM_ROLES, LOCAL_PROVIDER, providers_for
    username = (user or {}).get("username") or ""
    request = request or ""
    if mode not in ("write", "fix"):
        raise AssistantError(400, "mode must be write or fix")
    if len(request) > MAX_REQUEST:
        raise AssistantError(400, f"The request is too long (at most {MAX_REQUEST} characters).")
    if mode == "write" and not request.strip():
        raise AssistantError(400, "Say what the cell should do.")
    _check_rate(username)

    cells = _read_cells(path)
    pos = None
    if cell_id is not None:
        pos = next((i for i, c in enumerate(cells) if c.get("id") == cell_id), None)
        if pos is None:
            raise AssistantError(409, CELL_GONE)
    elif mode == "fix":
        raise AssistantError(400, "Fix with AI needs the cell.")

    sql_cell = False
    if mode == "fix":
        target = cells[pos]
        if target.cell_type != "code":
            raise AssistantError(400, "Only a code cell can be fixed.")
        source = target.source if source is None else source
        if len(source) > MAX_CELLS:
            raise AssistantError(400, f"The cell is too long for the assistant (at most {MAX_CELLS} characters).")
        sql_cell = _is_sql(source)
        earlier = _earlier_cells(cells[:pos], MAX_CELLS - len(source))
    else:
        earlier = _earlier_cells(cells if pos is None else cells[:pos + 1], MAX_CELLS)

    available = providers_for(user)
    ids = {p["id"]: p for p in available["providers"]}
    chosen = provider or available["default_provider"]
    chosen_model = model or (available["default_model"] if chosen == available["default_provider"] else "") \
        or ((ids.get(chosen) or {}).get("models") or [""])[0]
    sent = 0
    ok = False

    def fail(msg: str) -> Dict[str, Any]:
        return {"success": False, "error": msg, "provider": chosen or None, "model": chosen_model or None}

    try:
        if not chosen:
            return fail(NO_LLM)
        if chosen == LOCAL_PROVIDER and (user or {}).get("role") not in LLM_ROLES:
            return fail("The local LLM server (ai_query) is for administrators and power users.")
        if chosen not in ids:
            return fail(f"The LLM provider '{chosen}' is not available for the notebook assistant.")
        schema_info = genie.extract_schema_context(None, can_read=permissions.table_reader(user))
        system = SYSTEM.format(schema=schema_info.get("schema_summary", ""),
                               semantics=semantics.block_for(user, request or source or "", schema_info))
        parts = []
        if earlier:
            parts.append("Earlier cells of the notebook, in order (code only):\n\n" + "\n\n".join(f"```\n{c}\n```" for c in earlier))
        if mode == "fix":
            parts.append(f"This cell failed:\n```\n{source}\n```\n\nIts error:\n```\n{_error_text(error)}\n```")
            parts.append("Return the corrected cell, whole." + (" Keep it a %sql cell." if sql_cell else "")
                         + (f"\n\nWhat the user adds: {request}" if request.strip() else ""))
        else:
            parts.append(f"Write the next cell. The user asks: {request}")
        user_message = "\n\n".join(parts)
        sent = len(system) + len(user_message)
        try:
            answer = parse_answer(_call(chosen, chosen_model, system, user_message, user), sql_cell)
        except Exception as e:
            logger.warning(f"notebook assistant: the LLM call failed ({type(e).__name__})")
            import requests
            # a connection error's text names the server (host and port): say only that it did not answer
            reason = f"the LLM server did not answer ({type(e).__name__})" if isinstance(e, requests.RequestException) else str(e)
            return fail(f"The notebook assistant could not get code from {chosen} / {chosen_model}: {reason}")
        ok = True
        return {"success": True, "code": answer["code"], "explanation": answer["explanation"], "provider": chosen,
                "model": chosen_model, "cell_id": cell_id}
    finally:
        logger.info(f"notebook assistant: user={username} mode={mode} provider={chosen or '-'} model={chosen_model or '-'} "
                    f"sent={sent} characters success={ok}")
