#!/usr/bin/env python3
"""dbt runs as an OS account of its own (web/dbt_launch.py): a model, which power users write, can read neither the studio's keys nor
its environment, and its SQL is never evaluated by the studio itself (view previews included); ordinary models still land in the
warehouse. Root, throwaway warehouse + project + key folder; needs DuckDB's delta extension once (network).
    ci/run_test.sh dbt_isolation"""
import os, shutil, stat, sys, tempfile
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TMP = tempfile.mkdtemp(prefix="dbtiso_")
os.chmod(TMP, 0o755)
WH, PROJ, KEYS, HOMES = (os.path.join(TMP, d) for d in ("warehouse", "dbt_project", "secrets", "homes"))
for d in (f"{WH}/dbo", f"{WH}/.metadata", KEYS, f"{PROJ}/models"): os.makedirs(d)
os.chmod(KEYS, 0o700)
open(f"{KEYS}/probe_key", "w").write("TOP-SECRET-KEY")
for f in ("dbt_project.yml", "profiles.yml"):
    txt = open(os.path.join(REPO, "dbt_project", f)).read().replace("/workspace/warehouse", WH)
    open(os.path.join(PROJ, f), "w").write(txt)
if os.path.isdir(os.path.join(REPO, "dbt_project", "macros")):
    shutil.copytree(os.path.join(REPO, "dbt_project", "macros"), os.path.join(PROJ, "macros"))
MODELS = {
    "ok_table": "{{ config(materialized='table') }}\nselect 1 as n",
    "env_leak": "{{ config(materialized='view') }}\nselect '{{ env_var(\"GIT_TOKEN\", \"none\") }}' as v",
    "key_leak": f"{{{{ config(materialized='table') }}}}\nselect content as v from read_text('{KEYS}/probe_key')",
}
for name, sql in MODELS.items(): open(f"{PROJ}/models/{name}.sql", "w").write(sql)
for base, dirs, files in os.walk(PROJ):
    for n in dirs: os.chmod(os.path.join(base, n), 0o755)
    for n in files: os.chmod(os.path.join(base, n), 0o644)
os.chmod(PROJ, 0o755)
os.environ.update(WAREHOUSE_DIR=WH, DBT_PROJECT_DIR=PROJ, DKW_SECRETS_DIR=KEYS, NOTEBOOK_KERNEL_HOME_ROOT=HOMES,
                  GIT_TOKEN="TOP-SECRET-TOKEN", DBT_CLOSED_BY_DEFAULT="false")
for v in ("DBT_ISOLATION", "NOTEBOOK_KERNEL_ISOLATION", "DKW_COMPUTE_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, REPO)
SECRETS = ("TOP-SECRET-KEY", "TOP-SECRET-TOKEN")
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def leaks(text): return any(s in (text or "") for s in SECRETS)
def tree_leaks(path):
    for base, _, files in os.walk(path):
        for f in files:
            try:
                if leaks(open(os.path.join(base, f), errors="replace").read()): return os.path.join(base, f)
            except OSError: pass
    return None

from web import kernel_isolation, dbt_launch, dbt_service
os.umask(0o002)
kernel_isolation.harden_permissions(WH)
print("extensions copied for isolated processes:", kernel_isolation.sync_duckdb_extensions())

print("dbt as its own account")
r = dbt_service.run_dbt_cli("run", select="ok_table", user="paula")
check("an ordinary table model runs", r.get("status") == "SUCCESS", r.get("output", "")[-600:])
check("...and lands in the warehouse as a Delta table", os.path.isdir(f"{WH}/dbt/ok_table/_delta_log"), os.listdir(WH))
if os.path.isdir(f"{WH}/dbt/ok_table"):
    st = os.stat(f"{WH}/dbt/ok_table")
    check("...owned by the dbt account and the data group", st.st_uid == dbt_launch.DBT_UID and st.st_gid == kernel_isolation.DATA_GID, (st.st_uid, st.st_gid))
check("dbt wrote its manifest into its own folder, not the project", os.path.exists(os.path.join(dbt_launch.target_dir(), "manifest.json"))
      and not os.path.exists(f"{PROJ}/target"), dbt_launch.target_dir())
names = [m.get("name") for m in dbt_service.list_dbt_models().get("models", [])]
check("the studio's model list reads that manifest", "ok_table" in names, names)

r = dbt_service.run_dbt_cli("run", select="key_leak", user="paula")
rows = []
if os.path.isdir(f"{WH}/dbt/key_leak/_delta_log"):
    from deltalake import DeltaTable
    rows = DeltaTable(f"{WH}/dbt/key_leak").to_pyarrow_table().to_pylist()
check("a model reading a key file gets nothing from it (fails, or reads no file)", r.get("status") != "SUCCESS" or rows == [], (r.get("status"), rows))
check("...and the key is in no output", not leaks(str(r)), str(r)[-400:])
check("...and in no file dbt wrote", tree_leaks(dbt_launch.home()) is None and tree_leaks(WH) is None, tree_leaks(dbt_launch.home()) or tree_leaks(WH))

r = dbt_service.run_dbt_cli("compile", select="env_leak", user="paula")
compiled = ""
for base, _, files in os.walk(os.path.join(dbt_launch.target_dir(), "compiled")):
    for f in files:
        if f == "env_leak.sql": compiled = open(os.path.join(base, f)).read()
check("env_var() of a studio variable compiles to its default", "'none'" in compiled and not leaks(compiled), compiled or r.get("output", "")[-400:])
check("...and the variable is in no output", not leaks(str(r)))

print("previews run as the dbt account")
import duckdb
con = duckdb.connect(f"{WH}/dbt_analytics.duckdb")
con.execute("CREATE SCHEMA IF NOT EXISTS dbt")
con.execute(f"CREATE OR REPLACE VIEW dbt.view_leak AS SELECT content AS v FROM read_text('{KEYS}/probe_key')")
con.close()
os.chown(f"{WH}/dbt_analytics.duckdb", -1, kernel_isolation.DATA_GID); os.chmod(f"{WH}/dbt_analytics.duckdb", 0o664)
p = dbt_service.preview_dbt_model_data("view_leak")
check("a preview of a view reading a key file shows nothing of it", not p.get("rows"), p)
check("...without the key", not leaks(str(p)), p)
p = dbt_service.preview_dbt_model_data("ok_table")
check("a preview of an ordinary model still works", not p.get("error") or "does not exist" in str(p.get("error")), p)
p = dbt_service.preview_cte_step("env_leak", "x; select 1")
check("a CTE name is checked", "Invalid" in str(p.get("error")), p)

print("fail closed")
real = os.geteuid
os.geteuid = lambda: 1000
try:
    r = dbt_service.run_dbt_cli("compile", select="ok_table", user="paula")
finally:
    os.geteuid = real
check("a studio that is not root refuses dbt", r.get("status") != "SUCCESS" and "DBT_ISOLATION" in str(r.get("output")), r.get("output"))
env = dbt_launch.environment()
check("the dbt environment holds none of the studio's own variables", "GIT_TOKEN" not in env and "DKW_SECRETS_DIR" not in env, sorted(env))

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
