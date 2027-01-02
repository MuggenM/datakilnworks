"""One small adapter per LLM server type (web/llm_catalogue.py): list a server's models, say which are loaded, load and unload one.
These requests never carry a prompt and are not LLM calls (those go through web/ai_llm.py and the LLM gateway).

Every request: no proxy (trust_env off), no redirect, a 10 s timeout (a load: its own), at most 2 MB read. Errors are AdapterError
with "<server name>: <plain reason>", never the server's address or answer text."""
import logging
from typing import Any, Dict, List

import requests

from web import llm_catalogue as cat

logger = logging.getLogger("localspark.llm_adapters")
MAX_ANSWER = 2 * 1024 * 1024
TIMEOUT = 10


MAX_CONTEXT = 1_048_576         # the largest window the studio asks a server for

class AdapterError(RuntimeError):
    pass


def _root(address: str) -> str:
    a = (address or "").rstrip("/")
    return a[:-3] if a.endswith("/v1") else a


class Adapter:
    can_unload = False
    loads_itself = True          # the server loads a model on the first request for it
    timeout = TIMEOUT            # a picker asks with a shorter one

    def __init__(self, server: Dict[str, Any]):
        self.server = server
        self.name = server.get("name") or server.get("id") or "LLM server"
        self.base = (server.get("address") or "").rstrip("/")
        self.root = _root(self.base)

    def _headers(self) -> Dict[str, str]:
        key = cat.server_key(self.server)
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _req(self, method: str, url: str, body=None, timeout: float = TIMEOUT):
        from web.llm_settings import check_local_base_url
        try:
            check_local_base_url(self.base)
        except ValueError as e:
            raise AdapterError(f"{self.name}: {e}")
        s = requests.Session()
        s.trust_env = False
        try:
            r = s.request(method, url, json=body, headers=self._headers(), timeout=min(timeout, self.timeout) if timeout == TIMEOUT else timeout,
                          allow_redirects=False, stream=True)
            raw = r.raw.read(MAX_ANSWER + 1, decode_content=True)
        except requests.exceptions.Timeout:
            raise AdapterError(f"{self.name}: did not answer within {timeout:.0f} s")
        except requests.exceptions.RequestException:
            raise AdapterError(f"{self.name}: not reachable")
        finally:
            s.close()
        if r.status_code in (401, 403):
            raise AdapterError(f"{self.name}: the server refused the key")
        if r.status_code >= 300:
            raise AdapterError(f"{self.name}: the server answered HTTP {r.status_code}")
        if len(raw) > MAX_ANSWER:
            raise AdapterError(f"{self.name}: the answer is too large")
        try:
            import json
            return json.loads(raw or b"{}")
        except ValueError:
            raise AdapterError(f"{self.name}: the answer is not JSON")

    def models(self) -> List[Dict[str, Any]]:
        loaded = {m["id"]: m for m in self.loaded()}
        return [{"id": mid, "kind": kind, "loaded": mid in loaded, "pinned": bool(loaded.get(mid, {}).get("pinned"))}
                for mid, kind in self._list()]

    def _list(self):
        data = self._req("GET", f"{self.base}/models")
        return [(str(m.get("id")), "chat") for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]

    def loaded(self) -> List[Dict[str, Any]]:
        return []

    def load(self, model_id: str, timeout: float) -> None:
        return None

    def unload(self, model_id: str) -> None:
        return None


class Lemonade(Adapter):
    can_unload = True
    loads_itself = False

    def _list(self):
        data = self._req("GET", f"{self.base}/models?show_all=true")
        out = []
        for m in data.get("data") or []:
            if isinstance(m, dict) and m.get("id"):
                labels = " ".join(str(x) for x in (m.get("labels") or []))
                out.append((str(m["id"]), "embedding" if "embed" in labels.lower() else "chat"))
        return out

    def loaded(self):
        data = self._req("GET", f"{self.base}/health")
        return [{"id": str(m.get("model_name")), "kind": "embedding" if "embed" in str(m.get("type") or "").lower() else "chat",
                 "pinned": bool(m.get("pinned")), "busy": bool(m.get("is_busy"))}
                for m in data.get("all_models_loaded") or [] if isinstance(m, dict) and m.get("model_name")]

    def models(self):
        out = super().models()
        kinds = {m["id"]: m["kind"] for m in self.loaded()}
        for m in out:                      # the health answer knows the type of a loaded model for sure
            m["kind"] = kinds.get(m["id"], m["kind"])
        return out

    def load(self, model_id, timeout):
        self._req("POST", f"{self.base}/load", {"model_name": model_id}, timeout=timeout)

    def unload(self, model_id):
        self._req("POST", f"{self.base}/unload", {"model_name": model_id})


def _pinned(model_id):
    """'<model>:<variant>' -> (model, variant); a plain name -> (name, None). Repository ids and paths hold no ':'."""
    base, sep, variant = str(model_id).rpartition(":")
    return (base, variant) if sep and base and variant and "/" not in variant else (str(model_id), None)


# Unsloth's 'task' of a model: chat models carry none (or one of these); image, speech, audio models are left out
_CHAT_TASKS = {"text-generation", "text2text-generation", "image-text-to-text", "conversational", "chat"}
_EMBEDDING_TASKS = {"feature-extraction", "sentence-similarity", "embedding", "embeddings"}


def _task_kind(row):
    task = str(row.get("task") or "").strip().lower()
    if not task or task in _CHAT_TASKS:
        return "chat"
    return "embedding" if task in _EMBEDDING_TASKS else None


class Unsloth(Adapter):
    can_unload = True
    loads_itself = False

    def _rows(self):
        return [m for m in (self._req("GET", f"{self.base}/models").get("data") or []) if isinstance(m, dict) and m.get("id")]

    def _offered(self, rows):
        # Unsloth also lists each downloaded GGUF variant as '<model>:<variant>'. A bare name lets it pick a variant itself,
        # which may be one it has to download (hand test N86): a model that has pinned variants is offered only by those.
        ids = [str(m["id"]) for m in rows]
        with_variants = {_pinned(i)[0] for i in ids if _pinned(i)[1]}
        return [i for i in ids if _pinned(i)[1] or i not in with_variants]

    def _list(self):
        rows = self._rows()
        kinds = {str(m["id"]): _task_kind(m) for m in rows}
        return [(i, kinds[i]) for i in self._offered(rows) if kinds.get(i)]

    def _cached_folder(self, repo_id):
        from urllib.parse import quote
        try:
            r = self._req("GET", f"{self.root}/api/models/cached-model-path?repo_id={quote(str(repo_id), safe='/')}")
        except AdapterError:                # not cached (404) or an older Unsloth: by its name, as before
            return None
        path = r.get("path") if isinstance(r, dict) else None
        return path if r.get("is_dir") is True and isinstance(path, str) and path.startswith("/") else None

    def _native_context(self, folder):
        """The context window the model's own config.json declares (Unsloth's config route reads it from the folder)."""
        from urllib.parse import quote
        try:
            r = self._req("GET", f"{self.root}/api/models/config/{quote(folder, safe='/')}")
        except AdapterError:
            return None
        n = r.get("max_position_embeddings") if isinstance(r, dict) else None
        return n if isinstance(n, int) and not isinstance(n, bool) and 512 <= n <= MAX_CONTEXT else None

    def _body(self, model_id):
        model, variant = _pinned(model_id)
        return {"model_path": model, **({"gguf_variant": variant} if variant else {})}

    def loaded(self):
        data = self._req("GET", f"{self.root}/api/inference/status")
        busy = bool(data.get("load_in_flight"))
        rows = self._rows()
        if any("loaded" in m for m in rows):            # its list marks what is loaded, under the names it offers
            offered = set(self._offered(rows))
            return [{"id": str(m["id"]), "kind": "chat", "pinned": False, "busy": busy}
                    for m in rows if m.get("loaded") and str(m["id"]) in offered]
        names = []
        for m in data.get("loaded") or []:
            n = m if isinstance(m, str) else (m.get("model") or m.get("model_path") or m.get("id")) if isinstance(m, dict) else None
            if n and n not in names:
                names.append(str(n))
        if not names and data.get("active_model"):
            names.append(str(data["active_model"]))
        return [{"id": n, "kind": "chat", "pinned": False, "busy": busy} for n in names]

    def load(self, model_id, timeout):
        body = self._body(model_id)
        if "gguf_variant" not in body:      # a bare GGUF name: the variant its list says is downloaded, never one it picks itself
            quant = next((m.get("quant") for m in self._rows() if str(m["id"]) == str(model_id)), None)
            if isinstance(quant, str) and quant and ":" not in quant and "/" not in quant:
                body["gguf_variant"] = quant
        if "gguf_variant" not in body:      # not GGUF: by its cached folder, like Unsloth's own screen (by name it asks Hugging Face,
            folder = self._cached_folder(body["model_path"])       # which refuses a repository that is gone or private)
            if folder:
                body["model_path"] = folder
                window = self._native_context(folder)   # Unsloth's default for such a model is 2048 tokens, too few for the copilot
                if window:
                    body["max_seq_length"] = window
        # use_saved_settings: what the request leaves unset comes from the model's settings saved in Unsloth (a Context Length
        # set there; without it a model that is not GGUF got 2048 tokens, too few for the copilot's prompt)
        data = self._req("POST", f"{self.root}/api/inference/load", {**body, "require_idle": True, "use_saved_settings": True}, timeout=timeout)
        # A load that takes more than 15 s gets its HTTP 200 sent at once (spaces keep the connection open) and a failure
        # after that arrives as {"_deferred_error": {"status_code", "detail"}} in the body (hand test N86: taken as loaded).
        late = data.get("_deferred_error") if isinstance(data, dict) else None
        if late is not None:
            detail = late.get("detail") if isinstance(late, dict) else None
            text = detail.strip().splitlines()[0][:200] if isinstance(detail, str) and detail.strip() else ""
            code = late.get("status_code") if isinstance(late, dict) else None
            raise AdapterError(f"{self.name}: the model could not be loaded ({text or f'HTTP {code}'})")

    def unload(self, model_id):
        self._req("POST", f"{self.root}/api/inference/unload", self._body(model_id))


class LmStudio(Adapter):
    def _all(self):
        return [m for m in self._req("GET", f"{self.root}/api/v0/models").get("data") or [] if isinstance(m, dict) and m.get("id")]

    def models(self):
        return [{"id": str(m["id"]), "kind": "embedding" if "embed" in str(m.get("type") or "") else "chat",
                 "loaded": m.get("state") == "loaded", "pinned": False} for m in self._all()]

    def loaded(self):
        return [{"id": m["id"], "kind": m["kind"], "pinned": False, "busy": False} for m in self.models() if m["loaded"]]


class Ollama(Adapter):
    can_unload = True

    def _list(self):
        return [(str(m.get("name")), "chat") for m in self._req("GET", f"{self.root}/api/tags").get("models") or []
                if isinstance(m, dict) and m.get("name")]

    def loaded(self):
        return [{"id": str(m.get("name")), "kind": "chat", "pinned": False, "busy": False}
                for m in self._req("GET", f"{self.root}/api/ps").get("models") or [] if isinstance(m, dict) and m.get("name")]

    def unload(self, model_id):
        self._req("POST", f"{self.root}/api/generate", {"model": model_id, "keep_alive": 0})


class Cloud(Adapter):
    def models(self):
        return [{"id": m, "kind": "chat", "loaded": False, "pinned": False} for m in cat.CLOUD_MODELS.get(self.server.get("type"), [])]


_BY_TYPE = {"lemonade": Lemonade, "unsloth": Unsloth, "lmstudio": LmStudio, "ollama": Ollama, "openai": Adapter,
            "cloud_openai": Cloud, "cloud_gemini": Cloud, "cloud_anthropic": Cloud}


def adapter(server: Dict[str, Any]) -> Adapter:
    return _BY_TYPE.get(server.get("type"), Adapter)(server)
