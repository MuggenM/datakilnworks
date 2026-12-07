#!/usr/bin/env python3
"""The supplier portal service in docker-compose.yml is locked down for the internet (security check of 2026-12-06): a code bug in
the portal must not become the studio's (P2), its logs cannot fill the disk (P5), it does not name its server software (P8).
Host test (needs `docker compose`): reads `docker compose config`. The portal really runs this way in scratch/verify_portal_ui.py."""
import json, os, subprocess, sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

env = dict(os.environ, INIT_ADMIN_PASSWORD_HASH="x")
COMPOSE = os.getenv("COMPOSE_UNDER_TEST") or os.path.join(REPO, "docker-compose.yml")
out = subprocess.run(["docker", "compose", "-f", COMPOSE, "--project-directory", REPO, "--env-file", os.devnull, "config", "--format", "json"],
                     capture_output=True, text=True, env=env, cwd=REPO)
if out.returncode != 0:
    print(out.stderr); sys.exit(1)
cfg = json.loads(out.stdout)
svc = cfg["services"].get("datakilnworks-portal") or {}
check("the service exists", bool(svc))

print("P2: what a compromised portal process could reach")
check("cap_drop ALL, no capability added", svc.get("cap_drop") == ["ALL"] and not svc.get("cap_add"), (svc.get("cap_drop"), svc.get("cap_add")))
check("no-new-privileges", any(str(o).replace(" ", "") in ("no-new-privileges:true", "no-new-privileges") for o in svc.get("security_opt") or []), svc.get("security_opt"))
check("read-only root", svc.get("read_only") is True)
tmpfs = svc.get("tmpfs") or []
tmpfs = tmpfs if isinstance(tmpfs, list) else [tmpfs]
check("/tmp and DuckDB's extension folder are tmpfs", any(str(t).startswith("/tmp") for t in tmpfs) and any(str(t).startswith("/root/.duckdb") for t in tmpfs), tmpfs)
limits = ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}
check("a process limit", int(limits.get("pids") or svc.get("pids_limit") or 0) > 0, (limits, svc.get("pids_limit")))
check("a memory limit", bool(limits.get("memory")), limits)
vols = {v.get("target"): v for v in svc.get("volumes") or []}
check("its code is mounted read-only", (vols.get("/workspace/web") or {}).get("read_only") is True, vols.get("/workspace/web"))
check("the warehouse is mounted read-only", (vols.get("/workspace/warehouse") or {}).get("read_only") is True, vols.get("/workspace/warehouse"))
below = [t for t in vols if t and t.startswith("/workspace/warehouse/")]
check("...with nothing writable below it (.metadata too: jobs, dashboards, masks)", not below, below)
env = {}
env = svc.get("environment") or {}
env = env if isinstance(env, dict) else dict(x.split("=", 1) for x in env)
acc = vols.get(env.get("DKW_ACCOUNTS_DIR") or "/nonexistent") or {}
check("the accounts (auth.db) are the `accounts` subfolder of dkw-secrets, read-only", acc.get("source") == "dkw-secrets" and acc.get("read_only") is True
      and ((acc.get("volume") or {}).get("subpath") == "accounts"), acc)
check("no other mount of the studio's secrets volume (jwt_secret and the other keys)", [v for v in vols.values() if v.get("source") == "dkw-secrets"] == [acc]
      and not env.get("DKW_SECRETS_DIR"), [v for v in vols.values() if v.get("source") == "dkw-secrets"])
check("no compute-node keys (compute_token runs SQL on a compute node)", not [v for v in vols.values() if v.get("source") == "dkw-compute-secrets"])
pst = vols.get(env.get("DKW_PORTAL_STATE_DIR") or "/nonexistent") or {}
check("its own store dkw-portal-state is mounted writable", pst.get("source") == "dkw-portal-state" and not pst.get("read_only"), pst)
check("governance_salt comes from that store's shared/ folder", (env.get("DKW_COMPUTE_SECRETS_DIR") or "").rstrip("/") == (env.get("DKW_PORTAL_STATE_DIR") or "-").rstrip("/") + "/shared", env)
check("the studio's databases are opened read-only (DKW_STUDIO_DATA_READONLY)", str(env.get("DKW_STUDIO_DATA_READONLY")).lower() == "true", env)
for name in ("datakilnworks-studio", "datakilnworks-init"):
    other = cfg["services"].get(name) or {}
    oenv = other.get("environment") or {}
    oenv = oenv if isinstance(oenv, dict) else dict(x.split("=", 1) for x in oenv)
    ovols = {v.get("target"): v for v in other.get("volumes") or []}
    sec = (oenv.get("DKW_SECRETS_DIR") or "").rstrip("/")
    check(f"{name}: auth.db in the accounts subfolder of its secrets dir", sec and (oenv.get("DKW_ACCOUNTS_DIR") or "").rstrip("/") == sec + "/accounts"
          and (ovols.get(sec) or {}).get("source") == "dkw-secrets", (oenv.get("DKW_ACCOUNTS_DIR"), sec))
    check(f"{name}: the portal store mounted writable", (ovols.get(oenv.get("DKW_PORTAL_STATE_DIR") or "/nonexistent") or {}).get("source") == "dkw-portal-state")
bad = [v for v in vols.values() if any(w in str(v.get("source", "")) for w in ("docker.sock", "notebooks", "dbt_project", "model-runner", "sandbox", "controller"))]
check("no Docker socket, notebooks, dbt project or model runner", not bad, bad)
check("not on the sandbox network", "sandbox-net" not in (svc.get("networks") or {}), svc.get("networks"))

print("P5 / P8")
log = svc.get("logging") or {}
check("container logs are rotated (max-size, max-file)", (log.get("options") or {}).get("max-size") and (log.get("options") or {}).get("max-file"), log)
cmd = svc.get("command") or []
check("uvicorn does not send a Server header", "--no-server-header" in cmd, cmd)
check("...and keeps --no-proxy-headers", "--no-proxy-headers" in cmd, cmd)

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
