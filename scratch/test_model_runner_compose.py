#!/usr/bin/env python3
"""The model-runner service in docker-compose.yml is locked down: no network, no data, no keys, read-only, few capabilities; the studio
and the compute nodes reach it only through the socket volume. Host test (needs `docker compose`): reads `docker compose config`."""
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
svc = cfg["services"].get("model-runner") or {}
check("the service exists", bool(svc))
check("no network at all", svc.get("network_mode") == "none", svc.get("network_mode"))
check("no published or exposed ports", not svc.get("ports") and not svc.get("expose"), (svc.get("ports"), svc.get("expose")))
check("read-only root", svc.get("read_only") is True)
check("cap_drop ALL", svc.get("cap_drop") == ["ALL"], svc.get("cap_drop"))
check("only the capabilities it needs", sorted(svc.get("cap_add") or []) == sorted(["SETUID", "SETGID", "CHOWN", "FOWNER", "KILL"]), svc.get("cap_add"))
check("no-new-privileges", any(str(o).replace(" ", "") in ("no-new-privileges:true", "no-new-privileges") for o in svc.get("security_opt") or []), svc.get("security_opt"))
limits = ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}
check("memory limit 4G", str(limits.get("memory")) in ("4294967296", "4G", "4g"), limits)
check("process limit 512", int(limits.get("pids") or svc.get("pids_limit") or 0) == 512, (limits, svc.get("pids_limit")))
tmpfs = svc.get("tmpfs") or []
check("/tmp is a tmpfs", any(str(t).startswith("/tmp") for t in (tmpfs if isinstance(tmpfs, list) else [tmpfs])), tmpfs)
vols = svc.get("volumes") or []
targets = {v.get("target") for v in vols}
check("only the socket, the token and its own code", targets == {"/run/model-runner", "/run/model-runner-token", "/opt/model_runner"}, targets)
bad = [v for v in vols if any(w in str(v.get("source", "")) for w in ("warehouse", "notebooks", "secrets", "docker.sock", "dbt_project"))]
check("no warehouse, notebook, key or Docker socket volume", not bad, bad)
code = next((v for v in vols if v.get("target") == "/opt/model_runner"), {})
check("its code is mounted read-only", code.get("read_only") is True, code)
check("no environment secret", not any(k in (svc.get("environment") or {}) for k in ("MODEL_RUNNER_TOKEN", "COMPUTE_TOKEN", "JWT_SECRET_KEY")), svc.get("environment"))

for name in ("datakilnworks-studio", "compute-node-01", "compute-node-02", "compute-node-03"):
    s = cfg["services"][name]
    vv = {v.get("target"): v for v in s.get("volumes") or []}
    sock, tok = vv.get("/run/model-runner") or {}, vv.get("/run/model-runner-token") or {}
    check(f"{name} mounts the socket volume", sock.get("source") == "model-runner-sock", sock)
    check(f"{name} mounts the token read-only", tok.get("source") == "model-runner-token" and tok.get("read_only") is True, tok)
    e = s.get("environment") or {}
    check(f"{name}: MODEL_RUNNER is on", e.get("MODEL_RUNNER") == "on", e.get("MODEL_RUNNER"))
others = [n for n, s in cfg["services"].items() if n not in ("model-runner", "datakilnworks-studio", "compute-node-01", "compute-node-02", "compute-node-03")
          and any(v.get("source") in ("model-runner-sock", "model-runner-token") for v in s.get("volumes") or [])]
check("no other service reaches the runner (the sandbox, the portal)", not others, others)
check("MODEL_PICKLE_LOADING is gone", "MODEL_PICKLE_LOADING" not in open(os.path.join(REPO, "docker-compose.yml")).read())

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
