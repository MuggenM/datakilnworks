"""A tiny OpenAI-compatible server for the vector search tests: POST /v1/embeddings answers bag-of-words vectors over a fixed vocabulary
(texts sharing words point the same way), POST /v1/chat/completions records the prompt and answers fixed SQL. `STATE` counts the
texts embedded, can make the server fail (`fail`: an HTTP status, or "redirect") and records chat prompts.
    from _fake_embeddings import start, STATE; base = start()   # http://127.0.0.1:<port>/v1"""
import json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VOCAB = ["late", "delivery", "parcel", "week", "arrived", "promised", "date", "refund", "money", "back", "price", "broken", "screen",
         "damaged", "box", "thanks", "great", "service", "friendly", "slow", "courier", "lost", "missing", "order", "invoice", "wrong"]
STATE = {"embedded": 0, "calls": 0, "attempts": 0, "fail": None, "nan": False, "delay": 0.0, "prompts": [], "answer": "SELECT 1 AS x"}


def vector(text: str):
    words = [w.strip(".,!?;:'\"").lower() for w in str(text).split()]
    v = [float(sum(1 for w in words if w == term)) for term in VOCAB]
    v.append(0.1)                    # never all zeros
    return v


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._answer(200, {"data": [{"id": "fake-embed"}, {"id": "fake-chat"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path.endswith("/embeddings"):
            STATE["attempts"] += 1           # every embedding request, failed ones too
            if STATE["delay"]:
                time.sleep(STATE["delay"])
        fail = STATE["fail"]
        if fail == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if fail:
            return self._answer(int(fail), {"error": "failing on purpose"})
        if self.path.endswith("/embeddings"):
            texts = body.get("input")
            texts = [texts] if isinstance(texts, str) else list(texts or [])
            STATE["embedded"] += len(texts)
            STATE["calls"] += 1
            return self._answer(200, {"object": "list", "model": body.get("model"),
                                      "data": [{"object": "embedding", "index": i,
                                                "embedding": [float("nan")] * len(vector(t)) if STATE["nan"] else vector(t)}
                                               for i, t in enumerate(texts)]})
        if self.path.endswith("/chat/completions"):
            STATE["prompts"].append(body.get("messages") or [])
            return self._answer(200, {"choices": [{"message": {"role": "assistant", "content": "```sql\n" + STATE["answer"] + "\n```"},
                                                   "finish_reason": "stop"}]})
        self._answer(404, {"error": "unknown"})


def start(port: int = 0) -> str:
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/v1"


if __name__ == "__main__":                 # inside a throwaway studio: python _fake_embeddings.py <port>
    import sys, time
    start(int(sys.argv[1]))
    while True:
        time.sleep(3600)
