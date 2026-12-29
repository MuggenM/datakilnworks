#!/usr/bin/env python3
"""The notebook assistant (design docs/superpowers/specs/2026-12-29-notebook-assistant-design.md): Ask AI writes ONE cell, Fix with AI
corrects a failed cell; the LLM gets the request, the code cells above (never outputs), the tables the user may read and, for a fix only,
the cell's own text and error; never a made-up cell. Throwaway warehouse, a fake OpenAI-compatible server that records what it gets.
    ci/run_test.sh notebook_assistant"""
import json, logging, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMP = tempfile.mkdtemp(prefix="nbai_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared", f"{TMP}/nb/Users/admin", f"{TMP}/nb/Users/uma"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9", SANDBOX_URL="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
          "GOVERNANCE_NOTEBOOK_EXECUTION"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


class Fake:
    """An OpenAI-compatible server: answers `content` or HTTP `status`, records every POST body."""
    def __init__(self):
        self.posts, self.content, self.status = [], "", 200
        fake = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                body = json.dumps({"data": [{"id": "small-model"}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def do_POST(self):
                fake.posts.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))
                body = json.dumps({"choices": [{"message": {"role": "assistant", "content": fake.content}}]} if fake.status == 200 else {"error": "x"}).encode()
                self.send_response(fake.status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def sent(self):
        """Everything the last call sent to the model, as one text."""
        return "\n".join(m.get("content", "") for m in (self.posts[-1].get("messages") or [])) if self.posts else ""


import pyarrow as pa  # noqa: E402
from deltalake import write_deltalake  # noqa: E402
write_deltalake(f"{WH}/dbo/orders", pa.table({"order_id": [1, 2, 3], "amount": [9.5, 3.0, 7.25]}))
write_deltalake(f"{WH}/dbo/secret_t", pa.table({"secret_col": [1]}))

import nbformat  # noqa: E402
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook, new_output  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from web import auth, llm_settings, permissions  # noqa: E402
import web.app as app_module  # noqa: E402
from web import genie  # noqa: E402
genie.OLLAMA_CANDIDATE_HOSTS[:] = []
genie.LMSTUDIO_CANDIDATE_HOSTS[:] = []

auth.create_user("uma", "userpass1234", "Uma", role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")


def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl


def notebook(rel, cells):
    nb = new_notebook(cells=cells)
    nbformat.write(nb, os.path.join(TMP, "nb", rel))
    return [c["id"] for c in nb.cells]


ADMIN, USER = client("admin"), client("uma")
fake = Fake()
llm_settings.save_llm_config({"local_openai_base_url": fake.url, "ai_query_models": ["small-model"]})


def ask(cl, **body):
    return cl.post("/api/notebooks/assistant", json=body)


def reset_limit():
    from web import notebook_assistant
    notebook_assistant._CALLS.clear()


out_cell = new_code_cell("df = 1")
out_cell.outputs = [new_output("stream", name="stdout", text="SECRET_OUTPUT_123")]
ids = notebook("Users/admin/a.ipynb", [new_code_cell("import pandas as pd"), new_markdown_cell("# notes"), out_cell, new_code_cell("%sql\nSELEC 1")])
NB = "Users/admin/a.ipynb"

print("write")
fake.content = json.dumps({"code": "print(df)", "explanation": "Prints df."})
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[2], request="print the frame").json()
check("write_inserts_code: the model's code comes back", r.get("success") is True and r.get("code") == "print(df)" and r.get("explanation") == "Prints df.", r)
check("write_inserts_code: ...with provider, model and the cell id", r.get("provider") == "local" and r.get("model") == "small-model" and r.get("cell_id") == ids[2], r)
sent = fake.sent()
check("write_inserts_code: the earlier code cells, the request and the readable table are sent", all(w in sent for w in ("import pandas as pd", "df = 1", "print the frame", "warehouse.dbo.orders")), sent[-600:])
check("write_inserts_code: never an output, never a Markdown cell", "SECRET_OUTPUT_123" not in sent and "# notes" not in sent, sent[-600:])
check("write_inserts_code: the platform rules are in the prompt", all(w in sent for w in ("spark.sql", "/Volumes", "saveAsTable", "mlflow.sklearn.log_model", "pip install")), sent[:800])
ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x")
check("write_only_cells_above: asked on cell 1, cell 3 is not sent", "df = 1" not in fake.sent() and "import pandas as pd" in fake.sent(), fake.sent()[-400:])

print("fix")
fake.content = json.dumps({"code": "df = 3", "explanation": "fixed"})
r = ask(ADMIN, path=NB, mode="fix", cell_id=ids[2], source="df = 2",
        error={"ename": "NameError", "evalue": "name 'x' is not defined", "traceback": ["line A", "line B"]}).json()
sent = fake.sent()
check("fix_sends_error_and_editor_text: the editor's text and the error are sent, not the saved text",
      r.get("success") and "df = 2" in sent and "NameError" in sent and "line B" in sent and "df = 1" not in sent, (r, sent[-500:]))
fake.content = "Here is the fix:\n```sql\nSELECT 1\n```"
r = ask(ADMIN, path=NB, mode="fix", cell_id=ids[3], source="%sql\nSELEC 1", error={"ename": "ParserException", "evalue": "syntax", "traceback": []}).json()
check("fix_sql_cell_keeps_magic: a %sql cell stays a %sql cell", r.get("code") == "%sql\nSELECT 1", r)
r = ask(ADMIN, path=NB, mode="fix", cell_id=ids[1], source="# notes", error={"ename": "E", "evalue": "", "traceback": []})
check("fix: a Markdown cell cannot be fixed", r.status_code == 400, (r.status_code, r.text))

print("parse_answer")
from web import notebook_assistant  # noqa: E402
pa_ = notebook_assistant.parse_answer
check("parse_answer: JSON code", pa_(json.dumps({"code": "x = 1", "explanation": "e"}), False) == {"code": "x = 1", "explanation": "e"})
check("parse_answer: a python block inside prose", pa_("Sure.\n```python\nx = 2\n```\nDone.", False)["code"] == "x = 2")
check("parse_answer: thinking without its opening tag is removed too, its draft never becomes the cell (final review I2)",
      pa_("Let me draft: ```python\ndraft = 1\n``` hmm {not json}</think>\n" + json.dumps({"code": "final = 2"}), False)["code"] == "final = 2")
check("parse_answer: ...also when the final answer is a fence", pa_("```python\ndraft = 1\n```</think>\n```python\nfinal = 3\n```", False)["code"] == "final = 3")
check("parse_answer: thinking removed", pa_("<think>maybe x = 9</think>" + json.dumps({"code": "x = 3"}), False)["code"] == "x = 3")
for bad in ("I cannot help with that.", "", json.dumps({"code": "  "})):
    try: pa_(bad, False); got = "no error"
    except ValueError as e: got = str(e)
    check(f"parse_answer: no code = the exact error ({bad[:20]!r})", got == "the model did not return code", got)
try: pa_(json.dumps({"code": "x" * 70000}), False); got = "no error"
except ValueError as e: got = str(e)
check("parse_answer: an answer over 64 KB = 'the answer is too long'", got == "the answer is too long", got)

print("follow-ups")
check("follow-up 2: a %sql fix answered as a python block stays Python (no %sql in front of Python)",
      pa_("```python\nspark.sql('SELECT 1').show()\n```", True)["code"] == "spark.sql('SELECT 1').show()")
check("follow-up 2: ...a JSON answer in Python for a %sql cell stays Python",
      pa_(json.dumps({"code": "df = spark.sql('SELECT 1')"}), True)["code"] == "df = spark.sql('SELECT 1')")
check("follow-up 2: ...a JSON answer in SQL for a %sql cell gets %sql back", pa_(json.dumps({"code": "SELECT 1"}), True)["code"] == "%sql\nSELECT 1")
check("follow-up 2: ...%%sql is kept as it is", pa_(json.dumps({"code": "%%sql\nSELECT 1"}), True)["code"] == "%%sql\nSELECT 1")
with open(os.path.join(TMP, "nb", "Users/admin/half.ipynb"), "w") as f:
    f.write('{"nbformat": 4, "cells": [')                    # a notebook caught while it is being written
r = ask(ADMIN, path="Users/admin/half.ipynb", mode="write", cell_id=None, request="x")
check("follow-up 4: a notebook that cannot be read right now = 409 with a reason, not a 500", r.status_code == 409 and "try again" in r.json().get("detail", ""),
      (r.status_code, r.text[:200]))
import requests as _rq  # noqa: E402
from web import notebook_assistant as _na  # noqa: E402
real_call = _na._call
def _refuse(*a, **k):
    raise _rq.ConnectionError("HTTPConnectionPool(host='10.1.2.3', port=1234): Max retries exceeded")
_na._call = _refuse
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x").json()
_na._call = real_call
check("follow-up 7: a connection error never names the LLM server's address", r.get("success") is False and "10.1.2.3" not in json.dumps(r)
      and "did not answer" in (r.get("error") or ""), r)
reset_limit()

print("who and which LLM")
os.environ["GOVERNANCE_NOTEBOOK_EXECUTION"] = "admin_local"
uids = notebook("Users/uma/u.ipynb", [new_code_cell("x = 1")])
r = ask(USER, path="Users/uma/u.ipynb", mode="write", cell_id=uids[0], request="x")
check("no_route_refused: a user who cannot run notebook code (no sandbox here) gets 403 with the text",
      r.status_code == 403 and r.json().get("detail") == "You cannot run notebook code, so the notebook assistant is off", (r.status_code, r.text))
os.environ["GOVERNANCE_NOTEBOOK_EXECUTION"] = "all"
real_reader = permissions.table_reader
permissions.table_reader = lambda user: (lambda *a, **k: "secret_t" not in " ".join(map(str, a)).lower()) if (user or {}).get("username") == "uma" else real_reader(user)
r = ask(USER, path="Users/uma/u.ipynb", mode="write", cell_id=uids[0], request="x").json()
check("plain_user_tables: a plain user is not offered the ai_query server", r.get("success") is False and "No LLM" in (r.get("error") or ""), r)
r = ask(USER, path="Users/uma/u.ipynb", mode="write", cell_id=uids[0], request="x", provider="local", model="small-model").json()
check("plain_user_tables: ...and asking for it is refused", r.get("success") is False and "administrators and power users" in (r.get("error") or ""), r)
n = len(fake.posts)
permissions.table_reader = real_reader
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x").json()
check("plain_user_tables: the admin's prompt names secret_t (it is readable for them)", "secret_t" in fake.sent(), fake.sent()[-300:])
from web import notebook_assistant as na  # noqa: E402
captured = {}
real_ctx = genie.extract_schema_context
def spy(conn=None, can_read=None):
    captured["can_read"] = can_read
    return real_ctx(conn, can_read=can_read)
genie.extract_schema_context = spy
permissions.table_reader = lambda user: (lambda *a, **k: "secret_t" not in " ".join(map(str, a)).lower())
ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x")
check("plain_user_tables: the table list comes through table_reader (a hidden table is never sent)", captured.get("can_read") is not None and "secret_t" not in fake.sent(), fake.sent()[-300:])
permissions.table_reader = real_reader
genie.extract_schema_context = real_ctx
os.environ.pop("GOVERNANCE_NOTEBOOK_EXECUTION")

print("errors")
llm_settings.save_llm_config({"local_openai_base_url": "", "ai_query_models": []})
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x").json()
check("no_llm: the exact text", r.get("success") is False and r.get("error") == ("No LLM is set up for the notebook assistant. An administrator can set up "
      "the local server under Settings > LLM (for administrators and power users) or an Ollama / LM Studio server."), r)
llm_settings.save_llm_config({"local_openai_base_url": fake.url, "ai_query_models": ["small-model"]})
fake.content = "Sorry, I would rather not."
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x").json()
check("no_llm: prose without code = 'the model did not return code'", r.get("success") is False and "the model did not return code" in (r.get("error") or "") and not r.get("code"), r)
fake.status = 500
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x").json()
check("no_llm: a failing server = an error, no code", r.get("success") is False and not r.get("code"), r)
fake.status = 200
r = ask(ADMIN, path=NB, mode="write", cell_id="nosuchcell", request="x")
check("unknown_cell: 409", r.status_code == 409 and r.json().get("detail") == "the cell is no longer in the notebook", (r.status_code, r.text))
r = ask(ADMIN, path=NB, mode="explode", cell_id=ids[0], request="x")
check("a mode other than write / fix: 422", r.status_code == 422, r.status_code)

print("caps")
fake.content = json.dumps({"code": "pass"})
r = ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x" * 2001)
check("caps: a request over 2,000 characters = 400", r.status_code == 400, (r.status_code, r.text[:200]))
big = [new_code_cell(f"# cell {i:02d}\n" + "y" * 990) for i in range(30)]
bids = notebook("Users/admin/big.ipynb", big + [new_code_cell("last")])
reset_limit()
ask(ADMIN, path="Users/admin/big.ipynb", mode="write", cell_id=bids[-1], request="REQ_END_MARK")
sent = fake.sent()
check("caps: the request at the end of a long message still reaches the model (ai_llm cut every message at 8,000 characters)", "REQ_END_MARK" in sent, sent[-200:])
kept = [i for i in range(30) if f"# cell {i:02d}" in sent]
check("caps: only the newest cells that fit 12,000 characters, never half a cell",
      kept and kept == list(range(kept[0], 30)) and len(kept) <= 12 and all(sent.count("y" * 990) >= 1 for _ in [0]) and sent.count("y" * 990) == len(kept), kept)
tb = [f"frame {i:04d} " + "z" * 40 for i in range(200)]
ask(ADMIN, path=NB, mode="fix", cell_id=ids[2], source="df = 2", error={"ename": "E", "evalue": "v", "traceback": tb})
sent = fake.sent()
check("caps: a long traceback is cut to its last 4,000 characters", "frame 0199" in sent and "frame 0000" not in sent
      and sum(len(l) + 1 for l in tb if l[:10] in sent) <= 4100, [l[:10] for l in tb if l[:10] in sent][:3])

print("rate limit")
reset_limit()
codes = [ask(ADMIN, path=NB, mode="write", cell_id=ids[0], request="x").status_code for _ in range(21)]
check("rate_limit: the 21st call in a minute = 429", codes[:20] == [200] * 20 and codes[20] == 429, codes)
reset_limit()

print("log")
records = []
class Grab(logging.Handler):
    def emit(self, rec): records.append(rec.getMessage())
logging.getLogger("localspark.notebook_assistant").addHandler(Grab())
logging.getLogger("localspark.notebook_assistant").setLevel(logging.INFO)
fake.content = json.dumps({"code": "SECRET_CODE_456 = 1"})
ask(ADMIN, path=NB, mode="fix", cell_id=ids[2], source="SECRET_SOURCE_789", error={"ename": "E", "evalue": "SECRET_ERROR_000", "traceback": []},
    request="SECRET_REQUEST_111")
line = " ".join(records)
check("log_has_no_text: a line with mode, provider and model", "fix" in line and "local" in line and "small-model" in line, line)
check("log_has_no_text: ...and none of the request, code, source or error", not any(s in line for s in ("SECRET_CODE_456", "SECRET_SOURCE_789", "SECRET_ERROR_000", "SECRET_REQUEST_111")), line)

print("cell ids and the mark through the routes")
with open(os.path.join(TMP, "nb", "Users/admin/old.ipynb"), "w") as f:
    json.dump({"nbformat": 4, "nbformat_minor": 4, "metadata": {}, "cells": [{"cell_type": "code", "source": "q = 1", "metadata": {}, "outputs": [],
                                                                          "execution_count": None}]}, f)
d = ADMIN.get("/api/workspace/file", params={"path": "Users/admin/old.ipynb"}).json()
oid = (d.get("cells") or [{}])[0].get("id")
check("ui_cells_have_ids: an old notebook opened by someone who may edit it gets ids", bool(oid), d.get("cells"))
reset_limit()
fake.content = json.dumps({"code": "q2 = 2"})
r = ask(ADMIN, path="Users/admin/old.ipynb", mode="write", cell_id=oid, request="x").json()
check("ui_cells_have_ids: ...and Ask AI works on it", r.get("success") is True, r)
r = ADMIN.post("/api/workspace/notebook/cell/save", json={"path": "Users/admin/old.ipynb", "cell_index": 1, "source": "q = 3", "ai": {"provider": 5}})
check("ai_field_checked: a malformed ai mark = 422", r.status_code == 422, (r.status_code, r.text[:200]))
r = ADMIN.post("/api/workspace/notebook/cell/save", json={"path": "Users/admin/old.ipynb", "cell_index": 1, "source": "q = 3",
                                                          "ai": {"provider": "local", "model": "m" * 101}})
check("ai_field_checked: a model name over 100 characters = 422", r.status_code == 422, (r.status_code, r.text[:200]))
r = ADMIN.post("/api/workspace/notebook/cell/save", json={"path": "Users/admin/old.ipynb", "cell_index": 1, "source": "q = 3",
                                                          "ai": {"provider": "local", "model": "small-model"}}).json()
check("ai mark through the save route", (r.get("cell") or {}).get("ai") == {"provider": "local", "model": "small-model"}, r)
d = ADMIN.get("/api/workspace/file", params={"path": "Users/admin/old.ipynb"}).json()
check("...and the page's read shows it after a reload", (d.get("cells") or [{}])[0].get("ai") == {"provider": "local", "model": "small-model"}, d.get("cells"))

print("\n" + ("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED"), flush=True)
os._exit(1 if FAIL else 0)
