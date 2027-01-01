"""One gateway for all LLM use (docs/superpowers/specs/2027-01-01-llm-gateway-design.md).

Every LLM call, on the checked route (web/ai_llm.py: chat, embed) and the direct route (web/genie.py: call_ollama, call_lmstudio,
call_openai, call_gemini, call_anthropic), runs inside `guard(user, feature, provider, model)`:

    with llm_gateway.guard(user, "copilot", "ollama", model) as t:
        ... the HTTP call ...
        t.usage(tokens_in, tokens_out, sent_chars, received_chars)

On enter it checks the user's role limits (providers, the feature's model list, calls per minute for interactive features, tokens per
day) and raises LlmLimitError (recorded as `refused`); on exit it records one row in .metadata/llm_usage.db: time, user, role,
feature, provider, model, tokens in / out (estimated as characters / 4 when the server reported none), seconds, outcome, reason.
Never the prompt, the answer, a server's address or its error text (an error is recorded by its class only).

A store that cannot be opened refuses the call (limits that are not enforced must not look enforced); a failed write of the record
after the call is logged, never raised.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("localspark.llm_gateway")

FEATURES = ("sql", "copilot", "ask_data", "notebook_assistant", "vector_index", "vector_search", "embedding_test")
INTERACTIVE = frozenset({"copilot", "ask_data", "notebook_assistant", "vector_search"})   # the only ones counted per minute
PROVIDERS = ("local", "ollama", "lmstudio", "openai", "gemini", "anthropic")
ROLES = ("admin", "power_user", "user")
DEFAULT_LIMITS: Dict[str, Any] = {
    "roles": {
        "admin": {"calls_per_minute": 0, "tokens_per_day": 0, "providers": list(PROVIDERS)},
        "power_user": {"calls_per_minute": 60, "tokens_per_day": 2000000, "providers": list(PROVIDERS)},
        # no cloud provider; `local` stays: every user's vector_search / Ask Data lookup embeds there, and the chat features keep
        # their own role rule for it (copilot.LLM_ROLES, ai_query's admin / power user rule)
        "user": {"calls_per_minute": 20, "tokens_per_day": 200000, "providers": ["local", "ollama", "lmstudio"]},
    },
    "feature_models": {"copilot": [], "ask_data": [], "notebook_assistant": []},
}
_MAX_LIMIT = 10 ** 12

_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
    at TEXT NOT NULL, user TEXT NOT NULL, role TEXT NOT NULL, feature TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
    tokens_in INTEGER, tokens_out INTEGER, estimated INTEGER NOT NULL DEFAULT 0, seconds REAL, outcome TEXT NOT NULL, reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_user ON llm_calls(user, at);
CREATE INDEX IF NOT EXISTS idx_llm_calls_at ON llm_calls(at);
"""


class LlmLimitError(RuntimeError):
    """A limit refused the call. `reason`: provider | model | rate | tokens | store. str() is the message for the user."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


# ---------------------------------------------------------------- limits

def _clean_models(value: Any) -> list:
    from web.llm_settings import clean_ai_query_models
    return clean_ai_query_models(value or [])


def clean_limits(payload: Any) -> Dict[str, Any]:
    """The limits a PUT may store: known roles, providers and features, non-negative integers. ValueError with the reason."""
    if not isinstance(payload, dict):
        raise ValueError("limits must be an object")
    out = json.loads(json.dumps(DEFAULT_LIMITS))
    roles = payload.get("roles") or {}
    if not isinstance(roles, dict):
        raise ValueError("roles must be an object")
    for role, given in roles.items():
        if role not in ROLES:
            raise ValueError(f"unknown role: {role}")
        if not isinstance(given, dict):
            raise ValueError(f"the limits of {role} must be an object")
        for key in ("calls_per_minute", "tokens_per_day"):
            if key in given:
                v = given[key]
                if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > _MAX_LIMIT:
                    raise ValueError(f"{role}: {key} must be a whole number of 0 or more (0 = no limit)")
                out["roles"][role][key] = v
        if "providers" in given:
            prov = given["providers"]
            if not isinstance(prov, list) or any(p not in PROVIDERS for p in prov):
                raise ValueError(f"{role}: providers must be a list of {', '.join(PROVIDERS)}")
            out["roles"][role]["providers"] = [p for p in PROVIDERS if p in prov]
    fm = payload.get("feature_models") or {}
    if not isinstance(fm, dict):
        raise ValueError("feature_models must be an object")
    for feature, models in fm.items():
        if feature not in FEATURES:
            raise ValueError(f"unknown feature: {feature}")
        out["feature_models"][feature] = _clean_models(models)
    return out


def limits() -> Dict[str, Any]:
    """The stored limits with the defaults filled in (a bad stored value falls back to the defaults, logged)."""
    from web import llm_settings
    stored = llm_settings.load_llm_config().get("llm_limits")
    if not stored:
        return json.loads(json.dumps(DEFAULT_LIMITS))
    try:
        return clean_limits(stored)
    except ValueError as exc:
        logger.warning("stored LLM limits are not valid (%s): using the defaults", exc)
        return json.loads(json.dumps(DEFAULT_LIMITS))


def _role_limits(lim: Dict[str, Any], role: str) -> Dict[str, Any]:
    return lim["roles"].get(role if role in ROLES else "user") or lim["roles"]["user"]


# ---------------------------------------------------------------- store

def _db_path() -> str:
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "llm_usage.db")


def _conn() -> sqlite3.Connection:
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(_SCHEMA)
    return c


def init_llm_usage_db() -> None:
    _conn().close()


def _now() -> datetime.datetime:
    return datetime.datetime.now()


def _fmt(t: datetime.datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S")


def _today_start() -> str:
    return _fmt(_now().replace(hour=0, minute=0, second=0, microsecond=0))


def _tokens_since(c: sqlite3.Connection, user: str, since: str) -> int:
    r = c.execute("SELECT COALESCE(SUM(COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)), 0) FROM llm_calls "
                  "WHERE user = ? AND at >= ?", (user, since)).fetchone()
    return int(r[0] or 0)


def tokens_today(user: str) -> int:
    c = _conn()
    try:
        return _tokens_since(c, user, _today_start())
    finally:
        c.close()


def _record(row: Dict[str, Any]) -> None:
    try:
        c = _conn()
        try:
            with c:
                c.execute("INSERT INTO llm_calls (at, user, role, feature, provider, model, tokens_in, tokens_out, estimated, seconds, "
                          "outcome, reason) VALUES (:at, :user, :role, :feature, :provider, :model, :tokens_in, :tokens_out, :estimated, "
                          ":seconds, :outcome, :reason)", row)
        finally:
            c.close()
    except Exception as exc:          # noqa: BLE001  the call itself happened; a lost record is logged, never raised
        logger.warning("could not record an LLM call (%s)", type(exc).__name__)


def prune(days: Optional[int] = None) -> int:
    if days is None:
        try:
            days = int(os.getenv("LLM_USAGE_DAYS", "90"))
        except ValueError:
            days = 90
    cutoff = _fmt(_now() - datetime.timedelta(days=max(0, days)))
    c = _conn()
    try:
        with c:
            return c.execute("DELETE FROM llm_calls WHERE at < ?", (cutoff,)).rowcount
    finally:
        c.close()


def usage(user: Optional[str], days: int) -> Dict[str, Any]:
    """Calls summed by day, user, feature, provider and model over the last `days` days (today included); `user` None = everyone."""
    since = _fmt(_now().replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(days=max(1, days) - 1))
    where, args = "at >= ?", [since]
    if user is not None:
        where += " AND user = ?"
        args.append(user)
    c = _conn()
    try:
        out = [dict(r) for r in c.execute(
            "SELECT substr(at, 1, 10) AS day, user, feature, provider, model, "
            "SUM(outcome != 'refused') AS calls, COALESCE(SUM(tokens_in), 0) AS tokens_in, COALESCE(SUM(tokens_out), 0) AS tokens_out, "
            "COALESCE(SUM(CASE WHEN estimated = 1 THEN COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0) ELSE 0 END), 0) AS estimated_tokens, "
            "SUM(outcome = 'refused') AS refused, SUM(outcome = 'error') AS errors "
            f"FROM llm_calls WHERE {where} GROUP BY day, user, feature, provider, model ORDER BY day DESC, user, feature, model", args)]
    finally:
        c.close()
    totals = {k: sum(int(r[k] or 0) for r in out) for k in ("calls", "tokens_in", "tokens_out", "estimated_tokens", "refused", "errors")}
    return {"totals": totals, "rows": out, "days": days}


# ---------------------------------------------------------------- the guard

def _allowed_names(allowed) -> set:
    """A feature's model list as the names calls carry: each entry plus the alias it stands for (web/llm_catalogue.py canonical),
    so a bare model id saved before the catalogue still allows that model."""
    out = set(allowed)
    try:
        from web import llm_catalogue
        out |= {llm_catalogue.canonical(a) for a in allowed}
    except Exception:          # the catalogue unreadable: the names as stored (the stricter answer)
        pass
    return out


class Ticket:
    """One guarded call: `usage(...)` while inside, the record is written on exit."""

    def __init__(self, user: str, role: str, feature: str, provider: str, model: str, lim: Dict[str, Any]):
        self.user, self.role, self.feature, self.provider, self.model = user, role, feature, provider, model
        self._lim = lim
        self._started = 0.0
        self._tokens_in: Optional[int] = None
        self._tokens_out: Optional[int] = None
        self._sent = 0
        self._received = 0

    def _row(self, outcome: str, reason: str, seconds: Optional[float]) -> Dict[str, Any]:
        est = self._tokens_in is None or self._tokens_out is None
        t_in = self._tokens_in if self._tokens_in is not None else self._sent // 4
        t_out = self._tokens_out if self._tokens_out is not None else self._received // 4
        if outcome == "refused":
            t_in = t_out = 0
            est = False
        return {"at": _fmt(_now()), "user": self.user, "role": self.role, "feature": self.feature, "provider": self.provider,
                "model": self.model[:200], "tokens_in": int(t_in), "tokens_out": int(t_out), "estimated": 1 if est else 0,
                "seconds": seconds, "outcome": outcome, "reason": reason}

    def _refuse(self, reason: str, message: str) -> None:
        _record(self._row("refused", reason, None))
        raise LlmLimitError(reason, message)

    def __enter__(self) -> "Ticket":
        rl = _role_limits(self._lim, self.role)
        if self.provider not in rl["providers"]:
            self._refuse("provider", f"Your role may not use {self.provider}; an administrator can allow it in Platform Settings > AI.")
        allowed = self._lim["feature_models"].get(self.feature) or []
        if allowed and self.model not in _allowed_names(allowed):
            self._refuse("model", f"The model {self.model} is not allowed for {self.feature}.")
        try:
            c = _conn()
            try:
                per_minute = rl["calls_per_minute"]
                if per_minute and self.feature in INTERACTIVE:
                    since = _fmt(_now() - datetime.timedelta(seconds=60))
                    marks = ",".join("?" * len(INTERACTIVE))
                    n = c.execute(f"SELECT COUNT(*) FROM llm_calls WHERE user = ? AND at >= ? AND outcome != 'refused' "
                                  f"AND feature IN ({marks})", (self.user, since, *sorted(INTERACTIVE))).fetchone()[0]
                else:
                    n = 0
                used = _tokens_since(c, self.user, _today_start()) if rl["tokens_per_day"] else 0
            finally:
                c.close()
        except Exception as exc:          # noqa: BLE001  fail closed: limits that cannot be checked are not enforced
            logger.warning("the LLM usage store is not available (%s)", type(exc).__name__)
            raise LlmLimitError("store", "the usage store is not available")
        if per_minute and self.feature in INTERACTIVE and n >= per_minute:
            self._refuse("rate", f"You have reached {per_minute} AI requests a minute; try again in a minute.")
        if rl["tokens_per_day"] and used >= rl["tokens_per_day"]:
            self._refuse("tokens", f"You have used your {rl['tokens_per_day']} tokens for today; this resets at midnight (server time).")
        self._started = time.monotonic()
        return self

    def usage(self, tokens_in: Optional[int], tokens_out: Optional[int], sent_chars: int = 0, received_chars: int = 0) -> None:
        def _n(v):
            try:
                return max(0, int(v)) if v is not None and not isinstance(v, bool) else None
            except (TypeError, ValueError):
                return None
        self._tokens_in, self._tokens_out = _n(tokens_in), _n(tokens_out)
        self._sent, self._received = max(0, int(sent_chars or 0)), max(0, int(received_chars or 0))

    def __exit__(self, exc_type, exc, tb) -> bool:
        seconds = round(time.monotonic() - self._started, 3)
        if exc_type is None:
            _record(self._row("ok", "", seconds))
        else:
            _record(self._row("error", exc_type.__name__, seconds))
        return False


def guard(user: Optional[Dict[str, Any]], feature: str, provider: str, model: str) -> Ticket:
    """The gateway around one LLM call (see the module text). `user` = the account the call runs for (a user dict; None = '-' with the
    plain user's limits)."""
    if feature not in FEATURES:
        raise ValueError(f"unknown LLM feature: {feature}")
    if provider not in PROVIDERS:
        raise ValueError(f"unknown LLM provider: {provider}")
    name = str((user or {}).get("username") or "-")
    role = str((user or {}).get("role") or "user")
    return Ticket(name, role if role in ROLES else "user", feature, provider, str(model or ""), limits())
