"""ai_query's LLM: one call to the local OpenAI-compatible server configured in the LLM settings (web/llm_settings.py).

Only that server (a literal private / NetBird / loopback IP, checked again on every call), only the models in `ai_query_models`, never
a cloud key. Each SQL statement has its own Budget: at most AI_QUERY_MAX_CALLS calls (default 100) until its deadline (AI_QUERY_TIMEOUT,
default 120 s), identical (model, text) pairs asked once. Every failure raises AiQueryError, so the query fails with the reason: an
answer is never invented.
"""
import json
import math
import os
import threading
import time
from typing import Dict, Optional, Tuple

import requests

MAX_INPUT_CHARS = 8000
MAX_HISTORY = 8                  # Ask Data sends its last four turns (a question and an answer each)
MAX_SYSTEM_CHARS = 24000         # the SQL copilot's schema summary
MAX_CHAT_INPUT_CHARS = 24000    # the most `chat(max_input=)` accepts
MAX_ANSWER_BYTES = 32 * 1024
MAX_INTERACTIVE_ANSWER_BYTES = 1024 * 1024     # Ask Data, the copilot, the notebook assistant: a thinking model's answer is long
CALL_TIMEOUT = 60.0


class AiQueryError(Exception):
    pass


class ModelUnavailable(AiQueryError):
    """The model's machine is busy with another model, or a pinned model is in the way (web/llm_catalogue.py): the text is the
    whole message for the user."""


class Budget:
    """The limits of one statement. Thread-safe: DuckDB may call the function from several threads."""

    def __init__(self, max_calls: int, deadline: float):
        self.max_calls = int(max_calls)
        self.deadline = float(deadline)          # time.monotonic()
        self.started = time.monotonic()
        self.seconds = max(0, round(self.deadline - self.started))
        self.cache: Dict[Tuple[str, str], str] = {}
        self.calls = 0
        self.cancelled = False          # the user cancelled the query
        self.timed_out = False          # AI_QUERY_TIMEOUT passed (execute_sql's timer)
        self.models = set()
        self.user = None                # the account the calls run for (web/llm_gateway.py); set by whoever makes the budget
        self.feature = "sql"
        self.loaded = []                # (alias, seconds) of models the catalogue loaded for these calls
        self.lock = threading.Lock()


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def max_calls() -> int:
    return _env_int("AI_QUERY_MAX_CALLS", 100)


def timeout_seconds() -> int:
    return _env_int("AI_QUERY_TIMEOUT", 300)          # seconds per 100 calls (and the least a query gets): 3 s a call


def timeout_message(budget: "Budget") -> str:
    """Why the statement stopped: how far it got, how long a call took, what to do (never only "ai_query", a query may use other
    AI functions)."""
    n = budget.calls
    each = (time.monotonic() - budget.started) / n if n else 0.0
    done = f"{n} model call{'' if n == 1 else 's'}, about {each:.1f} s each" if n else "no model call answered"
    return (f"the AI calls of this query took longer than {budget.seconds} s ({done}): ask for fewer rows, or an administrator "
            f"raises AI_QUERY_TIMEOUT (now {timeout_seconds()} s per 100 calls, at most {timeout_ceiling()} s per query)")


def max_calls_ceiling() -> int:
    """The highest `max_calls` a query may ask for (the operator's setting)."""
    return _env_int("AI_QUERY_MAX_CALLS_CEILING", 1000)


def timeout_ceiling() -> int:
    """The longest a query with AI functions may run, whatever its `max_calls`."""
    return _env_int("AI_QUERY_TIMEOUT_CEILING", 1800)


def new_budget(calls: Optional[int] = None) -> Budget:
    """A statement's limits: `calls` model calls (default AI_QUERY_MAX_CALLS) and AI_QUERY_TIMEOUT per 100 of them, at least
    AI_QUERY_TIMEOUT and at most AI_QUERY_TIMEOUT_CEILING."""
    calls = int(calls) if calls else max_calls()
    seconds = min(max(timeout_seconds(), timeout_seconds() * calls / 100.0), max(timeout_seconds(), timeout_ceiling()))
    return Budget(calls, time.monotonic() + seconds)


def _target(model: str, kind: str, not_offered: str, user: Optional[dict] = None, any_model: bool = False):
    """(catalogue entry, checked base URL, key) of a local server's model, or AiQueryError. `any_model` (the admin's embedding Test
    button): a name no server offers is tried on the first OpenAI-compatible server."""
    from web import llm_catalogue, llm_settings
    cfg = llm_settings.load_llm_config()
    try:
        entry = llm_catalogue.resolve(model, kind, cfg)
    except llm_catalogue.UnknownModel:
        candidates = [s for s in llm_catalogue.servers(cfg) if s.get("type") in llm_catalogue.RESTRICTED_TYPES]
        if not any_model or not candidates:
            if not any(s.get("type") not in llm_catalogue.CLOUD_TYPES and (s.get("address") or "").strip()
                       and any(m.get("ticked") for m in s.get("models") or []) for s in llm_catalogue.servers(cfg)):
                raise AiQueryError("no local LLM server is configured")
            raise AiQueryError(not_offered)
        s = candidates[0]
        entry = llm_catalogue.Entry(server=s, model_id=str(model), alias=llm_catalogue.alias_of(s, str(model)), kind=kind)
    if entry.server.get("type") in llm_catalogue.CLOUD_TYPES:
        raise AiQueryError("cloud models are not available here")
    if user is not None and not llm_catalogue.may_use(entry, user, cfg):
        raise AiQueryError(f"model '{entry.alias}' is not available to your role")
    try:
        base = llm_settings.check_local_base_url(entry.server.get("address") or "")
    except ValueError as e:
        raise AiQueryError(str(e))
    return entry, base, llm_catalogue.server_key(entry.server, cfg)


def _using(entry, user):
    """llm_catalogue.using, its refusals as ModelUnavailable / AiQueryError."""
    from web import llm_catalogue
    return llm_catalogue.using(entry, user)


def chat(model: str, text: Optional[str], budget: Budget, system: Optional[str] = None,
         history: Optional[list] = None, max_input: int = MAX_INPUT_CHARS, user: Optional[dict] = None,
         feature: Optional[str] = None) -> Optional[str]:
    """The model's answer to `text`, None for a NULL text, or AiQueryError. `system` (the SQL copilot's or Ask Data's instructions and
    schema) goes first as a system message, then `history` (Ask Data's earlier turns: user / assistant messages, at most
    MAX_HISTORY of them, each cut like `text`). `max_input` (at most MAX_CHAT_INPUT_CHARS): the notebook assistant's message holds
    earlier cells, a failed cell and its error, longer than one ai_query value; cutting it would lose its end, the request."""
    who = user or budget.user
    entry, base, api_key = _target(model, "chat", f"model '{model}' is not allowed for ai_query", user=who)
    if text is None:
        return None
    text = str(text)[:max(1, min(int(max_input), MAX_CHAT_INPUT_CHARS))]

    system = str(system)[:MAX_SYSTEM_CHARS] if system else None
    turns = [{"role": m["role"], "content": str(m.get("content") or "")[:MAX_INPUT_CHARS]}
             for m in (history or [])[-MAX_HISTORY:] if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    key = (model, text) if system is None and not turns else (model, (system or "") + "\0" + json.dumps(turns) + "\0" + text)
    with budget.lock:
        if budget.cancelled:
            raise AiQueryError("the query was cancelled")
        if key in budget.cache:
            return budget.cache[key]
        if budget.calls >= budget.max_calls:
            raise AiQueryError(f"ai_query is limited to {budget.max_calls} model calls per query: raise it for this query with "
                               f"{{'max_calls': n}} as the last argument (at most {max_calls_ceiling()})")
        left = budget.deadline - time.monotonic()
        if left <= 0 and (feature or budget.feature or "sql") == "sql":    # an assistant's calls have their own limit each
            raise AiQueryError(timeout_message(budget))
        budget.calls += 1
        budget.models.add(model)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    messages = ([{"role": "system", "content": system}] if system else []) + turns + [{"role": "user", "content": text}]
    body = {"model": entry.model_id, "messages": messages, "stream": False}
    interactive = (feature or budget.feature or "sql") != "sql"
    if interactive:          # the assistants' own limits (genie.llm_timeout / llm_max_tokens), as the Ollama / LM Studio calls had
        from web.genie import llm_max_tokens, llm_timeout
        body["max_tokens"] = llm_max_tokens()
    from web import llm_catalogue, llm_gateway, llm_adapters
    try:
        with llm_gateway.guard(who, feature or budget.feature or "sql", llm_catalogue.provider_kind(entry.server), entry.alias) as ticket:
            with _using(entry, who) as loaded_seconds:
                if loaded_seconds is not None:
                    with budget.lock:
                        budget.loaded.append((entry.alias, loaded_seconds))
                # ai_query: the statement's budget; an assistant: its own limit, whatever a model load took first
                wait = float(llm_timeout()) if interactive else min(CALL_TIMEOUT, max(1.0, budget.deadline - time.monotonic()))
                answer, tokens_in, tokens_out = _post(f"{base}/chat/completions", body, headers, wait, budget,
                                                      MAX_INTERACTIVE_ANSWER_BYTES if interactive else MAX_ANSWER_BYTES)
            ticket.usage(tokens_in, tokens_out, sum(len(m["content"]) for m in messages), len(answer))
    except llm_gateway.LlmLimitError as e:
        raise AiQueryError(str(e))
    except (llm_catalogue.ModelBusy, llm_catalogue.ModelPinned) as e:
        raise ModelUnavailable(str(e))
    except llm_adapters.AdapterError as e:
        raise AiQueryError(str(e))
    except requests.exceptions.Timeout:
        raise AiQueryError(f"the LLM server did not answer within {wait:.0f} s")
    except requests.exceptions.RequestException:
        raise AiQueryError("the LLM server is not reachable")
    with budget.lock:
        budget.cache[key] = answer
    return answer


def _usage_of(data) -> tuple:
    """(prompt tokens, completion tokens) of an OpenAI-style answer, None where the server reported none."""
    u = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(u, dict):
        return None, None
    return u.get("prompt_tokens"), u.get("completion_tokens")



def _server_reason(raw: bytes) -> str:
    """The short reason in an OpenAI-style error answer ({"error": {"message"}} or {"detail"}), one line, at most 300 characters."""
    import json
    try:
        data = json.loads(raw[:8192] or b"{}")
    except ValueError:
        return ""
    err = data.get("error") if isinstance(data, dict) else None
    text = err.get("message") if isinstance(err, dict) else (err if isinstance(err, str) else (data.get("detail") if isinstance(data, dict) else None))
    if not isinstance(text, str):
        return ""
    line = "".join(ch for ch in text.strip().splitlines()[0] if ch.isprintable()) if text.strip() else ""
    return line[:300]

def _post(url: str, body: dict, headers: dict, wait: float, budget: Budget, max_bytes: int = 0) -> tuple:
    """One chat completion: (the model's text, prompt tokens, completion tokens); a count the server did not report is None."""
    raw = _post_raw(url, body, headers, wait, budget, max_bytes or MAX_ANSWER_BYTES)
    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise AiQueryError("the model gave no answer")
    if not isinstance(content, str):
        raise AiQueryError("the model gave no answer")
    return (content, *_usage_of(data))


def _post_raw(url: str, body: dict, headers: dict, wait: float, budget: Budget, max_bytes: int) -> bytes:
    """One POST, no redirect followed, the whole exchange within `wait` seconds, at most `max_bytes` read."""
    done = threading.Event()
    box: dict = {}

    def run():
        try:
            with requests.Session() as session:
                session.trust_env = False          # no HTTP(S)_PROXY / netrc: values go to the checked address and nowhere else
                with session.post(url, json=body, headers=headers, timeout=(min(5.0, wait), wait), allow_redirects=False, stream=True) as r:
                    box["status"] = r.status_code
                    box["raw"] = r.raw.read(max_bytes + 1 if r.status_code == 200 else 8192, decode_content=True)
        except BaseException as e:          # handed to the caller
            box["error"] = e
        finally:
            done.set()

    threading.Thread(target=run, daemon=True, name="ai-query-call").start()
    end = time.monotonic() + wait
    while not done.wait(0.25):          # a cancel or the statement's timeout stops the wait, not only the end of this call
        if budget.cancelled:
            raise AiQueryError("the query was cancelled")
        if budget.timed_out:
            raise AiQueryError(timeout_message(budget))
        if time.monotonic() >= end:
            raise requests.exceptions.Timeout()
    if "error" in box:
        raise box["error"]
    status = box["status"]
    if 300 <= status < 400:
        raise AiQueryError("the LLM server answered with a redirect, which is not followed")
    if status != 200:
        reason = _server_reason(box.get("raw") or b"") if 400 <= status < 500 else ""
        raise AiQueryError(f"the LLM server answered HTTP {status}" + (f": {reason}" if reason else ""))
    raw = box["raw"]
    if len(raw) > max_bytes:
        raise AiQueryError(f"the model's answer is larger than {max_bytes // 1024} KB")
    return raw


MAX_EMBED_ANSWER_BYTES = 64 * 1024 * 1024


def embed(model: str, texts: list, timeout: float = 120.0, any_model: bool = False, user: Optional[dict] = None,
          feature: str = "vector_search") -> list:
    """One vector per text from the local server's /embeddings, with a model of the `embedding_models` allowlist (vector search).
    Same address rules as chat(): the checked base URL, no proxy, no redirect. AiQueryError with a reason that names no text."""
    try:
        entry, base, api_key = _target(model, "embedding", f"model '{model}' is not allowed for vector search", any_model=any_model)
    except AiQueryError as e:
        raise AiQueryError(str(e).replace("no local LLM server", "no local model server")) from None
    texts = [str(t)[:MAX_INPUT_CHARS] for t in texts]
    if not texts:
        return []
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    budget = Budget(max_calls=1, deadline=time.monotonic() + timeout)
    from web import llm_gateway
    try:
        from web import llm_catalogue, llm_adapters
        with llm_gateway.guard(user, feature, llm_catalogue.provider_kind(entry.server), entry.alias) as ticket:
            try:
                with _using(entry, user):
                    raw = _post_raw(f"{base}/embeddings", {"model": entry.model_id, "input": texts}, headers, timeout, budget,
                                    MAX_EMBED_ANSWER_BYTES)
            except (llm_catalogue.ModelBusy, llm_catalogue.ModelPinned) as e:
                raise ModelUnavailable(str(e))
            except llm_adapters.AdapterError as e:
                raise AiQueryError(str(e))
            try:
                tokens_in = _usage_of(json.loads(raw))[0]
            except ValueError:
                tokens_in = None
            ticket.usage(tokens_in, 0, sum(len(t) for t in texts), 0)
    except llm_gateway.LlmLimitError as e:
        raise AiQueryError(str(e))
    except requests.exceptions.Timeout:
        raise AiQueryError(f"the model server did not answer within {timeout:.0f} s")
    except requests.exceptions.RequestException:
        raise AiQueryError("the model server is not reachable")
    except AiQueryError as exc:
        raise AiQueryError(str(exc).replace("the LLM server", "the model server")) from None
    try:
        data = json.loads(raw)["data"]
        ordered = sorted(data, key=lambda d: d.get("index", 0))
        vectors = [[float(x) for x in d["embedding"]] for d in ordered]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AiQueryError("the model server gave no embeddings")
    if len(vectors) != len(texts) or not vectors or len({len(v) for v in vectors}) != 1 or not vectors[0]:
        raise AiQueryError("the model server gave no embeddings")
    if not all(math.isfinite(x) for v in vectors for x in v):
        raise AiQueryError("the model server answered numbers that are not finite (NaN or infinity): check the embedding model")
    return vectors
