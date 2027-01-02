"""Fake LLM servers for the model catalogue's tests (scratch/test_llm_catalogue.py, scratch/verify_llm_servers_ui.py): one threaded
HTTP server per type, speaking just enough of Lemonade, Unsloth Studio, LM Studio, Ollama and a plain OpenAI-compatible server to list,
load and unload models and to answer a chat, and recording every request (method, path, JSON body, Authorization header).
    fake = FakeServer("lemonade", 8893, models=[("Qwen", "chat"), ("nomic", "embedding")], loaded={"Qwen"}); fake.start()
Run alone (`python _fake_llm_servers.py <type> <port> <json models> [loaded,...]`) it serves until killed."""
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeServer:
    def __init__(self, typ, port, models=(), loaded=(), pinned=(), key=None, answer='{"sql": "SELECT 1 AS n", "explanation": "One."}'):
        self.typ, self.port, self.key, self.answer = typ, port, key, answer
        self.models = [(m, k) for m, k in models]
        self.loaded, self.pinned = set(loaded), set(pinned)
        self.requests, self.delay, self.fail_load, self.busy = [], 0.0, False, False
        self.max_pos = {}            # Unsloth: max_position_embeddings its config route reads from a cached folder
        self.context = None          # a context window in tokens (~4 characters each): a longer chat answers 400 with the reason
        self.cached = {}             # Unsloth: folder of a cached model (/api/models/cached-model-path), for models that are not GGUF
        self.tasks = {}              # Unsloth: 'task' of a model that is no chat model (text-to-image, text-to-speech)
        self.quants = {}             # Unsloth: the downloaded GGUF variant its list names per model
        self.late_fail = None       # Unsloth: a slow load that fails answers 200, spaces, then {"_deferred_error": ...}
        self.lock = threading.Lock()
        self.httpd = None

    def kind(self, m):
        return dict(self.models).get(m, "chat")

    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _send(self, code, obj):
                out = json.dumps(obj).encode()
                self.send_response(code); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else None
                path = self.path
                with fake.lock:
                    fake.requests.append((method, path, body, self.headers.get("Authorization")))
                if fake.key and self.headers.get("Authorization") != f"Bearer {fake.key}":
                    return self._send(401, {"error": {"message": "Not authenticated"}})
                return fake.route(self, method, path.split("?")[0], body)

            def do_GET(self): self._handle("GET")
            def do_POST(self): self._handle("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.httpd:
            self.httpd.shutdown(); self.httpd.server_close(); self.httpd = None

    def chat(self, h, body):
        m = (body or {}).get("model")
        if m not in dict(self.models):
            return h._send(404, {"error": {"message": f"model {m} not found"}})
        if self.context and len(json.dumps(body.get("messages"))) // 4 > self.context:
            return h._send(400, {"error": {"message": f"Message too long: {len(json.dumps(body.get('messages'))) // 4} tokens exceeds the "
                                                      f"{self.context}-token context window.", "code": "context_length_exceeded"}})
        if self.typ in ("lemonade", "unsloth") and m not in self.loaded:
            return h._send(409, {"error": {"message": f"model {m} is not loaded"}})
        self.loaded.add(m)                      # LM Studio / Ollama / plain: they load on demand
        self.busy = True
        try:
            time.sleep(self.delay)
        finally:
            self.busy = False
        h._send(200, {"choices": [{"message": {"role": "assistant", "content": self.answer}, "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 40, "completion_tokens": 9}})

    def embed(self, h, body):
        texts = (body or {}).get("input") or []
        texts = [texts] if isinstance(texts, str) else texts
        h._send(200, {"data": [{"index": i, "embedding": [float(len(t) % 7), 1.0, 0.5]} for i, t in enumerate(texts)],
                      "usage": {"prompt_tokens": 3 * len(texts)}})

    def load(self, h, m):
        if self.late_fail:
            out = b"    " + json.dumps({"_deferred_error": {"status_code": 500, "detail": self.late_fail}}).encode()
            h.send_response(200); h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(out))); h.end_headers(); h.wfile.write(out)
            return
        if self.fail_load:
            return h._send(500, {"error": {"message": "out of memory"}})
        self.loaded.add(m); h._send(200, {"status": "loaded", "model": m})

    def unload(self, h, m):
        self.loaded.discard(m); h._send(200, {"status": "unloaded", "model": m})

    def route(self, h, method, path, body):
        t = self.typ
        if path.endswith("/chat/completions") and method == "POST":
            return self.chat(h, body)
        if path.endswith("/embeddings") and method == "POST":
            return self.embed(h, body)
        if t == "lemonade":
            if path == "/api/v1/models":
                return h._send(200, {"data": [{"id": m, "labels": ["embeddings"] if k == "embedding" else ["llm"]} for m, k in self.models]})
            if path == "/api/v1/health":
                return h._send(200, {"model_loaded": next(iter(self.loaded), None), "all_models_loaded": [
                    {"model_name": m, "type": "embedding" if self.kind(m) == "embedding" else "llm", "pinned": m in self.pinned,
                     "is_busy": self.busy} for m in sorted(self.loaded)]})
            if path == "/api/v1/load": return self.load(h, (body or {}).get("model_name"))
            if path == "/api/v1/unload": return self.unload(h, (body or {}).get("model_name"))
        if t == "unsloth":
            if path == "/v1/models":
                return h._send(200, {"data": [{"id": m, "loaded": m in self.loaded, **({"quant": self.quants[m]} if m in self.quants else {}),
                                              **({"task": self.tasks[m]} if m in self.tasks else {})} for m, _ in self.models]})   # Unsloth: local models carry "loaded"
            if path.startswith("/api/models/config/"):
                from urllib.parse import unquote
                folder = unquote(path[len("/api/models/config/"):])
                return h._send(200, {"is_gguf": False, "max_position_embeddings": self.max_pos.get(folder)})
            if path == "/api/models/cached-model-path":
                from urllib.parse import urlparse, parse_qs
                rid = (parse_qs(urlparse(h.path).query).get("repo_id") or [""])[0]
                if rid not in self.cached:
                    return h._send(404, {"detail": "not cached"})
                return h._send(200, {"path": self.cached[rid], "is_dir": True})
            if path == "/api/inference/status":
                return h._send(200, {"loaded": sorted(self.loaded), "active_model": next(iter(sorted(self.loaded)), None),
                                     "load_in_flight": False})
            if path == "/api/inference/load":
                b = body or {}
                return self.load(h, b.get("model_path") + (":" + b["gguf_variant"] if b.get("gguf_variant") else ""))
            if path == "/api/inference/unload":
                b = body or {}
                return self.unload(h, b.get("model_path") + (":" + b["gguf_variant"] if b.get("gguf_variant") else ""))
        if t == "lmstudio" and path == "/api/v0/models":
            return h._send(200, {"data": [{"id": m, "type": "embeddings" if k == "embedding" else "llm",
                                           "state": "loaded" if m in self.loaded else "not-loaded"} for m, k in self.models]})
        if t == "ollama":
            if path == "/api/tags": return h._send(200, {"models": [{"name": m} for m, _ in self.models]})
            if path == "/api/ps": return h._send(200, {"models": [{"name": m} for m in sorted(self.loaded)]})
            if path == "/api/generate" and (body or {}).get("keep_alive") == 0: return self.unload(h, body.get("model"))
        if t == "openai" and path == "/v1/models":
            return h._send(200, {"data": [{"id": m} for m, _ in self.models]})
        h._send(404, {"detail": "not found"})

    def paths(self, method=None):
        with self.lock:
            return [(m, p.split("?")[0], b) for m, p, b, _ in self.requests if method is None or m == method]

    def clear(self):
        with self.lock:
            self.requests.clear()


if __name__ == "__main__":
    typ, port, models = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])
    loaded = sys.argv[4].split(",") if len(sys.argv) > 4 and sys.argv[4] else []
    import os
    srv = FakeServer(typ, port, models=models, loaded=loaded)
    srv.delay = float(os.environ.get("FAKE_DELAY") or 0)          # seconds each chat answer takes (the busy warning in a browser test)
    srv.start()
    threading.Event().wait()
