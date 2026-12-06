#!/usr/bin/env python3
"""Text files in the workspace (.py, .sql, .md, .json, .yml, ...) can be edited and saved (hand test J1: a new Python file
could only be looked at, and its template read a demo table that only a development warehouse has).
    ci/run_test.sh workspace_text_edit
Checks on a throwaway workspace: the Python and SQL templates name no demo table; a text file is `editable` with the
SHA-256 of its content; PUT /api/workspace/file saves it (mode kept), refuses a stale base (409, file unchanged), a notebook,
a file that is not UTF-8 text, a file or text above the limit (413), a link, a missing file (404), another user's folder
(403); Shared and the user's own folder are writable. A Markdown file can be created with its content in one call (saving an
ai_query answer from the result grid): exact bytes, never over an existing file or a link, size limit, only .md files."""
import hashlib
import os
import stat
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="wstext_")
WH, NB = os.path.join(TMP, "warehouse"), os.path.join(TMP, "nb")
for d in (os.path.join(WH, "dbo"), os.path.join(WH, ".metadata"), NB):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=NB, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9",
                  WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:400]}" if detail != "" and not cond else ""))
    if not cond:
        FAIL.append(name)


from fastapi.testclient import TestClient  # noqa: E402
from web import auth, workspace  # noqa: E402
import web.app as app_module  # noqa: E402

auth.create_user("alice", "userpass1234", "Alice", role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
for u in ("admin", "alice"):
    workspace.init_user_workspace(u)
os.makedirs(os.path.join(NB, "Shared"), exist_ok=True)


def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl


ADMIN, ALICE = client("admin"), client("alice")
sha = lambda b: hashlib.sha256(b).hexdigest()
path_of = lambda rel: os.path.join(NB, rel)


def save(cl, rel, content, base):
    return cl.put("/api/workspace/file", json={"path": rel, "content": content, "base_sha256": base})


print("new files")
for typ, name in (("python", "helpers"), ("sql", "report")):
    r = ALICE.post("/api/workspace/item", json={"target_dir": "Users/alice", "name": name, "type": typ})
    check(f"a new {typ} file is created", r.status_code == 200, r.text[:200])
    text = open(path_of(r.json()["rel_path"])).read() if r.status_code == 200 else ""
    check(f"...its template names no demo table", "silver_employees" not in text and "dim_" not in text, text)

print("editing")
rel = "Users/alice/helpers.py"
d = ALICE.get("/api/workspace/file", params={"path": rel}).json()
raw = open(path_of(rel), "rb").read()
check("a text file is editable", d.get("editable") is True, d)
check("...with the SHA-256 of its content", d.get("content_sha256") == sha(raw), (d.get("content_sha256"), sha(raw)))
os.chmod(path_of(rel), 0o640)
new = "def add(a, b):\n    return a + b\n# é\n"
r = save(ALICE, rel, new, d["content_sha256"])
check("saving works", r.status_code == 200 and open(path_of(rel), encoding="utf-8").read() == new, (r.status_code, r.text[:200]))
check("...the answer has the new SHA-256", r.status_code == 200 and r.json().get("content_sha256") == sha(new.encode()), r.text[:200])
check("...the file mode is kept", stat.S_IMODE(os.stat(path_of(rel)).st_mode) == 0o640, oct(os.stat(path_of(rel)).st_mode))
check("...no temporary file is left", not [n for n in os.listdir(path_of("Users/alice")) if n.startswith(".")], os.listdir(path_of("Users/alice")))
r = save(ALICE, rel, "lost update\n", d["content_sha256"])
check("a stale base is refused (409)", r.status_code == 409, (r.status_code, r.text[:200]))
check("...and the file is unchanged", open(path_of(rel), encoding="utf-8").read() == new)

print("what cannot be edited")
nb = ALICE.post("/api/workspace/item", json={"target_dir": "Users/alice", "name": "nb", "type": "notebook"}).json()["rel_path"]
r = save(ALICE, nb, "{}", sha(open(path_of(nb), "rb").read()))
check("a notebook is refused", r.status_code == 400, (r.status_code, r.text[:200]))
open(path_of("Users/alice/data.bin"), "wb").write(b"\xff\xfe\x00binary")
d = ALICE.get("/api/workspace/file", params={"path": "Users/alice/data.bin"}).json()
check("a file that is not UTF-8 text is not editable", d.get("editable") is False, d.get("editable"))
r = save(ALICE, "Users/alice/data.bin", "text", sha(b"\xff\xfe\x00binary"))
check("...and saving it is refused", r.status_code == 400, (r.status_code, r.text[:200]))
big = b"x" * (256 * 1024 + 10)
open(path_of("Users/alice/big.txt"), "wb").write(big)
d = ALICE.get("/api/workspace/file", params={"path": "Users/alice/big.txt"}).json()
check("a file above the limit is not editable", d.get("editable") is False, d.get("editable"))
r = save(ALICE, rel, "y" * (256 * 1024 + 1), sha(new.encode()))
check("a text above the limit is refused (413)", r.status_code == 413, (r.status_code, r.text[:200]))
outside = os.path.join(TMP, "outside.txt")
open(outside, "w").write("keep")
os.symlink(outside, path_of("Users/alice/link.txt"))
r = save(ALICE, "Users/alice/link.txt", "changed", sha(b"keep"))
check("a link is refused", r.status_code in (400, 403, 404), (r.status_code, r.text[:200]))
check("...and its target is unchanged", open(outside).read() == "keep")
r = save(ALICE, "Users/alice/missing.py", "x", sha(b""))
check("a missing file is 404", r.status_code == 404, (r.status_code, r.text[:200]))

print("whose files")
open(path_of("Users/admin/mine.sql"), "w").write("SELECT 1;\n")
r = save(ALICE, "Users/admin/mine.sql", "DROP TABLE x;", sha(b"SELECT 1;\n"))
check("another user's folder is refused (403)", r.status_code == 403 and open(path_of("Users/admin/mine.sql")).read() == "SELECT 1;\n", (r.status_code, r.text[:200]))
r = save(ALICE, "Users/alice/../admin/mine.sql", "DROP TABLE x;", sha(b"SELECT 1;\n"))
check("...also through ..", r.status_code in (400, 403) and open(path_of("Users/admin/mine.sql")).read() == "SELECT 1;\n", (r.status_code, r.text[:200]))
open(path_of("Shared/notes.md"), "w").write("# Notes\n")
r = save(ALICE, "Shared/notes.md", "# Notes\n\nmore\n", sha(b"# Notes\n"))
check("Shared is writable", r.status_code == 200 and open(path_of("Shared/notes.md")).read() == "# Notes\n\nmore\n", (r.status_code, r.text[:200]))
r = save(ADMIN, "Users/alice/report.sql", "SELECT 2;\n", sha(open(path_of("Users/alice/report.sql"), "rb").read()))
check("an admin may edit any file", r.status_code == 200, (r.status_code, r.text[:200]))
r = TestClient(app_module.app, client=("203.0.113.7", 50000)).put("/api/workspace/file", json={"path": rel, "content": "x", "base_sha256": ""})
check("without a session: 401", r.status_code == 401, r.status_code)

print("a Markdown file created with content")
def create(cl, d, name, content, typ="file"):
    return cl.post("/api/workspace/item", json={"target_dir": d, "name": name, "type": typ, "content": content})
md = "# Answer\n\n**bold** é <b>x</b>\n"
r = create(ALICE, "Users/alice", "answer.md", md)
check("a .md file is created with its content", r.status_code == 200 and open(path_of("Users/alice/answer.md"), encoding="utf-8").read() == md, (r.status_code, r.text[:200]))
check("...and is editable", r.status_code == 200 and ALICE.get("/api/workspace/file", params={"path": "Users/alice/answer.md"}).json().get("editable") is True)
r = create(ALICE, "Users/alice", "answer.md", "other")
check("an existing name is refused", r.status_code == 400 and "exists" in r.text and open(path_of("Users/alice/answer.md"), encoding="utf-8").read() == md, (r.status_code, r.text[:200]))
r = create(ALICE, "Users/alice", "big.md", "y" * (256 * 1024 + 1))
check("content above the limit is refused (413)", r.status_code == 413 and not os.path.exists(path_of("Users/alice/big.md")), (r.status_code, r.text[:200]))
for typ, name in (("notebook", "n2"), ("folder", "f2"), ("python", "p2"), ("sql", "s2"), ("file", "plain.txt"), ("file", "noext")):
    r = create(ALICE, "Users/alice", name, "x", typ)
    check(f"content for a {typ} '{name}' is refused", r.status_code == 400, (r.status_code, r.text[:200]))
r = create(ALICE, "Users/admin", "mine.md", "x")
check("another user's folder is refused (403)", r.status_code == 403 and not os.path.exists(path_of("Users/admin/mine.md")), (r.status_code, r.text[:200]))
target = os.path.join(TMP, "target.md")
open(target, "w").write("keep")
os.symlink(target, path_of("Users/alice/linked.md"))
r = create(ALICE, "Users/alice", "linked.md", "changed")
check("a link at the name is not followed", r.status_code == 400 and open(target).read() == "keep", (r.status_code, r.text[:200]))
dangling = os.path.join(TMP, "not_yet.md")
os.symlink(dangling, path_of("Users/alice/dangling.md"))
r = create(ALICE, "Users/alice", "dangling.md", "changed")
check("...nor a link to a file that does not exist yet", r.status_code == 400 and not os.path.exists(dangling), (r.status_code, r.text[:200]))
r = create(ALICE, "Users/alice", "empty.md", "")
check("empty content still makes an empty file", r.status_code == 200 and open(path_of("Users/alice/empty.md")).read() == "", (r.status_code, r.text[:200]))

print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
sys.exit(1 if FAIL else 0)
