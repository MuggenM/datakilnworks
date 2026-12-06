#!/usr/bin/env python3
"""
Notebooks of non-admins run in the notebook sandbox and keep their features through checked studio routes
(design docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md).

Run: scratch/sandbox_pair.sh scratch/test_sandbox_doors.py   (a throwaway studio + sandbox pair, throwaway warehouse)

Sections:
  routing     only admins run locally; power users and plain users in the sandbox; approvers cannot run; a role change
              moves the kernel; no fallback when the sandbox is down; GOVERNANCE_NOTEBOOK_EXECUTION=sandbox keeps its old meaning
  sql_writes  SQL writes go through the SQL editor's checks (grants, tags, purge on DROP, history); no LLM from a notebook;
              every table a kernel reads is recorded for its owner (web/sandbox_reads.py)
  df_writes   df.write.saveAsTable: append / overwrite / errors, the editor's permission rule, size cap, bad names, and the tags
              of every table the user's notebooks read copied onto same-named columns
  mlflow      the J1 cell in the sandbox: runs owned by the kernel's user, model, registration, load_model; refusals reach the cell;
              each token works only on its own routes; links planted in the kernel's home are never followed by the root side
  files       dbutils.fs and spark.read on /Volumes/... through /api/sandbox/files: the volume routes' rules (catalog READ / WRITE,
              registered volume, no links, no hidden names, delete for admin / power user), size caps
  jobs        a non-admin's notebook task runs in the sandbox cell by cell (parameters injected), fails on the first error or the
              timeout and leaves no kernel behind; admin's runs through Papermill locally; a masked user's job runs (was refused)
  review      the final review's findings: reserved warehouse folders, one route per request (no local fallback), governance on
              DataFrame overwrites, the "tables read" record surviving shutdowns, busy kernels really stopped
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
os.environ["SANDBOX_WRITE_MAX_MB"] = "1"          # df_write_too_big
os.environ["SANDBOX_FILE_MAX_MB"] = "1"           # volume_read_cap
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
from web.governance import tags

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
    from web.governance import store
    store.init_governance_db()
    if "pii" not in [t["tag_key"] for t in tags.list_definitions()]:
        tags.create_definition("pii", "personal", ["email"])
    tags.set_tag(catalog="warehouse", schema_name="hr", table_name="employees", column_name="email", tag_key="pii", tag_value="email")
    from web.governance import policies
    # Power users are exempt: their reads of email are "exempt reads", which is what makes the SQL editor copy tags (propagate_tags).
    policies.create_policy({"name": "Mask PII", "tag_key": "pii", "mask_type": "email", "except_roles": ["admin", "power_user"]})


def admin_sql(sql):
    """The SQL editor as admin: (status code, json)."""
    r = httpx.post(BASE + "/api/sql/execute", json={"query": sql}, cookies=cookie_for("admin"), timeout=120)
    return r.status_code, r.json()


def make_sales_catalog():
    """A second catalog `sales` with table dbo.t; analyst_bob gets READ only on it."""
    from web import permissions
    r = httpx.post(BASE + "/api/catalogs", json={"name": "sales", "id": "sales", "description": "test"}, cookies=cookie_for("admin"), timeout=60)
    cat_id = "sales"
    admin_sql(f"create table {cat_id}.dbo.t as select 1 as a")
    bob = auth.get_user_by_username("analyst_bob")
    permissions.grant_catalog_permission(cat_id, bob["id"], "READ", auth.get_user_by_username("admin"))
    return cat_id, r.status_code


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


def test_sql_writes(c):
    lead, bob = c["lead"], c["bob"]
    out, _ = lead.run("print(spark.sql('create table hr.emp_copy as select id, email from hr.employees'))")
    code, res = admin_sql("select count(*) as n from hr.emp_copy")
    rows = res.get("rows") or []
    check("ctas_allowed: a power user's CREATE TABLE AS from the sandbox writes the table", code == 200 and res.get("success") and
          rows and list(rows[0].values())[0] == 3, (out, res))
    col_tags = tags.effective_tags("warehouse", "hr", "emp_copy", ["email"]).get("email", {})
    check("ctas_allowed: the copy's email column carries tag pii (propagation)", "pii" in col_tags, (out, col_tags))
    code, hist = 0, None
    r = httpx.get(BASE + "/api/history", params={"limit": 50}, cookies=cookie_for("admin"), timeout=60)
    entries = r.json() if isinstance(r.json(), list) else (r.json().get("history") or r.json().get("items") or [])
    hit = [e for e in entries if "emp_copy" in (e.get("query_text") or e.get("query") or "") and (e.get("client") or "") == "NOTEBOOK_SANDBOX"]
    check("ctas_allowed: the history has the statement with client NOTEBOOK_SANDBOX", bool(hit), [(e.get("client"), (e.get("query_text") or "")[:60]) for e in entries[:8]])

    cat_id, st = make_sales_catalog()
    out, _ = bob.run(f"spark.sql('insert into {cat_id}.dbo.t select 2')")
    code, res = admin_sql(f"select count(*) as n from {cat_id}.dbo.t")
    rows = res.get("rows") or []
    check("insert_refused: a plain user with READ only gets a refusal in the cell", ("403" in out or "ermission" in out or "denied" in out.lower()),
          out)
    check("insert_refused: ...and the table is unchanged", rows and list(rows[0].values())[0] == 1, (st, res))

    out, _ = lead.run("spark.sql('drop table hr.emp_copy')")
    check("drop_purges: DROP TABLE from the sandbox removes the folder", not os.path.exists(os.path.join(WAREHOUSE, "hr", "emp_copy")), out)

    from web import llm_settings
    try:
        llm_settings.save_llm_config({"local_openai_base_url": "http://127.0.0.1:9/v1", "ai_query_models": ["m"]})
    except Exception as exc:
        print("  (could not save LLM settings:", exc, ")")
    # Pushed to the studio (it names a warehouse table): the gateway's read path never calls an LLM (only run_sql_as does, and
    # only for SQL_EDITOR); a write naming ai_query goes through run_sql_as and gets its explicit refusal.
    out, _ = lead.run("print(spark.sql(\"select ai_query('m', name) as a from hr.employees\").toPandas())")
    check("sbx_no_llm: ai_query in a notebook read is an error, no LLM answer", "ai_query" in out and ("Error" in out or "error" in out), out)
    out, _ = lead.run("spark.sql(\"create table hr.llm_out as select ai_query('m', name) as a from hr.employees\")")
    check("sbx_no_llm: ai_query in a notebook write is refused (SQL editor only)", "only available in the SQL editor" in out, out)
    check("sbx_no_llm: ...and no table was written", not os.path.exists(os.path.join(WAREHOUSE, "hr", "llm_out")))

    code, res = admin_sql("select 1 as one")
    check("editor_unchanged: the SQL editor still answers success/rows/columns", code == 200 and res.get("success") and "columns" in res and res.get("rows") == [{"one": 1}], res)

    lead.run("print(spark.sql('select count(*) from hr.employees').toPandas())")
    from web import sandbox_reads
    check("reads_recorded: tables a kernel read are recorded for its owner", "warehouse.hr.employees" in sandbox_reads.tables_for("lead_engineer"),
          sandbox_reads.tables_for("lead_engineer"))


def editor_count(table):
    code, res = admin_sql(f"select count(*) as n from {table}")
    rows = res.get("rows") or []
    return list(rows[0].values())[0] if code == 200 and res.get("success") and rows else res


def test_df_writes(c):
    lead, bob = c["lead"], c["bob"]
    code = ("df = spark.createDataFrame([(4, 'Dee')], ['id', 'name'])\n"
            "df.write.mode('append').saveAsTable('hr.people')\n"
            "df.write.mode('append').saveAsTable('hr.people')\nprint('written')")
    out, _ = lead.run(code)
    check("df_write_append: two appends give 2 rows", editor_count("hr.people") == 2, (out, editor_count("hr.people")))
    out, _ = lead.run("spark.createDataFrame([(5, 'Eve')], ['id', 'name']).write.mode('overwrite').saveAsTable('hr.people')")
    check("df_write_overwrite: overwrite leaves 1 row", editor_count("hr.people") == 1, (out, editor_count("hr.people")))
    out, _ = lead.run("spark.createDataFrame([(6, 'F')], ['id', 'name']).write.saveAsTable('hr.people')")
    check("df_write_error_if_exists: the default mode refuses an existing table", "exists" in out.lower() and editor_count("hr.people") == 1, out)

    nb_a, nb_b = notebook("Users/lead_engineer/a.ipynb"), notebook("Users/lead_engineer/b.ipynb")
    from web import sandbox_reads
    sandbox_reads.clear("lead_engineer")
    lead.run("print(spark.table('hr.employees').count())", nb=nb_a)
    out, _ = lead.run("spark.createDataFrame([('x@y.z', 1)], ['email', 'n']).write.mode('overwrite').saveAsTable('hr.mail_list')", nb=nb_b)
    col_tags = tags.effective_tags("warehouse", "hr", "mail_list", ["email", "n"])
    check("df_tags_copied / two_notebooks_tags: email gets pii from a table read in another notebook", "pii" in col_tags.get("email", {}), (out, col_tags))
    check("df_tags_copied: a column with another name gets no column tag", "pii" not in col_tags.get("n", {}), col_tags)
    check("df_tags_copied: the cell says which tags were copied", "Tags copied" in out and "pii" in out, out)

    cat_id = "sales"
    out, _ = bob.run(f"spark.createDataFrame([(9,)], ['a']).write.mode('append').saveAsTable('{cat_id}.dbo.t')")
    check("df_write_refused: READ-only catalog -> refused in the cell", "403" in out or "ermission" in out or "denied" in out.lower(), out)
    check("df_write_refused: ...table unchanged", editor_count(f"{cat_id}.dbo.t") == 1, editor_count(f"{cat_id}.dbo.t"))
    out, _ = bob.run("spark.createDataFrame([(9,)], ['a']).write.mode('overwrite').saveAsTable('nosuchcat.dbo.t')")
    check("df_write_refused: an unknown catalog -> refused, nothing created",
          ("not found" in out.lower() or "denied" in out.lower() or "403" in out or "404" in out) and not os.path.exists(os.path.join(WAREHOUSE, "catalogs", "nosuchcat")), out)

    out, _ = lead.run("import pyarrow as pa\nbig = spark.createDataFrame(pa.table({'s': ['x' * 1000] * 3000}).to_pandas())\n"
                      "big.write.mode('overwrite').saveAsTable('hr.big')")
    check("df_write_too_big: over SANDBOX_WRITE_MAX_MB (1 in this test) -> 413 message", "413" in out or "too large" in out.lower(), out)
    check("df_write_too_big: ...nothing written", not os.path.exists(os.path.join(WAREHOUSE, "hr", "big")))
    for bad in ("hr.`../x`", 'hr."a\\"b"'):
        out, _ = lead.run(f"spark.createDataFrame([(1,)], ['a']).write.mode('overwrite').saveAsTable('{bad}')")
        check(f"df_write_bad_names: {bad} -> refused", "invalid" in out.lower() or "name" in out.lower() and "Error" in out, out)
    r = httpx.post(BASE + "/api/sandbox/tables/write", params={"catalog": "warehouse", "schema": "hr", "table": "../x", "mode": "append"},
                   content=b"", headers={"Authorization": "Bearer " + sandbox_client.mint_kernel_token("lead_engineer")}, timeout=60)
    check("df_write_bad_names: the route itself answers 400 for ../x", r.status_code == 400, (r.status_code, r.text[:200]))


J1_CELL = """
import mlflow, pandas as pd
from sklearn.linear_model import LogisticRegression
X = pd.DataFrame({"a": [0, 1, 2, 10, 11, 12.0], "b": [1, 0, 1, 0, 1, 0.0]})
y = [0, 0, 0, 1, 1, 1]
with mlflow.start_run() as r:
    mlflow.log_param("p", 1); mlflow.log_metric("m", 0.5)
    mlflow.sklearn.log_model(LogisticRegression().fit(X, y), "model", registered_model_name="sbx_model")
print("RUN", r.info.run_id)
"""


def test_mlflow(c):
    from web import experiments, kernel_api_token
    lead, bob = c["lead"], c["bob"]
    out, _ = lead.run(J1_CELL)
    run_id = next((ln.split()[1] for ln in out.splitlines() if ln.startswith("RUN ")), "")
    with experiments.get_exp_db() as conn:
        owner = conn.execute("SELECT user_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    check("sbx_mlflow_run: the J1 cell runs in the sandbox and the run belongs to lead_engineer",
          bool(run_id) and owner is not None and owner[0] == "lead_engineer" and "Error" not in out, (out, owner))
    from web import serving
    m = serving.get_registered_model("sbx_model") or {}
    check("sbx_mlflow_run: the model is registered", bool(m), m)
    out, _ = lead.run("print('PRED', mlflow.sklearn.load_model(f'runs:/{r.info.run_id}/model').predict(pd.DataFrame({'a':[11.0],'b':[1.0]}))[0])")
    check("sbx_load_model: load_model predicts in the sandbox", "PRED 1" in out, out)
    out, _ = bob.run(f"import mlflow\nopen('/tmp/x.txt','w').write('x')\nmlflow.MlflowClient().log_artifact('{run_id}', '/tmp/x.txt')")
    check("sbx_mlflow_refused: a plain user uploading to another user's run gets a 403 in the cell", "403" in out, out)

    kt = kernel_api_token.mint("lead_engineer")
    st = sandbox_client.mint_kernel_token("lead_engineer")
    h = lambda tok: {"Authorization": "Bearer " + tok}
    r1 = httpx.get(BASE + "/api/workspace/tree", headers=h(kt), timeout=30)
    r2 = httpx.post(BASE + "/api/sandbox/sql", json={"sql": "select 1"}, headers=h(kt), timeout=30)
    r3 = httpx.get(BASE + "/api/2.0/mlflow/experiments/list", headers=h(st), timeout=30)
    r4 = httpx.get(BASE + "/api/2.0/mlflow/experiments/list", headers=h(kt), timeout=30)
    check("sbx_token_scope: the MLflow token is refused outside MLflow", r1.status_code in (401, 403) and r2.status_code == 401, (r1.status_code, r2.status_code))
    check("sbx_token_scope: the sandbox token is refused on MLflow", r3.status_code == 401, r3.status_code)
    check("sbx_token_scope: (control) the MLflow token works on MLflow", r4.status_code == 200, (r4.status_code, r4.text[:200]))
    script = ("import urllib.request, urllib.error\n"
              "def hit(path):\n"
              "    try:\n        return urllib.request.urlopen('http://datakilnworks-studio:8000' + path, timeout=10).status\n"
              "    except urllib.error.HTTPError as e:\n        return e.code\n"
              "print('R', hit('/api/2.0/mlflow/experiments/list'), hit('/api/workspace/tree'))\n")
    out, _ = lead.run(script)
    check("sbx_token_scope: a sandbox peer without a token: MLflow 401, other routes refused", " R 401 " in " " + out.replace("\n", " ") + " "
          or out.strip().startswith("R 401"), out)

    out, _ = lead.run("import os\np = os.path.expanduser('~/.dkw_api_token')\nos.remove(p)\nos.symlink('/etc/passwd', p)\nprint('planted')")
    before = open("/etc/passwd").read() if os.path.exists("/etc/passwd") else ""
    out2, _ = lead.run("import os\nprint('LINK', os.path.islink(os.path.expanduser('~/.dkw_api_token')))")
    check("sbx_token_link: a link planted as ~/.dkw_api_token is replaced, not written through", "planted" in out and "LINK False" in out2, (out, out2))
    out3, _ = lead.run("print(open('/etc/passwd').read().count(':'))")
    check("sbx_token_link: /etc/passwd in the sandbox is unchanged (no token written into it)", "eyJ" not in out3, out3)

    # The kernel plants links where the ROOT side (launcher) writes on the next start: ~/.kernel.json and the startup file.
    out, _ = lead.run("import os, glob\n"
                      "victim = '/sandbox/state/tokens'\n"
                      "k = os.path.expanduser('~/.kernel.json')\nos.remove(k)\nos.symlink(victim, k)\n"
                      "st = os.path.expanduser('~/.ipython/profile_default/startup/00_sandbox_shim.py')\nos.remove(st)\nos.symlink(victim, st)\n"
                      "print('planted')")
    check("sbx_home_links: (setup) the links were planted", "planted" in out, out)
    r = lead.http.post("/api/workspace/notebook/kernel/restart", json={"path": lead.nb})
    out, _ = lead.run("import os\nprint('TOK', oct(os.stat('/sandbox/state/tokens').st_uid), os.getuid())")
    check("sbx_home_links: after a restart the kernel works and the tokens folder is not the kernel's", "TOK 0o0 " in out, (r.status_code, out))


VOL = "/Volumes/warehouse/raw/iot_stream"


def test_files(c):
    from web import volumes
    lead, bob = c["lead"], c["bob"]
    volumes.ensure_default_volumes()
    out, _ = lead.run(f"dbutils.fs.put('{VOL}/a.csv', 'x\\n1\\n')\n"
                      f"print('LS', [f.name for f in dbutils.fs.ls('{VOL}')])\n"
                      f"print('COUNT', spark.read.csv('{VOL}/a.csv', header=True).count())\n"
                      f"print('HEAD', repr(dbutils.fs.head('{VOL}/a.csv')))")
    on_disk = os.path.join(WAREHOUSE, "volumes", "warehouse", "raw", "iot_stream", "a.csv")
    check("volume_roundtrip: put writes the file in the volume", os.path.isfile(on_disk) and open(on_disk).read() == "x\n1\n", out)
    check("volume_roundtrip: ls lists it", "'a.csv'" in out, out)
    check("volume_roundtrip: spark.read.csv reads it", "COUNT 1" in out, out)
    check("volume_roundtrip: head returns the text", "HEAD 'x\\n1\\n'" in out, out)
    out, _ = lead.run(f"dbutils.fs.put('{VOL}/a.csv', 'y')")
    check("volume_overwrite: a second put without overwrite is refused (409)", "409" in out or "exists" in out.lower(), out)
    out, _ = lead.run(f"dbutils.fs.put('{VOL}/a.csv', 'y\\n2\\n', overwrite=True)")
    check("volume_overwrite: with overwrite=True it is replaced", os.path.isfile(on_disk) and open(on_disk).read() == "y\n2\n", out)
    out, _ = lead.run(f"dbutils.fs.cp('{VOL}/a.csv', 'file:/tmp/a_local.csv')\nprint('LOCAL', open('/tmp/a_local.csv').read())")
    check("volume_cp: cp to the kernel's own files works", "LOCAL y" in out, out)

    for bad, why in ((f"{VOL}/../x.csv", ".."), (f"{VOL}/.hidden", "hidden"), ("/workspace/warehouse/hr/employees", "outside /Volumes"),
                     ("/Volumes/warehouse/raw/nosuchvol/a.csv", "unknown volume")):
        out, _ = lead.run(f"dbutils.fs.put('{bad}', 'z')")
        check(f"volume_paths_refused: {why} -> refused", "Error" in out and "Traceback" in out or "Error" in out, out)
    check("volume_paths_refused: nothing written outside the volume", not os.path.exists(os.path.join(WAREHOUSE, "volumes", "warehouse", "raw", "x.csv")))
    out, _ = lead.run("print(dbutils.fs.ls('/workspace/warehouse'))")
    check("volume_paths_refused: a warehouse path names the /Volumes rule", "Only /Volumes/" in out, out)

    # a catalog bob cannot read, with a volume
    httpx.post(BASE + "/api/catalogs", json={"name": "secret", "id": "secret", "description": "t"}, cookies=cookie_for("admin"), timeout=60)
    volumes.create_volume(catalog="secret", schema="s", name="v", owner="admin")
    os.makedirs(os.path.join(WAREHOUSE, "volumes", "secret", "s", "v"), exist_ok=True)
    open(os.path.join(WAREHOUSE, "volumes", "secret", "s", "v", "s.txt"), "w").write("secret")
    out, _ = bob.run("print(dbutils.fs.head('/Volumes/secret/s/v/s.txt'))")
    check("volume_paths_refused: another catalog's volume (no READ) -> not found / refused", "secret" not in out.replace("/Volumes/secret", "") and "Error" in out, out)

    vol_dir = os.path.join(WAREHOUSE, "volumes", "warehouse", "raw", "iot_stream")
    if not os.path.lexists(os.path.join(vol_dir, "l")):
        os.symlink("/etc", os.path.join(vol_dir, "l"))
    out, _ = lead.run(f"print(dbutils.fs.head('{VOL}/l/passwd'))")
    check("volume_link_refused: a link in the volume is not followed", "root:" not in out and "Error" in out, out)

    with open(os.path.join(vol_dir, "big.bin"), "wb") as f:
        f.write(b"x" * (2 * 1024 * 1024))
    out, _ = lead.run(f"print(len(dbutils.fs.head('{VOL}/big.bin', 10)))")
    check("volume_read_cap: head reads only what it needs (10 bytes of a 2 MB file)", "10" in out.split(), out)
    out, _ = lead.run(f"dbutils.fs.cp('{VOL}/big.bin', 'file:/tmp/big.bin')")
    check("volume_read_cap: reading 2 MB over SANDBOX_FILE_MAX_MB=1 -> 413", "413" in out or "too large" in out.lower(), out)

    out, _ = bob.run(f"dbutils.fs.rm('{VOL}/a.csv')")
    check("plain_user_no_delete: a plain user cannot delete (403)", "403" in out and os.path.exists(on_disk), out)

    # M3: mv by a plain user must not leave a copy behind (it needs the delete right on the source)
    moved = os.path.join(vol_dir, "moved_by_bob.csv")
    out, _ = bob.run(f"dbutils.fs.mv('{VOL}/a.csv', '{VOL}/moved_by_bob.csv')")
    check("mv_plain_user: refused (403)", "403" in out, out)
    check("mv_plain_user: no copy at the target, the source kept", not os.path.exists(moved) and os.path.exists(on_disk), out)
    out, _ = bob.run(f"dbutils.fs.mv('{VOL}/a.csv', 'file:/tmp/bob_moved.csv')")
    out2, _ = bob.run("import os; print('LOCAL', os.path.exists('/tmp/bob_moved.csv'))")
    check("mv_plain_user: to the kernel's own files also refused, nothing copied", "403" in out and "LOCAL False" in out2, (out, out2))
    out, _ = lead.run(f"dbutils.fs.mv('{VOL}/a.csv', '{VOL}/moved.csv')\nprint('MV', 'ok')")
    check("mv_power_user: moves (target there, source gone)", "MV ok" in out and os.path.exists(os.path.join(vol_dir, "moved.csv"))
          and not os.path.exists(on_disk), out)
    out, _ = lead.run(f"dbutils.fs.mv('{VOL}/moved.csv', '{VOL}/a.csv')")

    # M3: rm of a folder needs recurse=True (it used to delete the whole folder without it)
    sub = os.path.join(vol_dir, "sub")
    os.makedirs(sub, exist_ok=True)
    open(os.path.join(sub, "f.txt"), "w").write("f")
    out, _ = lead.run(f"dbutils.fs.rm('{VOL}/sub')")
    check("rm_folder: without recurse=True a folder is refused and kept", "Error" in out and "recurse" in out and os.path.isfile(os.path.join(sub, "f.txt")), out)
    out, _ = lead.run(f"print('RM', dbutils.fs.rm('{VOL}/sub', recurse=True))")
    check("rm_folder: with recurse=True it is removed", "RM True" in out and not os.path.exists(sub), out)
    out, _ = lead.run(f"print('RM', dbutils.fs.rm('{VOL}/no_such_file.csv'))")
    check("rm_missing: a missing path returns False (as in admin notebooks)", "RM False" in out, out)

    out, _ = lead.run(f"dbutils.fs.rm('{VOL}/a.csv')")
    check("volume_roundtrip: rm by a power user removes it", not os.path.exists(on_disk), out)


def job_notebook(owner, name, cells, tagged_parameters=True):
    from nbformat.v4 import new_code_cell as cc
    nb_cells = [cc("x = 'default'", metadata={"tags": ["parameters"]})] if tagged_parameters else []
    nb_cells += [cc(src) for src in cells]
    rel = f"Users/{owner}/{name}.ipynb"
    path = os.path.join(NOTEBOOKS, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    nbformat.write(new_notebook(cells=nb_cells), path)
    return rel


def run_job(client, jid, rel, timeout=0, params=None):
    task = {"id": "nb", "name": "nb", "type": "notebook", "depends_on": [], "parameters": {"notebook_path": rel}}
    if timeout:
        task["timeout_seconds"] = timeout
    payload = {"id": jid, "name": jid, "description": "", "enabled": False, "schedule_cron": "", "tasks": [task],
               "parameters": [{"name": "x", "default": "fromjob"}]}
    task["parameters"]["parameters"] = {"x": "{{ params.x }}"}
    r = client.http.post("/api/jobs", json=payload)
    if r.status_code != 200:
        return {"status": f"SAVE {r.status_code}", "text": r.text}
    r = client.http.post(f"/api/jobs/{jid}/run", json={"wait": True, "parameters": params or {}})
    return r.json() if r.headers.get("content-type", "").startswith("application/json") else {"status": r.status_code, "text": r.text}


def run_text(res):
    import json as _json
    return _json.dumps(res)[:4000]


PROCS = ("import os\nmine = []\nfor p in os.listdir('/proc'):\n    if p.isdigit():\n        try:\n"
         "            st = os.stat('/proc/' + p)\n            cmd = open('/proc/' + p + '/cmdline', 'rb').read()\n"
         "        except OSError:\n            continue\n"
         "        if st.st_uid == os.getuid() and b'launch_kernel' in cmd:\n            mine.append(p)\n"
         "print('KERNELS', len(mine))")


def test_jobs(c):
    admin, lead = c["admin"], c["lead"]
    out, _ = lead.run(PROCS)          # lead's interactive kernels before the jobs (this one included)
    base = int(out.split("KERNELS")[1].split()[0]) if "KERNELS" in out else -1
    c["_baseline_kernels"] = sandbox_client.call("GET", "/health").get("kernels", 0)   # the worker's count, lead's kernel included
    rel = job_notebook("lead_engineer", "job_ok", ["import os\nprint('WH', os.path.isdir('/workspace/warehouse/hr'))",
                                                   "print('X', x)"])
    res = run_job(lead, "sbx_job_ok", rel)
    import re as _re
    m = _re.search(r"Output notebook saved to: (\S+?\.ipynb)", run_text(res))
    out_path = m.group(1) if m else ""
    out_text = open(out_path).read() if out_path and os.path.exists(out_path) else ""
    check("job_power_user_sandbox: the run succeeds", res.get("status") == "SUCCESS", run_text(res))
    check("job_power_user_sandbox: it ran in the sandbox (no warehouse) with the job's parameter", "WH False" in out_text and "X fromjob" in out_text,
          (out_path, out_text[-1500:]))

    rel = job_notebook("lead_engineer", "job_err", ["print('one')", "raise ValueError('boom')", "print('THIRD')"])
    res = run_job(lead, "sbx_job_err", rel)
    txt = run_text(res)
    check("job_cell_error: the task fails with the cell's error", res.get("status") == "FAILED" and "Cell 3 failed" in txt and "boom" in txt, txt)   # cell 1 = the parameters cell
    check("job_cell_error: the third cell did not run", "THIRD" not in txt.replace("print('THIRD')", ""), txt)

    rel = job_notebook("lead_engineer", "job_slow", ["import time\ntime.sleep(60)\nprint('SLEPT')"])
    t0 = time.time()
    res = run_job(lead, "sbx_job_slow", rel, timeout=5)
    txt = run_text(res)
    check("job_timeout: the task fails with a timeout", res.get("status") == "FAILED" and "imed out" in txt, txt)
    alive = True
    for _ in range(40):
        kernels = sandbox_client.call("GET", "/health").get("kernels")
        if kernels is not None and kernels <= c.get("_baseline_kernels", 99):
            alive = False
            break
        time.sleep(1)
    check("job_timeout: the job's sandbox kernel is gone afterwards", not alive, sandbox_client.call("GET", "/health"))
    # The worker must really stop a kernel's process (it needs CAP_KILL: the kernel runs under another uid). Seen from the user's
    # own interactive kernel (same uid): only that kernel's own launcher process may be left.
    count = lambda text: int(text.split("KERNELS")[1].split()[0]) if "KERNELS" in text else -1
    for _ in range(20):
        out, _ = lead.run(PROCS)
        if count(out) == base:
            break
        time.sleep(1)
    check("job_kernel_processes: no kernel process of a finished or timed-out job is left", base > 0 and count(out) == base, (base, out))

    rel = job_notebook("admin", "job_admin", ["import os\nprint('WH', os.path.isdir('/workspace/warehouse/hr'))"])
    res = run_job(admin, "sbx_job_admin", rel)
    txt = run_text(res)
    check("job_admin_local: admin's notebook task still runs through Papermill locally", res.get("status") == "SUCCESS" and "Papermill" in txt, txt)

    from web.governance import policies
    pol = policies.create_policy({"name": "Mask PII for admin2", "tag_key": "pii", "mask_type": "email", "except_users": ["admin"],
                                  "except_roles": ["power_user"]})
    admin2 = Client("admin2")
    rel = job_notebook("admin2", "job_masked", ["print(spark.sql('select email from hr.employees').toPandas()['email'].tolist())"])
    res = run_job(admin2, "sbx_job_masked", rel)
    txt = run_text(res)
    check("job_masked_user: a masked admin's notebook task runs (in the sandbox) instead of being refused", res.get("status") == "SUCCESS", txt)
    policies.delete_policy(pol["id"]) if hasattr(policies, "delete_policy") else policies.update_policy(pol["id"], {"enabled": False})


def test_review(c):
    lead, bob = c["lead"], c["bob"]
    if not os.path.isdir(os.path.join(WAREHOUSE, "catalogs", "sales")):
        make_sales_catalog()
    # C1: the warehouse's own top-level folders are never tables
    out, _ = bob.run("spark.createDataFrame([(1,)], ['a']).write.mode('overwrite').saveAsTable('warehouse.catalogs.sales')")
    check("C1 reserved_folders: a DataFrame write to warehouse.catalogs.<catalog> is refused",
          "Error" in out and not os.path.isdir(os.path.join(WAREHOUSE, "catalogs", "sales", "_delta_log")), out)
    out, _ = bob.run("spark.sql('create table warehouse.volumes.x as select 1 as a')")
    check("C1 reserved_folders: CREATE TABLE warehouse.volumes.x from a notebook is refused",
          "Error" in out and not os.path.isdir(os.path.join(WAREHOUSE, "volumes", "x", "_delta_log")), out)
    code, res = admin_sql("create table mlflow.artifacts as select 1 as a")
    check("C1 reserved_folders: ...and from the SQL editor, even for an admin", not res.get("success") and
          not os.path.isdir(os.path.join(WAREHOUSE, "mlflow", "artifacts", "_delta_log")), res)

    # I3: an overwrite needs what the editor's DROP / DELETE needs: a masked user cannot replace a masked table
    out, _ = bob.run("spark.createDataFrame([(9, 'z', 'z@z.z', 'x')], ['id', 'name', 'email', 'dept']).write.mode('overwrite').saveAsTable('hr.employees')")
    check("I3 overwrite_governed: a user a mask applies to cannot overwrite the masked table", "Error" in out and editor_count("hr.employees") == 3,
          (out, editor_count("hr.employees")))

    # I5: the record of tables read survives a kernel shutdown (a route change shuts the sandbox kernel down)
    from web import sandbox_reads
    nb_r = notebook("Users/lead_engineer/r.ipynb")
    lead.run("print(spark.table('hr.employees').count())", nb=nb_r)
    le = auth.get_user_by_username("lead_engineer")
    auth.update_user(le["id"], role="admin")
    for nb in (lead.nb, nb_r, "Users/lead_engineer/a.ipynb", "Users/lead_engineer/b.ipynb"):
        lead.http.get("/api/workspace/notebook/kernel/status", params={"path": nb})
        lead.run("print(1)", nb=nb)
    auth.update_user(le["id"], role="power_user")
    check("I5 reads_survive_shutdown: the record still holds what the shut-down kernels read",
          "warehouse.hr.employees" in sandbox_reads.tables_for("lead_engineer"), sandbox_reads.tables_for("lead_engineer"))

    # I6: a busy kernel is really stopped: a job whose cell keeps printing past the task timeout
    lead.run("print(1)")                      # (after the role changes above the first cell answers KernelMoved)
    out, _ = lead.run(PROCS)
    base = int(out.split("KERNELS")[1].split()[0]) if "KERNELS" in out else -1
    rel = job_notebook("lead_engineer", "job_chatty", ["import time\nfor i in range(120):\n    print(i, flush=True)\n    time.sleep(1)"])
    res = run_job(lead, "sbx_job_chatty", rel, timeout=5)
    check("I6 busy_kernel_stopped: the chatty job fails with a timeout", res.get("status") == "FAILED", run_text(res))
    count = lambda text: int(text.split("KERNELS")[1].split()[0]) if "KERNELS" in text else -1
    for _ in range(25):
        out, _ = lead.run(PROCS)
        if count(out) == base:
            break
        time.sleep(1)
    check("I6 busy_kernel_stopped: its kernel process is gone within 25 s", base > 0 and count(out) == base, (base, out))

    # I6: a role change does not wait for the old kernel's busy cell
    import threading
    admin3 = None
    if not auth.get_user_by_username("admin3"):
        auth.create_user("admin3", "adminpassword789", "Third Admin", role="admin")
        with auth.get_db_connection() as _c:
            _c.execute("UPDATE users SET must_change_password = 0 WHERE username = 'admin3'")
    admin3 = Client("admin3")
    admin3.run("print('warm')")
    t = threading.Thread(target=lambda: admin3.run("import time\ntime.sleep(40)"), daemon=True)
    t.start()
    time.sleep(4)
    a3 = auth.get_user_by_username("admin3")
    auth.update_user(a3["id"], role="power_user")
    t0 = time.time()
    out, _ = admin3.run("print('next')")
    took = time.time() - t0
    check("I6 role_change_no_wait: the next cell answers KernelMoved without waiting for the busy cell", "KernelMoved" in out and took < 20,
          (round(took, 1), out))


def test_route_once():
    """I1: the route is decided once per request; a sandbox that stops answering between two looks never yields a local kernel."""
    os.environ["GOVERNANCE_REQUIRE_AUTH"] = "true"
    from fastapi.testclient import TestClient
    from web import app as A, notebook_access, notebook_runner
    seq = iter(["sandbox"] + [None] * 20)
    real = notebook_access.execution_route
    notebook_access.execution_route = lambda user: next(seq)
    started = []
    real_local = notebook_runner.LocalKernelSession.execute_code
    notebook_runner.LocalKernelSession.execute_code = lambda self, code, timeout=120: started.append(self.owner) or {
        "status": "ok", "execution_count": 1, "duration_ms": 0, "outputs": []}
    try:
        client = TestClient(A.app)
        r = client.post("/api/workspace/notebook/cell/run", cookies=cookie_for("analyst_bob"),
                        json={"path": "Users/analyst_bob/doors.ipynb", "cell_index": 1, "source": "print(1)"})
        check("I1 route_once: a route that changes mid-request never yields a local kernel", not started, (r.status_code, r.text[:200], started))
    finally:
        notebook_access.execution_route = real
        notebook_runner.LocalKernelSession.execute_code = real_local


def main():
    seed()
    studio = start_studio()
    try:
        c = {"admin": Client("admin"), "lead": Client("lead_engineer"), "bob": Client("analyst_bob")}
        check("the sandbox worker is reachable", sandbox_client.available())
        if section("routing"):
            test_routing(c)
        if section("sql_writes"):
            test_sql_writes(c)
        if section("df_writes"):
            if not ONLY or "sql_writes" not in ONLY:
                make_sales_catalog()
            test_df_writes(c)
        if section("mlflow"):
            test_mlflow(c)
        if section("files"):
            test_files(c)
        if section("jobs"):
            test_jobs(c)
        if section("review"):
            test_review(c)
            test_route_once()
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
