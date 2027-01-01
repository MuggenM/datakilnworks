"""The model catalogue (docs/superpowers/specs/2027-01-01-model-catalogue-design.md): the LLM servers an administrator set up
(Platform Settings > AI > LLM servers, `llm_config.json` key `llm_servers`), the models ticked on each, their aliases
`<PREFIX>_<model id>`, and which server answers a name. A user picks a model by its alias; the alias says which server it is on.

A server: {"id", "name", "type", "address", "api_key", "machine", "prefix", "models": [{"id", "kind": chat|embedding, "ticked"}]}.
Addresses and keys never leave this module's callers on the server side (`public_servers` has neither)."""
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger("localspark.llm_catalogue")

TYPES = ("lemonade", "unsloth", "lmstudio", "ollama", "openai", "cloud_openai", "cloud_gemini", "cloud_anthropic")
CLOUD_TYPES = ("cloud_openai", "cloud_gemini", "cloud_anthropic")
DEFAULT_PREFIX = {"lemonade": "LEM", "unsloth": "UNS", "lmstudio": "LM", "ollama": "OLL", "openai": "OAI",
                  "cloud_openai": "OAI", "cloud_gemini": "GEM", "cloud_anthropic": "ANT"}
TYPE_NAMES = {"lemonade": "Lemonade", "unsloth": "Unsloth", "lmstudio": "LM Studio", "ollama": "Ollama", "openai": "OpenAI-compatible",
              "cloud_openai": "OpenAI", "cloud_gemini": "Google Gemini", "cloud_anthropic": "Anthropic"}
CLOUD_MODELS = {"cloud_openai": ["gpt-4o-mini", "gpt-4o"], "cloud_gemini": ["gemini-1.5-flash", "gemini-1.5-pro"],
                "cloud_anthropic": ["claude-3-5-sonnet-20241022", "claude-3-haiku-20240307"]}
CLOUD_KEY = {"cloud_openai": "openai_api_key", "cloud_gemini": "gemini_api_key", "cloud_anthropic": "anthropic_api_key"}
_PROVIDER_KIND = {"lemonade": "local", "unsloth": "local", "openai": "local", "lmstudio": "lmstudio", "ollama": "ollama",
                  "cloud_openai": "openai", "cloud_gemini": "gemini", "cloud_anthropic": "anthropic"}
RESTRICTED_TYPES = ("lemonade", "unsloth", "openai")       # their chat models: administrators and power users only (as ai_query)
LLM_ROLES = ("admin", "power_user")
KINDS = ("chat", "embedding")
_PREFIX_RE = re.compile(r"^[A-Z]{1,8}$")
_ID_RE = re.compile(r"^[a-z0-9_]{1,32}$")
MAX_SERVERS = 20
MAX_MODELS = 500


class UnknownModel(ValueError):
    pass


@dataclass
class Entry:
    server: Dict[str, Any]
    model_id: str
    alias: str
    kind: str


def alias_of(server: Dict[str, Any], model_id: str) -> str:
    return f"{server.get('prefix') or DEFAULT_PREFIX.get(server.get('type'), 'M')}_{model_id}"


def provider_kind(server: Dict[str, Any]) -> str:
    """The provider name the LLM gateway's limits per role use for this server."""
    return _PROVIDER_KIND.get(server.get("type"), "local")


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")[:32]
    return s or "server"


def _model_id(value: Any) -> str:
    v = str(value or "").strip()
    if not v or len(v) > 200 or any(ord(c) < 32 for c in v):
        raise ValueError("a model id must be 1-200 characters without control characters")
    return v


def clean_servers(payload: Any, old: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The servers as stored, or ValueError with the reason. A server without `api_key` keeps the key of the server with the same id
    in `old`; an empty `api_key` clears it. A server without `address` keeps its stored address the same way."""
    from web.llm_settings import check_local_base_url
    if not isinstance(payload, list):
        raise ValueError("llm_servers must be a list")
    if len(payload) > MAX_SERVERS:
        raise ValueError(f"at most {MAX_SERVERS} LLM servers")
    old_by_id = {s.get("id"): s for s in old or [] if isinstance(s, dict)}
    out, seen_ids, aliases = [], set(), {}
    for raw in payload:
        if not isinstance(raw, dict):
            raise ValueError("each LLM server must be an object")
        name = str(raw.get("name") or "").strip()
        if not name or len(name) > 60:
            raise ValueError("each LLM server needs a name of 1-60 characters")
        typ = str(raw.get("type") or "").strip()
        if typ not in TYPES:
            raise ValueError(f"{name}: unknown type '{typ}' (one of {', '.join(TYPES)})")
        sid = str(raw.get("id") or "").strip() or _slug(name)
        if not _ID_RE.match(sid):
            raise ValueError(f"{name}: the id must be 1-32 characters a-z, 0-9 or _")
        base, n = sid, 2
        while sid in seen_ids:
            sid = f"{base[:29]}_{n}"; n += 1
        seen_ids.add(sid)
        prefix = str(raw.get("prefix") or DEFAULT_PREFIX[typ]).strip()
        if not _PREFIX_RE.match(prefix):
            raise ValueError(f"{name}: the prefix must be 1-8 capital letters A-Z")
        if raw.get("address") is None:          # the settings screen never gets an address: an existing server keeps its own
            address = str((old_by_id.get(sid) or {}).get("address") or "").strip()
        else:
            address = str(raw.get("address") or "").strip()
        if typ in CLOUD_TYPES:
            address = ""
        else:
            if not address:
                raise ValueError(f"{name}: the address is missing")
            try:
                address = check_local_base_url(address)
            except ValueError as e:
                raise ValueError(f"{name}: {e}")
        if "api_key" in raw and raw["api_key"] is not None:
            api_key = str(raw["api_key"]).strip()
        else:
            api_key = (old_by_id.get(sid) or {}).get("api_key") or ""
        machine = str(raw.get("machine") or "").strip()[:60]
        models, mids = [], set()
        for m in raw.get("models") or []:
            if not isinstance(m, dict):
                raise ValueError(f"{name}: each model must be an object")
            mid = _model_id(m.get("id"))
            if mid in mids:
                continue
            mids.add(mid)
            kind = str(m.get("kind") or "chat")
            if kind not in KINDS:
                raise ValueError(f"{name}: the kind of {mid} must be chat or embedding")
            ticked = bool(m.get("ticked"))
            models.append({"id": mid, "kind": kind, "ticked": ticked})
            if ticked:
                alias = f"{prefix}_{mid}"
                if alias in aliases and aliases[alias] != name:
                    raise ValueError(f"the alias {alias} is ticked on two servers: {aliases[alias]} and {name}; "
                                     "give one of them another prefix or untick one")
                aliases[alias] = name
        if len(models) > MAX_MODELS:
            raise ValueError(f"{name}: at most {MAX_MODELS} models")
        out.append({"id": sid, "name": name, "type": typ, "address": address, "api_key": api_key, "machine": machine,
                    "prefix": prefix, "models": models})
    return out


def _from_old(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The servers of a configuration from before the catalogue: Ollama and LM Studio from their hosts (nothing ticked), the one
    local OpenAI-compatible server with its ai_query and embedding models ticked, the cloud providers whose key is set."""
    out = []
    for typ, key, sid in (("ollama", "ollama_host", "ollama"), ("lmstudio", "lmstudio_host", "lm_studio")):
        host = (cfg.get(key) or "").strip().rstrip("/")
        if host:
            out.append({"id": sid, "name": TYPE_NAMES[typ], "type": typ, "address": host + "/v1", "api_key": "", "machine": "",
                        "prefix": DEFAULT_PREFIX[typ], "models": []})
    base = (cfg.get("local_openai_base_url") or "").strip()
    if base:
        models = [{"id": m, "kind": "chat", "ticked": True} for m in cfg.get("ai_query_models") or []]
        models += [{"id": m, "kind": "embedding", "ticked": True} for m in cfg.get("embedding_models") or []
                   if m not in {x["id"] for x in models}]
        out.append({"id": "local_server", "name": "Local server", "type": "openai", "address": base,
                    "api_key": cfg.get("local_openai_api_key") or "", "machine": "", "prefix": "OAI", "models": models})
    for typ in CLOUD_TYPES:
        if (cfg.get(CLOUD_KEY[typ]) or "").strip():
            out.append({"id": typ, "name": TYPE_NAMES[typ], "type": typ, "address": "", "api_key": "", "machine": "",
                        "prefix": DEFAULT_PREFIX[typ], "models": [{"id": m, "kind": "chat", "ticked": False} for m in CLOUD_MODELS[typ]]})
    return out


def legacy_ids(cfg: Dict[str, Any]) -> Dict[str, set]:
    """Bare model ids that resolve without an alias: the old ai_query and embedding lists, kept from the first save of the servers."""
    stored = cfg.get("legacy_model_ids")
    if isinstance(stored, dict):
        return {"chat": set(stored.get("chat") or []), "embedding": set(stored.get("embedding") or [])}
    return {"chat": set(cfg.get("ai_query_models") or []), "embedding": set(cfg.get("embedding_models") or [])}


def servers(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    if cfg is None:
        from web.llm_settings import load_llm_config
        cfg = load_llm_config()
    stored = cfg.get("llm_servers")
    return [dict(s) for s in stored] if isinstance(stored, list) else _from_old(cfg)


def server_key(server: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> str:
    """The server's API key (a cloud server's lives in the cloud key fields)."""
    if server.get("type") in CLOUD_TYPES:
        if cfg is None:
            from web.llm_settings import load_llm_config
            cfg = load_llm_config()
        return (cfg.get(CLOUD_KEY[server["type"]]) or "").strip()
    return (server.get("api_key") or "").strip()


def entries(cfg: Optional[Dict[str, Any]] = None, kind: Optional[str] = None) -> List[Entry]:
    """Every ticked model of every server, of one kind when given."""
    out = []
    for s in servers(cfg):
        for m in s.get("models") or []:
            if m.get("ticked") and (kind is None or m.get("kind", "chat") == kind):
                out.append(Entry(server=s, model_id=m["id"], alias=alias_of(s, m["id"]), kind=m.get("kind", "chat")))
    return out


def resolve(name: str, kind: str = "chat", cfg: Optional[Dict[str, Any]] = None) -> Entry:
    """The ticked model of that alias (or legacy bare id, when it is ticked on exactly one server), or UnknownModel."""
    if cfg is None:
        from web.llm_settings import load_llm_config
        cfg = load_llm_config()
    name = str(name or "").strip()
    ents = entries(cfg, kind)
    for e in ents:
        if e.alias == name:
            return e
    if name in legacy_ids(cfg).get(kind, set()):
        same = [e for e in ents if e.model_id == name]
        if len(same) == 1:
            return same[0]
    raise UnknownModel(f"model '{name}' is not offered")


def may_use(entry: Entry, user: Optional[Dict[str, Any]], cfg: Optional[Dict[str, Any]] = None) -> bool:
    """The role rule: chat models of OpenAI-compatible servers for administrators and power users; then the LLM gateway's providers
    allowed for the role (embedding models: every role, the gateway decides)."""
    role = (user or {}).get("role") or "user"
    if entry.kind == "chat" and entry.server.get("type") in RESTRICTED_TYPES and role not in LLM_ROLES:
        return False
    from web import llm_gateway
    allowed = llm_gateway._role_limits(llm_gateway.limits(), role).get("providers")
    return not allowed or provider_kind(entry.server) in allowed


def offered(user: Optional[Dict[str, Any]], kind: str = "chat", cfg: Optional[Dict[str, Any]] = None) -> List[Entry]:
    """The ticked models of that kind this user may pick."""
    return [e for e in entries(cfg, kind) if may_use(e, user, cfg)]


def public_servers(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The servers for the settings screen: no address, no key."""
    out = []
    for s in servers(cfg):
        out.append({"id": s["id"], "name": s["name"], "type": s["type"], "machine": s.get("machine") or "",
                    "prefix": s.get("prefix") or DEFAULT_PREFIX.get(s["type"], ""), "has_key": bool(server_key(s, cfg)),
                    "models": [{"id": m["id"], "kind": m.get("kind", "chat"), "ticked": bool(m.get("ticked")),
                                "alias": alias_of(s, m["id"])} for m in s.get("models") or []]})
    return out


# ---- loading on demand (one studio process: the counts and locks live here) ----------------------------------------------
import os
import threading
import time
from collections import Counter
from contextlib import contextmanager

_STATE_LOCK = threading.Lock()
_MACHINE_LOCKS: Dict[str, threading.Lock] = {}
_RUNNING: Dict[str, Counter] = {}          # machine -> aliases of the studio's calls running there


class ModelBusy(RuntimeError):
    pass


class ModelPinned(RuntimeError):
    pass


def load_timeout() -> float:
    try:
        return float(max(10, min(3600, int(os.environ.get("LLM_LOAD_TIMEOUT", "600")))))
    except ValueError:
        return 600.0


def machine_of(server: Dict[str, Any]) -> str:
    return (server.get("machine") or "").strip() or f"server:{server.get('id')}"


def _machine_lock(machine: str) -> threading.Lock:
    with _STATE_LOCK:
        return _MACHINE_LOCKS.setdefault(machine, threading.Lock())


def _running(machine: str) -> Counter:
    with _STATE_LOCK:
        return Counter(_RUNNING.get(machine) or {})


def _where(server: Dict[str, Any]) -> str:
    label = (server.get("machine") or "").strip()
    return f"The {label} machine" if label else f"The server {server.get('name')}"


def _busy_text(entry: Entry, busy_with: str, user, cfg) -> str:
    fallback = (cfg.get("fallback_model") or "").strip()
    machine = machine_of(entry.server)
    usable = [e for e in offered(user, "chat", cfg) if e.alias != entry.alias and machine_of(e.server) != machine
              and not _running(machine_of(e.server))]
    usable.sort(key=lambda e: (e.alias != fallback, e.alias))
    names = [e.alias for e in usable[:3]]
    head = (f"{_where(entry.server)} is busy answering with {busy_with}; {entry.alias} would have to be loaded there first. "
            "Try again in a few minutes, or ")
    if not names:
        return head + "ask an administrator to make this model available on LM Studio."
    if len(names) == 1:
        return head + f"use {names[0]}, which is free."
    return head + f"use {', '.join(names[:-1])} or {names[-1]}, which are free."


def ensure_loaded(entry: Entry, user=None, cfg: Optional[Dict[str, Any]] = None) -> Optional[float]:
    """Make sure the entry's model is loaded; call it holding the entry's machine lock. None = nothing was loaded (it was loaded,
    or the server loads it by itself), else the seconds the load took. ModelBusy / ModelPinned / AdapterError otherwise."""
    from web import llm_adapters
    if cfg is None:
        from web.llm_settings import load_llm_config
        cfg = load_llm_config()
    ad = llm_adapters.adapter(entry.server)
    if not ad.can_unload and ad.loads_itself:
        return None                                     # LM Studio, a plain OpenAI-compatible server, the cloud
    if any(m["id"] == entry.model_id for m in ad.loaded()):
        return None
    machine = machine_of(entry.server)
    same = [s for s in servers(cfg) if machine_of(s) == machine]
    loaded = [(s, m) for s in same for m in llm_adapters.adapter(s).loaded()]
    running = _running(machine)
    if running:
        raise ModelBusy(_busy_text(entry, sorted(running)[0], user, cfg))
    busy = [(s, m) for s, m in loaded if m.get("busy")]
    if busy:
        raise ModelBusy(_busy_text(entry, alias_of(busy[0][0], busy[0][1]["id"]), user, cfg))
    in_way = [(s, m) for s, m in loaded if m.get("kind", "chat") == "chat" and not (s["id"] == entry.server["id"] and m["id"] == entry.model_id)]
    for s, m in in_way:
        if m.get("pinned"):
            raise ModelPinned(f"{entry.alias} cannot be loaded: the server keeps {m['id']} pinned. "
                              "An administrator has to unload it on the server.")
    t0 = time.monotonic()
    for s, m in in_way:
        a = llm_adapters.adapter(s)
        if a.can_unload:
            a.unload(m["id"])
    if not ad.loads_itself:
        ad.load(entry.model_id, load_timeout())
    seconds = round(time.monotonic() - t0, 1)
    logger.info("model loaded: server=%s model=%s seconds=%s user=%s", entry.server.get("name"), entry.alias, seconds,
                (user or {}).get("username") or "-")
    return seconds if not ad.loads_itself else None


@contextmanager
def using(entry: Entry, user=None):
    """Run one call on the entry's model: loaded first when needed, counted as running on its machine until the block ends.
    Yields the seconds spent loading, or None."""
    machine = machine_of(entry.server)
    with _machine_lock(machine):
        seconds = ensure_loaded(entry, user)
        with _STATE_LOCK:
            _RUNNING.setdefault(machine, Counter())[entry.alias] += 1
    try:
        yield seconds
    finally:
        with _STATE_LOCK:
            c = _RUNNING.get(machine)
            if c is not None:
                c[entry.alias] -= 1
                if c[entry.alias] <= 0:
                    del c[entry.alias]


def canonical(name: Optional[str], kind: str = "chat") -> str:
    """The alias a name stands for (an old bare name resolves to its alias), or the name itself when it resolves to nothing."""
    try:
        return resolve(name or "", kind).alias if name else ""
    except UnknownModel:
        return name or ""


def picker(user, cfg: Optional[Dict[str, Any]] = None, probe_timeout: float = 3.0) -> Dict[str, Any]:
    """What a model picker shows this user (Ask Data, the SQL copilot, the notebook assistant): one entry per server with the
    aliases the user may pick and which are loaded, plus the default. Asks every server what is loaded (run it off the event loop);
    a server that does not answer keeps its models, `available: False`. Never an address or a key."""
    from web import llm_adapters
    if cfg is None:
        from web.llm_settings import load_llm_config
        cfg = load_llm_config()
    by_server: Dict[str, Dict[str, Any]] = {}
    for e in offered(user, "chat", cfg):
        p = by_server.setdefault(e.server["id"], {"id": e.server["id"], "name": e.server["name"], "type": e.server["type"],
                                                  "available": True, "models": [], "loaded_models": [], "_server": e.server})
        p["models"].append(e.alias)
    for p in by_server.values():
        s = p.pop("_server")
        if s["type"] in CLOUD_TYPES:
            continue
        try:
            a = llm_adapters.adapter(s)
            a.timeout = probe_timeout
            ids = {m["id"] for m in a.loaded()} if (a.can_unload or not a.loads_itself or s["type"] == "lmstudio") else set()
            p["loaded_models"] = [alias_of(s, mid) for mid in ids if alias_of(s, mid) in p["models"]]
        except llm_adapters.AdapterError:
            p["available"] = False
    providers = list(by_server.values())
    aliases = [a for p in providers for a in p["models"]]
    default = (cfg.get("default_model") or "").strip()
    if default not in aliases:
        default = aliases[0] if aliases else ""
    default_provider = next((p["id"] for p in providers if default in p["models"]), "")
    return {"providers": providers, "default_provider": default_provider, "default_model": default}
