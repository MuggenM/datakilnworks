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
out = subprocess.run(["docker", "compose", "-f", os.path.join(REPO, "docker-compose.yml"), "--env-file", os.devnull, "config", "--format", "json"],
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
md = vols.get("/workspace/warehouse/.metadata") or {}
check("...only .metadata is writable (sessions, audit)", md and not md.get("read_only") and str(md.get("source", "")).rstrip("/").endswith("warehouse/.metadata"), md)
check("the compute-node keys are read-only", (vols.get("/workspace/compute-secrets") or {}).get("read_only") is True, vols.get("/workspace/compute-secrets"))
bad = [v for v in vols.values() if any(w in str(v.get("source", "")) for w in ("docker.sock", "notebooks", "dbt_project", "model-runner"))]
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
