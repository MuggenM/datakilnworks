#!/usr/bin/env python3
"""
Notebooks of non-admins run in the notebook sandbox and keep their features through checked studio routes
(design docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md).

Run: scratch/sandbox_pair.sh scratch/test_sandbox_doors.py   (a throwaway studio + sandbox pair, throwaway warehouse)

Sections:
  routing     only admins run locally; power users and plain users in the sandbox; approvers cannot run; a role change
              moves the kernel; no fallback when the sandbox is down; GOVERNANCE_NOTEBOOK_EXECUTION=sandbox keeps its old meaning
"""

import datetime
import os
import subprocess
import sys
import time

WAREHOUSE = os.environ.get("WAREHOUSE_DIR", "/workspace/warehouse")
NOTEBOOKS = os.environ.get("NOTEBOOKS_DIR", "/workspace/notebooks")
if not os.path.exists(os.path.join(WAREHOUSE, ".throwaway")):
    sys.exit("Refusing to run: WAREHOUSE_DIR is not a throwaway warehouse (missing .throwaway marker).")
os.environ["WAREHOUSE_DIR"], os.environ["NOTEBOOKS_DIR"] = WAREHOUSE, NOTEBOOKS
os.environ["INIT_ADMIN_USERNAME"] = "admin"     # precomputed hash for "adminpassword123"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
os.environ["INIT_ADMIN_DISPLAY_NAME"] = "System Administrator"
for var in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_NOTEBOOK_EXECUTION", "JWT_SECRET_KEY", "COMPUTE_TOKEN", "GOVERNANCE_ENFORCEMENT"):
    os.environ.pop(var, None)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import httpx
import nbformat
import pyarrow as pa
from deltalake import write_deltalake
from nbformat.v4 import new_code_cell, new_notebook

from web import auth, sandbox_client

auth.create_user("lead_engineer", "powerpassword123", "Lead Data Engineer", role="power_user")
auth.create_user("analyst_bob", "userpassword123", "Bob the Analyst", role="user")
auth.create_user("admin2", "adminpassword456", "Second Admin", role="admin")
auth.create_user("approver", "approverpassword1", "Approver", role="release_approver")
with auth.get_db_connection() as _c:
    _c.execute("UPDATE users SET must_change_password = 0")

BASE = "http://127.0.0.1:8000"
FAILURES = []
RAW = ["ada@example.com", "bob@corp.io", "cy@example.com"]
ONLY = set(filter(None, os.environ.get("ONLY", "").split(",")))


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:800]}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def cookie_for(username):
    user = auth.get_user_by_username(username)
    return {auth.COOKIE_NAME: auth.create_access_token(user, expires_delta=datetime.timedelta(hours=2))}


def notebook(rel):
    path = os.path.join(NOTEBOOKS, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    nbformat.write(new_notebook(cells=[new_code_cell("pass")]), path)
    return rel


class Client:
    def __init__(self, username):
        self.username, self.cookies = username, cookie_for(username)
        self.nb = notebook(f"Users/{username}/doors.ipynb")
        self.http = httpx.Client(base_url=BASE, cookies=self.cookies, timeout=300)

    def run(self, code, nb=None):
        """Runs `code` as the only cell; returns (text of all outputs, raw response)."""
        r = self.http.post("/api/workspace/notebook/cell/run", json={"path": nb or self.nb, "cell_index": 1, "source": code})
        if r.status_code != 200:
            return f"HTTP {r.status_code}: {r.text}", r
        cell = r.json()["cell"]
        return "\n".join((o.get("text") or "") + " " + (o.get("ename") or "") + " " + (o.get("evalue") or "") + " "
                         + " ".join(o.get("traceback") or []) for o in cell["outputs"]), r

    def access(self):
        return self.http.get("/api/notebooks/access").json()


WH_CHECK = "import os\nprint('WH', os.path.isdir('/workspace/warehouse/hr'), 'UID', os.getuid())"


def seed():
    write_deltalake(os.path.join(WAREHOUSE, "hr", "employees"),
                    pa.table({"id": [1, 2, 3], "name": ["Ada", "Bob", "Cy"], "email": RAW, "dept": ["eng", "eng", "ops"]}),
                    mode="overwrite")


def start_studio():
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"],
                            cwd=BASE_DIR, env=dict(os.environ), stdout=open("/tmp/studio.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(180):
        try:
            if httpx.get(BASE + "/readyz", timeout=2).status_code == 200:
                return proc
        except Exception:
            pass
        time.sleep(1)
    proc.kill()
    sys.exit("studio did not start:\n" + open("/tmp/studio.log").read()[-3000:])


def section(name):
    if ONLY and name not in ONLY:
        return False
    print(f"\n== {name}")
    return True


def test_routing(c):
    admin, lead, bob = c["admin"], c["lead"], c["bob"]
    out, _ = lead.run(WH_CHECK)
    check("power_user_sandboxed: a power user's code runs in the sandbox (no warehouse)",
          "WH False" in out and lead.access().get("sandboxed") is True and lead.access().get("route") == "sandbox", (out, lead.access()))
    out, _ = bob.run(WH_CHECK)
    check("plain_user_sandboxed: a plain user (no policy) runs in the sandbox", "WH False" in out and bob.access().get("sandboxed") is True,
          (out, bob.access()))
    out, _ = admin.run(WH_CHECK)
    check("admin_local: admin's code runs locally (sees the warehouse)", "WH True" in out and admin.access().get("route") == "local",
          (out, admin.access()))
    appr = Client("approver")
    acc = appr.http.get("/api/notebooks/access")
    out, r = appr.run("print(1)")
    check("approver_refused: a release approver cannot run notebook code", r.status_code in (403,) and
          (acc.status_code != 200 or acc.json().get("execution_allowed") is False), (r.status_code, out, acc.text[:200]))

    admin2 = Client("admin2")
    out, _ = admin2.run(WH_CHECK)
    check("(role change) admin2 starts locally", "WH True" in out, out)
    a2 = auth.get_user_by_username("admin2")
    auth.update_user(a2["id"], role="power_user")
    out, _ = admin2.run("print('after')")
    check("role_change_moves_kernel: the next cell says the kernel moved", "KernelMoved" in out and "sandbox" in out, out)
    out, _ = admin2.run(WH_CHECK)
    check("role_change_moves_kernel: the cell after that runs in the sandbox", "WH False" in out, out)
    auth.update_user(a2["id"], role="admin")
    out, _ = admin2.run("print('back')")
    check("role_change_moves_kernel: back to admin moves it out of the sandbox", "KernelMoved" in out and "studio" in out, out)
    out, _ = admin2.run(WH_CHECK)
    check("role_change_moves_kernel: ...and it runs locally again", "WH True" in out, out)

    from web import notebook_access
    lead_user = auth.get_user_by_username("lead_engineer")
    admin_user = auth.get_user_by_username("admin")
    check("default mode is admin_local", notebook_access.execution_mode() == "admin_local", notebook_access.execution_mode())
    os.environ["GOVERNANCE_NOTEBOOK_EXECUTION"] = "sandbox"
    check("mode_sandbox_old_meaning: GOVERNANCE_NOTEBOOK_EXECUTION=sandbox runs a policy-free power user locally",
          notebook_access.execution_route(lead_user) == "local", notebook_access.execution_route(lead_user))
    os.environ.pop("GOVERNANCE_NOTEBOOK_EXECUTION")
    saved = os.environ.get("SANDBOX_URL")
    os.environ["SANDBOX_URL"] = "http://127.0.0.1:9"
    sandbox_client._health.update(at=0.0, ok=False)
    check("sandbox_down_fails_closed: no route for a power user when the sandbox is down",
          notebook_access.execution_route(lead_user) is None, notebook_access.execution_route(lead_user))
    check("sandbox_down_fails_closed: the message names the notebook-sandbox service",
          "notebook-sandbox" in notebook_access.execution_denied_message(), notebook_access.execution_denied_message())
    check("sandbox_down: admin still runs locally", notebook_access.execution_route(admin_user) == "local")
    os.environ["SANDBOX_URL"] = saved or "http://notebook-sandbox:8000"
    sandbox_client._health.update(at=0.0, ok=False)


def main():
    seed()
    studio = start_studio()
    try:
        c = {"admin": Client("admin"), "lead": Client("lead_engineer"), "bob": Client("analyst_bob")}
        check("the sandbox worker is reachable", sandbox_client.available())
        if section("routing"):
            test_routing(c)
    finally:
        studio.kill()
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED:")
        for f in FAILURES:
            print("  -", f)
        sys.exit(1)
    print("\nAll sandbox door checks passed.")


if __name__ == "__main__":
    main()
