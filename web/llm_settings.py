"""
Platform Settings - LLM Endpoints & Cloud API Keys Management Service.
Provides secure storage, environment synchronization, key masking,
and live connectivity diagnostics for Ollama, LM Studio, OpenAI, Gemini, and Anthropic.
"""

import os
import json
import time
import logging
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timezone
import requests

logger = logging.getLogger("localspark.llm_settings")

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
# Holds LLM API keys: kept with the other secrets (DKW_SECRETS_DIR, web/secrets_store.py), not on the data volume.
from web.secrets_store import secret_path as _secret_path
LLM_CONFIG_FILE = _secret_path("llm_config.json")

DEFAULT_LLM_CONFIG = {
    "ollama_host": os.environ.get("OLLAMA_HOST", "http://10.0.2.2:11434"),
    "lmstudio_host": os.environ.get("LMSTUDIO_HOST", "http://10.0.2.2:1234"),
    "openai_api_key": os.environ.get("OPENAI_API_KEY", ""),
    "gemini_api_key": os.environ.get("GEMINI_API_KEY", ""),
    "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
    # ai_query's LLM (web/ai_llm.py): a local OpenAI-compatible server only, and only the models listed here
    "local_openai_base_url": "",
    "local_openai_api_key": "",
    "ai_query_models": [],
    # vector search's embedding models (web/vector_index.py), on the same local server
    "embedding_models": [],
    "default_provider": "auto",
    "default_model": "",
    "auto_load_models": True,
    "updated_at": None,
    "updated_by": None
}


import ipaddress
from urllib.parse import urlsplit

# Where a local LLM server may be: private networks, NetBird / CGNAT (100.64.0.0/10) and this machine. Never a public address: ai_query
# sends table values to it.
_LOCAL_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8",
                                                   "fc00::/7", "::1/128")]
MAX_AI_QUERY_MODELS = 20


def check_local_base_url(url: str) -> str:
    """The OpenAI-compatible base URL without a trailing /, or ValueError with the reason. The host must be a literal IP address in
    _LOCAL_NETS: a name could resolve anywhere (and differently later), so names are refused."""
    raw = (url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise ValueError("the address of the local LLM server must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("put no user name or password in the address: use the key field")
    if parts.query or parts.fragment:
        raise ValueError("the address of the local LLM server must have no ? or # part")
    try:
        ip = ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        raise ValueError("the local LLM server must be given by its IP address (a private network, NetBird or this machine), not by a name")
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not any(ip in net for net in _LOCAL_NETS):
        raise ValueError("the local LLM server must have a private, NetBird (100.64.0.0/10) or loopback address")
    try:
        parts.port
    except ValueError:
        raise ValueError("the port of the local LLM server is not valid")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def clean_ai_query_models(models: Any) -> List[str]:
    """The model ids ai_query may use: 1-200 printable characters each, at most MAX_AI_QUERY_MODELS, no duplicates."""
    if not isinstance(models, list):
        raise ValueError("the models ai_query may use must be a list")
    out: List[str] = []
    for m in models:
        name = str(m).strip() if isinstance(m, str) else ""
        if not name or len(name) > 200 or not name.isprintable():
            raise ValueError("each model ai_query may use needs 1 to 200 printable characters")
        if name not in out:
            out.append(name)
    if len(out) > MAX_AI_QUERY_MODELS:
        raise ValueError(f"at most {MAX_AI_QUERY_MODELS} models can be allowed for ai_query")
    return out


def mask_key(key: Optional[str]) -> str:
    """Returns a masked representation of an API key for safe UI display."""
    if not key:
        return ""
    key_str = str(key).strip()
    if len(key_str) <= 8:
        return "••••••••"
    return f"{key_str[:4]}••••••••{key_str[-4:]}"


def is_masked_or_empty(val: Optional[str]) -> bool:
    """Checks if a string is empty or contains masking characters."""
    if not val:
        return True
    return "••••" in val or "****" in val


def sync_environment_and_runtime(config: Dict[str, Any]):
    """
    Propagates current LLM settings to os.environ and hot-updates
    active runtime modules (genie, playground, copilot) without requiring restarts.
    """
    ollama_host = (config.get("ollama_host") or "").strip().rstrip("/")
    lmstudio_host = (config.get("lmstudio_host") or "").strip().rstrip("/")
    openai_key = (config.get("openai_api_key") or "").strip()
    gemini_key = (config.get("gemini_api_key") or "").strip()
    anthropic_key = (config.get("anthropic_api_key") or "").strip()

    if ollama_host:
        os.environ["OLLAMA_HOST"] = ollama_host
    elif "OLLAMA_HOST" in os.environ and not config.get("ollama_host"):
        os.environ.pop("OLLAMA_HOST", None)

    if lmstudio_host:
        os.environ["LMSTUDIO_HOST"] = lmstudio_host
        os.environ["LM_STUDIO_HOST"] = lmstudio_host
    elif "LMSTUDIO_HOST" in os.environ and not config.get("lmstudio_host"):
        os.environ.pop("LMSTUDIO_HOST", None)
        os.environ.pop("LM_STUDIO_HOST", None)

    if openai_key:
        os.environ["OPENAI_API_KEY"] = openai_key
    elif "OPENAI_API_KEY" in os.environ and not config.get("openai_api_key"):
        os.environ.pop("OPENAI_API_KEY", None)

    if gemini_key:
        os.environ["GEMINI_API_KEY"] = gemini_key
    elif "GEMINI_API_KEY" in os.environ and not config.get("gemini_api_key"):
        os.environ.pop("GEMINI_API_KEY", None)

    if anthropic_key:
        os.environ["ANTHROPIC_API_KEY"] = anthropic_key
    elif "ANTHROPIC_API_KEY" in os.environ and not config.get("anthropic_api_key"):
        os.environ.pop("ANTHROPIC_API_KEY", None)

    # Hot-update web.genie candidate hosts
    try:
        import web.genie as genie
        if ollama_host:
            if ollama_host in genie.OLLAMA_CANDIDATE_HOSTS:
                genie.OLLAMA_CANDIDATE_HOSTS.remove(ollama_host)
            genie.OLLAMA_CANDIDATE_HOSTS.insert(0, ollama_host)
        if lmstudio_host:
            if lmstudio_host in genie.LMSTUDIO_CANDIDATE_HOSTS:
                genie.LMSTUDIO_CANDIDATE_HOSTS.remove(lmstudio_host)
            genie.LMSTUDIO_CANDIDATE_HOSTS.insert(0, lmstudio_host)
    except Exception as e:
        logger.debug(f"Could not hot-sync web.genie: {e}")

    # Hot-update web.playground candidate hosts
    try:
        import web.playground as playground
        if ollama_host:
            if ollama_host in playground.OLLAMA_CANDIDATE_HOSTS:
                playground.OLLAMA_CANDIDATE_HOSTS.remove(ollama_host)
            playground.OLLAMA_CANDIDATE_HOSTS.insert(0, ollama_host)
        if lmstudio_host:
            if lmstudio_host in playground.LMSTUDIO_CANDIDATE_HOSTS:
                playground.LMSTUDIO_CANDIDATE_HOSTS.remove(lmstudio_host)
            playground.LMSTUDIO_CANDIDATE_HOSTS.insert(0, lmstudio_host)
    except Exception as e:
        logger.debug(f"Could not hot-sync web.playground: {e}")


def load_llm_config() -> Dict[str, Any]:
    """Loads LLM settings from disk, filling in defaults and syncing runtime environment."""
    os.makedirs(METADATA_DIR, exist_ok=True)
    config = DEFAULT_LLM_CONFIG.copy()

    if os.path.exists(LLM_CONFIG_FILE):
        try:
            with open(LLM_CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                config.update(saved)
        except Exception as e:
            logger.warning(f"Failed to read {LLM_CONFIG_FILE}, using defaults: {e}")

    sync_environment_and_runtime(config)
    return config


def _public_servers(raw: Dict[str, Any]) -> list:
    from web import llm_catalogue
    return llm_catalogue.public_servers(raw)


def get_masked_llm_config() -> Dict[str, Any]:
    """Returns platform LLM configuration with secrets masked for safe client transmission."""
    raw = load_llm_config()
    return {
        "ollama_host": raw.get("ollama_host") or "http://10.0.2.2:11434",
        "lmstudio_host": raw.get("lmstudio_host") or "http://10.0.2.2:1234",
        "openai_api_key_masked": mask_key(raw.get("openai_api_key")),
        "openai_api_key_set": bool(raw.get("openai_api_key")),
        "gemini_api_key_masked": mask_key(raw.get("gemini_api_key")),
        "gemini_api_key_set": bool(raw.get("gemini_api_key")),
        "anthropic_api_key_masked": mask_key(raw.get("anthropic_api_key")),
        "anthropic_api_key_set": bool(raw.get("anthropic_api_key")),
        "local_openai_base_url": raw.get("local_openai_base_url") or "",
        "local_openai_api_key_masked": mask_key(raw.get("local_openai_api_key")),
        "local_openai_api_key_set": bool(raw.get("local_openai_api_key")),
        "ai_query_models": list(raw.get("ai_query_models") or []),
        "embedding_models": list(raw.get("embedding_models") or []),
        "default_provider": (raw.get("default_provider") if raw.get("default_provider") not in (None, "", "heuristic") else "auto"),   # the rule-based engine is gone
        "default_model": raw.get("default_model") or "",
        "fallback_model": raw.get("fallback_model") or "",
        "llm_servers": _public_servers(raw),
        "auto_load_models": raw.get("auto_load_models", True),
        "updated_at": raw.get("updated_at"),
        "updated_by": raw.get("updated_by")
    }


def save_llm_config(payload: Dict[str, Any], updated_by: str = "admin") -> Dict[str, Any]:
    """
    Saves updated LLM endpoints and API keys.
    Handles masked keys (preserves existing key if masked placeholder is passed).
    """
    os.makedirs(METADATA_DIR, exist_ok=True)
    current = load_llm_config()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # Update endpoints
    if "ollama_host" in payload and payload["ollama_host"] is not None:
        current["ollama_host"] = str(payload["ollama_host"]).strip()

    if "lmstudio_host" in payload and payload["lmstudio_host"] is not None:
        current["lmstudio_host"] = str(payload["lmstudio_host"]).strip()

    # Update Cloud API keys - preserve existing if masked or untouched
    if "openai_api_key" in payload:
        new_val = payload["openai_api_key"]
        if new_val == "__CLEAR__":
            current["openai_api_key"] = ""
        elif new_val and not is_masked_or_empty(new_val):
            current["openai_api_key"] = str(new_val).strip()

    if "gemini_api_key" in payload:
        new_val = payload["gemini_api_key"]
        if new_val == "__CLEAR__":
            current["gemini_api_key"] = ""
        elif new_val and not is_masked_or_empty(new_val):
            current["gemini_api_key"] = str(new_val).strip()

    if "anthropic_api_key" in payload:
        new_val = payload["anthropic_api_key"]
        if new_val == "__CLEAR__":
            current["anthropic_api_key"] = ""
        elif new_val and not is_masked_or_empty(new_val):
            current["anthropic_api_key"] = str(new_val).strip()

    if payload.get("local_openai_base_url") is not None:
        url = str(payload["local_openai_base_url"]).strip()
        current["local_openai_base_url"] = check_local_base_url(url) if url else ""

    if "local_openai_api_key" in payload:
        new_val = payload["local_openai_api_key"]
        if new_val == "__CLEAR__":
            current["local_openai_api_key"] = ""
        elif new_val and not is_masked_or_empty(new_val):
            current["local_openai_api_key"] = str(new_val).strip()

    if payload.get("ai_query_models") is not None:
        current["ai_query_models"] = clean_ai_query_models(payload["ai_query_models"])

    if payload.get("embedding_models") is not None:
        current["embedding_models"] = clean_ai_query_models(payload["embedding_models"])

    if payload.get("llm_servers") is not None:         # web/llm_catalogue.py: the LLM servers and their ticked models
        from web import llm_catalogue
        if "legacy_model_ids" not in current:          # the old bare names keep resolving (existing SQL, vector indexes)
            current["legacy_model_ids"] = {"chat": list(current.get("ai_query_models") or []),
                                           "embedding": list(current.get("embedding_models") or [])}
        current["llm_servers"] = llm_catalogue.clean_servers(payload["llm_servers"], llm_catalogue.servers(current))

    if "fallback_model" in payload and payload["fallback_model"] is not None:
        current["fallback_model"] = str(payload["fallback_model"]).strip()

    if payload.get("llm_limits") is not None:          # web/llm_gateway.py: limits per role (validated there)
        from web.llm_gateway import clean_limits
        current["llm_limits"] = clean_limits(payload["llm_limits"])

    if "default_provider" in payload and payload["default_provider"]:
        current["default_provider"] = str(payload["default_provider"]).strip()

    if "default_model" in payload and payload["default_model"] is not None:
        current["default_model"] = str(payload["default_model"]).strip()

    if "auto_load_models" in payload:
        current["auto_load_models"] = bool(payload["auto_load_models"])

    current["updated_at"] = now_str
    current["updated_by"] = updated_by

    try:
        with open(LLM_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2)
        try:
            os.chmod(LLM_CONFIG_FILE, 0o600)
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Failed to write {LLM_CONFIG_FILE}: {e}")
        raise RuntimeError(f"Could not write platform LLM settings: {e}")

    sync_environment_and_runtime(current)
    return get_masked_llm_config()


def reset_llm_config(updated_by: str = "admin") -> Dict[str, Any]:
    """Resets platform LLM configuration back to defaults/env vars."""
    if os.path.exists(LLM_CONFIG_FILE):
        try:
            os.remove(LLM_CONFIG_FILE)
        except Exception as e:
            logger.warning(f"Could not remove {LLM_CONFIG_FILE}: {e}")

    config = DEFAULT_LLM_CONFIG.copy()
    config["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    config["updated_by"] = updated_by
    sync_environment_and_runtime(config)
    return get_masked_llm_config()


def test_llm_connection(
    provider: str,
    host: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None
) -> Dict[str, Any]:
    """
    Performs live connectivity, authentication, and model discovery tests
    for a specified LLM provider.
    """
    config = load_llm_config()
    prov = (provider or "").lower().strip()

    if prov == "local_openai":
        try:
            target = check_local_base_url(host or config.get("local_openai_base_url") or "")
        except ValueError as e:
            return {"success": False, "provider": "local_openai", "error": str(e), "message": str(e)}
        key = api_key if api_key and not is_masked_or_empty(api_key) else (config.get("local_openai_api_key") or "")
        t0 = time.time()
        try:
            res = requests.get(f"{target}/models", timeout=3.5, allow_redirects=False,
                               headers={"Authorization": f"Bearer {key}"} if key else {})
            latency_ms = round((time.time() - t0) * 1000, 1)
            if res.status_code != 200:
                return {"success": False, "provider": "local_openai", "host": target, "latency_ms": latency_ms,
                        "error": f"HTTP {res.status_code}", "message": f"The server answered HTTP {res.status_code}."}
            models = [m.get("id") for m in (res.json().get("data") or []) if isinstance(m, dict) and isinstance(m.get("id"), str)]
            return {"success": True, "provider": "local_openai", "host": target, "latency_ms": latency_ms, "models": models,
                    "count": len(models), "message": f"Connected to {target} ({len(models)} model(s))."}
        except Exception as e:
            return {"success": False, "provider": "local_openai", "host": target, "latency_ms": None,
                    "error": type(e).__name__, "message": f"Could not reach the server at {target} ({type(e).__name__})."}

    # 1. OLLAMA
    if prov == "ollama":
        target_host = (host or config.get("ollama_host") or "http://10.0.2.2:11434").strip().rstrip("/")
        if not target_host.startswith("http"):
            target_host = f"http://{target_host}"

        t0 = time.time()
        try:
            res = requests.get(f"{target_host}/api/tags", timeout=3.5)
            latency_ms = round((time.time() - t0) * 1000, 1)

            if res.status_code == 200:
                data = res.json()
                models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
                return {
                    "success": True,
                    "provider": "ollama",
                    "host": target_host,
                    "latency_ms": latency_ms,
                    "models": models,
                    "count": len(models),
                    "message": f"Successfully connected to Ollama at {target_host} ({len(models)} model(s) detected)."
                }
            else:
                return {
                    "success": False,
                    "provider": "ollama",
                    "host": target_host,
                    "latency_ms": latency_ms,
                    "error": f"Ollama HTTP {res.status_code}: {res.text[:200]}",
                    "message": f"Ollama server responded with error code {res.status_code}."
                }
        except requests.exceptions.ConnectionError:
            return {
                "success": False,
                "provider": "ollama",
                "host": target_host,
                "latency_ms": None,
                "error": f"Connection refused at {target_host}",
                "message": f"Could not reach Ollama at {target_host}. Ensure Ollama is running (OLLAMA_HOST=0.0.0.0)."
            }
        except Exception as e:
            return {
                "success": False,
                "provider": "ollama",
                "host": target_host,
                "latency_ms": None,
                "error": str(e),
                "message": f"Error connecting to Ollama: {str(e)}"
            }

    # 2. LM STUDIO
    elif prov in ("lmstudio", "lm_studio"):
        target_host = (host or config.get("lmstudio_host") or "http://10.0.2.2:1234").strip().rstrip("/")
        if not target_host.startswith("http"):
            target_host = f"http://{target_host}"

        t0 = time.time()
        try:
            # First attempt native LM Studio /api/v0/models to check loaded state
            try:
                res = requests.get(f"{target_host}/api/v0/models", timeout=3.5)
            except Exception:
                res = None

            latency_ms = round((time.time() - t0) * 1000, 1)

            if res and res.status_code == 200:
                data = res.json()
                raw_models = data.get("data", [])
                loaded = [m["id"] for m in raw_models if m.get("state") == "loaded"]
                all_models = [m["id"] for m in raw_models if m.get("id")]
                return {
                    "success": True,
                    "provider": "lmstudio",
                    "host": target_host,
                    "latency_ms": latency_ms,
                    "models": all_models,
                    "loaded_models": loaded,
                    "count": len(all_models),
                    "message": f"Connected to LM Studio at {target_host} ({len(all_models)} model(s) available, {len(loaded)} currently loaded)."
                }

            # Fallback to OpenAI-compatible endpoint /v1/models
            res2 = requests.get(f"{target_host}/v1/models", timeout=3.5)
            latency_ms2 = round((time.time() - t0) * 1000, 1)

            if res2.status_code == 200:
                data2 = res2.json()
                models2 = [m.get("id", "") for m in data2.get("data", []) if m.get("id")]
                return {
                    "success": True,
                    "provider": "lmstudio",
                    "host": target_host,
                    "latency_ms": latency_ms2,
                    "models": models2,
                    "loaded_models": [],
                    "count": len(models2),
                    "message": f"Connected to LM Studio v1 API at {target_host} ({len(models2)} model(s) available)."
                }
            else:
                return {
                    "success": False,
                    "provider": "lmstudio",
                    "host": target_host,
                    "latency_ms": latency_ms2,
                    "error": f"LM Studio HTTP {res2.status_code}: {res2.text[:200]}",
                    "message": f"LM Studio responded with error status {res2.status_code}."
                }
        except requests.exceptions.ConnectionError:
            return {
                "success": False,
                "provider": "lmstudio",
                "host": target_host,
                "latency_ms": None,
                "error": f"Connection refused at {target_host}",
                "message": f"Could not reach LM Studio at {target_host}. Ensure LM Studio Local Server is started on port 1234."
            }
        except Exception as e:
            return {
                "success": False,
                "provider": "lmstudio",
                "host": target_host,
                "latency_ms": None,
                "error": str(e),
                "message": f"Error connecting to LM Studio: {str(e)}"
            }

    # 3. OPENAI
    elif prov == "openai":
        target_key = api_key if api_key and not is_masked_or_empty(api_key) else config.get("openai_api_key", "")
        if not target_key:
            return {
                "success": False,
                "provider": "openai",
                "latency_ms": None,
                "error": "No API key configured",
                "message": "OpenAI API key is missing. Please enter your API key to test."
            }

        t0 = time.time()
        try:
            headers = {"Authorization": f"Bearer {target_key}"}
            res = requests.get("https://api.openai.com/v1/models", headers=headers, timeout=5.0)
            latency_ms = round((time.time() - t0) * 1000, 1)

            if res.status_code == 200:
                data = res.json()
                all_ids = [m.get("id", "") for m in data.get("data", [])]
                chat_models = [m for m in all_ids if "gpt" in m or "o1" in m or "o3" in m][:8]
                return {
                    "success": True,
                    "provider": "openai",
                    "latency_ms": latency_ms,
                    "models": chat_models or ["gpt-4o", "gpt-4o-mini"],
                    "count": len(chat_models),
                    "message": f"OpenAI API key verified successfully ({latency_ms}ms latency)."
                }
            elif res.status_code == 401:
                return {
                    "success": False,
                    "provider": "openai",
                    "latency_ms": latency_ms,
                    "error": "HTTP 401 Unauthorized",
                    "message": "Authentication failed: Invalid OpenAI API key."
                }
            else:
                return {
                    "success": False,
                    "provider": "openai",
                    "latency_ms": latency_ms,
                    "error": f"HTTP {res.status_code}: {res.text[:200]}",
                    "message": f"OpenAI returned status {res.status_code}."
                }
        except Exception as e:
            return {
                "success": False,
                "provider": "openai",
                "latency_ms": None,
                "error": str(e),
                "message": f"Failed to connect to OpenAI API: {str(e)}"
            }

    # 4. GOOGLE GEMINI
    elif prov == "gemini":
        target_key = api_key if api_key and not is_masked_or_empty(api_key) else config.get("gemini_api_key", "")
        if not target_key:
            return {
                "success": False,
                "provider": "gemini",
                "latency_ms": None,
                "error": "No API key configured",
                "message": "Google Gemini API key is missing. Please enter your API key to test."
            }

        t0 = time.time()
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models?key={target_key}"
            res = requests.get(url, timeout=5.0)
            latency_ms = round((time.time() - t0) * 1000, 1)

            if res.status_code == 200:
                data = res.json()
                raw_models = [m.get("name", "").replace("models/", "") for m in data.get("models", [])]
                gemini_models = [m for m in raw_models if "gemini" in m][:6]
                return {
                    "success": True,
                    "provider": "gemini",
                    "latency_ms": latency_ms,
                    "models": gemini_models or ["gemini-1.5-flash", "gemini-1.5-pro"],
                    "count": len(gemini_models),
                    "message": f"Google Gemini API key verified successfully ({latency_ms}ms latency)."
                }
            elif res.status_code in (400, 403):
                return {
                    "success": False,
                    "provider": "gemini",
                    "latency_ms": latency_ms,
                    "error": f"HTTP {res.status_code}",
                    "message": "Authentication failed: Invalid Google Gemini API key or quota issue."
                }
            else:
                return {
                    "success": False,
                    "provider": "gemini",
                    "latency_ms": latency_ms,
                    "error": f"HTTP {res.status_code}: {res.text[:200]}",
                    "message": f"Google Gemini API returned status {res.status_code}."
                }
        except Exception as e:
            return {
                "success": False,
                "provider": "gemini",
                "latency_ms": None,
                "error": str(e),
                "message": f"Failed to connect to Google Gemini API: {str(e)}"
            }

    # 5. ANTHROPIC CLAUDE
    elif prov == "anthropic":
        target_key = api_key if api_key and not is_masked_or_empty(api_key) else config.get("anthropic_api_key", "")
        if not target_key:
            return {
                "success": False,
                "provider": "anthropic",
                "latency_ms": None,
                "error": "No API key configured",
                "message": "Anthropic API key is missing. Please enter your API key to test."
            }

        t0 = time.time()
        try:
            # Test Anthropic models endpoint
            url = "https://api.anthropic.com/v1/models"
            headers = {
                "x-api-key": target_key,
                "anthropic-version": "2023-06-01"
            }
            res = requests.get(url, headers=headers, timeout=5.0)
            latency_ms = round((time.time() - t0) * 1000, 1)

            if res.status_code == 200:
                data = res.json()
                models = [m.get("id") for m in data.get("data", []) if m.get("id")]
                return {
                    "success": True,
                    "provider": "anthropic",
                    "latency_ms": latency_ms,
                    "models": models or ["claude-3-5-sonnet-20241022", "claude-3-haiku-20240307"],
                    "count": len(models),
                    "message": f"Anthropic Claude API key verified successfully ({latency_ms}ms latency)."
                }
            elif res.status_code == 401:
                return {
                    "success": False,
                    "provider": "anthropic",
                    "latency_ms": latency_ms,
                    "error": "HTTP 401 Unauthorized",
                    "message": "Authentication failed: Invalid Anthropic API key."
                }
            else:
                return {
                    "success": False,
                    "provider": "anthropic",
                    "latency_ms": latency_ms,
                    "error": f"HTTP {res.status_code}: {res.text[:200]}",
                    "message": f"Anthropic returned status {res.status_code}."
                }
        except Exception as e:
            return {
                "success": False,
                "provider": "anthropic",
                "latency_ms": None,
                "error": str(e),
                "message": f"Failed to connect to Anthropic API: {str(e)}"
            }

    else:
        return {
            "success": False,
            "provider": provider,
            "latency_ms": None,
            "error": f"Unknown provider: {provider}",
            "message": f"Provider '{provider}' is not supported for live connectivity test."
        }


# Initialize configuration and environment on module load
load_llm_config()
