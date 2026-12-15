#!/usr/bin/env python3
"""The Postgres gateway service in docker-compose.yml (profile pg) is locked down: it speaks to clients on the network, so a code bug in it
must not reach the studio's data or keys. Host test (needs `docker compose`): reads `docker compose --profile pg config`.
The gateway's behaviour is tested in scratch/test_pg_wire.py and scratch/test_pg_clients.py."""
import json, os, subprocess, sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def config(*profiles, env=None):
    args = ["docker", "compose", "-f", os.getenv("COMPOSE_UNDER_TEST") or os.path.join(REPO, "docker-compose.yml"), "--project-directory", REPO,
            "--env-file", os.devnull]
    for p in profiles:
        args += ["--profile", p]
    out = subprocess.run(args + ["config", "--format", "json"], capture_output=True, text=True, cwd=REPO,
                         env=dict(os.environ, INIT_ADMIN_PASSWORD_HASH="x", **(env or {})))
    if out.returncode != 0:
        print(out.stderr)
        sys.exit(1)
    return json.loads(out.stdout)


def envof(svc):
    e = svc.get("environment") or {}
    return e if isinstance(e, dict) else dict(x.split("=", 1) for x in e)


cfg = config("pg")
svc = cfg["services"].get("pg-gateway") or {}
check("the service exists in profile pg", bool(svc) and svc.get("profiles") == ["pg"], svc.get("profiles"))
check("...and is not started without the profile", "pg-gateway" not in config()["services"])

print("what a compromised gateway process could reach")
check("its own user, not root, never a notebook user's", str(svc.get("user")) == "29996:29996", svc.get("user"))
check("cap_drop ALL, no capability added", svc.get("cap_drop") == ["ALL"] and not svc.get("cap_add"), (svc.get("cap_drop"), svc.get("cap_add")))
check("no-new-privileges", any(str(o).replace(" ", "") in ("no-new-privileges:true", "no-new-privileges") for o in svc.get("security_opt") or []),
      svc.get("security_opt"))
check("read-only root", svc.get("read_only") is True)
tmpfs = svc.get("tmpfs") or []
tmpfs = tmpfs if isinstance(tmpfs, list) else [tmpfs]
check("/tmp is a tmpfs", any(str(t).startswith("/tmp") for t in tmpfs), tmpfs)
limits = ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}
check("a process limit", int(limits.get("pids") or 0) > 0, limits)
check("a memory limit", bool(limits.get("memory")), limits)
log = svc.get("logging") or {}
check("rotated logs", log.get("driver") == "json-file" and (log.get("options") or {}).get("max-size") and (log.get("options") or {}).get("max-file"), log)
check("it starts the gateway with python -I", (svc.get("command") or [])[:2] == ["python", "-I"] and "gateway.py" in " ".join(svc.get("command") or []),
      svc.get("command"))
vols = {v.get("target"): v for v in svc.get("volumes") or []}
check("exactly these mounts: its code, its TLS folder, the token", sorted(vols) == ["/opt/pg_gateway", "/run/dkw-pg-token", "/var/lib/dkw-pg-tls"],
      sorted(vols))
check("its code is read-only", (vols.get("/opt/pg_gateway") or {}).get("read_only") is True, vols.get("/opt/pg_gateway"))
tok = vols.get("/run/dkw-pg-token") or {}
check("the token volume is read-only here", tok.get("source") == "pg-gateway-token" and tok.get("read_only") is True, tok)
tls = vols.get("/var/lib/dkw-pg-tls") or {}
check("its TLS key lives in its own volume", tls.get("source") == "pg-gateway-tls" and not tls.get("read_only"), tls)
env = envof(svc)
check("no warehouse, no key folders", not any(k in env for k in ("WAREHOUSE_DIR", "DKW_SECRETS_DIR", "DKW_COMPUTE_SECRETS_DIR", "DKW_ACCOUNTS_DIR")), env)
check("it reaches the studio by name", env.get("PG_WIRE_STUDIO_URL") == "http://datakilnworks-studio:8000", env)
check("PG_WIRE is off unless set", env.get("PG_WIRE") == "off", env.get("PG_WIRE"))
nets = svc.get("networks") or {}
nets = list(nets) if isinstance(nets, dict) else nets
check("only its two networks: the studio link and its own edge", sorted(nets) == ["pg-edge", "pg-net"], nets)
check("pg-net is internal", (cfg["networks"].get("pg-net") or {}).get("internal") is True, cfg["networks"].get("pg-net"))
ports = svc.get("ports") or []
check("one port, published on 127.0.0.1 by default", len(ports) == 1 and ports[0].get("host_ip") == "127.0.0.1"
      and str(ports[0].get("target")) == "5433" and str(ports[0].get("published")) == "5433", ports)
p2 = (config("pg", env={"PG_WIRE_BIND": "0.0.0.0", "PG_WIRE_PORT": "6543"})["services"].get("pg-gateway", {}).get("ports") or [{}])[0]
check("...PG_WIRE_BIND / PG_WIRE_PORT change it", p2.get("host_ip") == "0.0.0.0" and str(p2.get("published")) == "6543", p2)

print("the studio side")
studio = cfg["services"]["datakilnworks-studio"]
senv = envof(studio)
svols = {v.get("target"): v for v in studio.get("volumes") or []}
check("the studio writes the token", (svols.get("/run/dkw-pg-token") or {}).get("source") == "pg-gateway-token"
      and not (svols.get("/run/dkw-pg-token") or {}).get("read_only") and senv.get("PG_WIRE_TOKEN_FILE") == "/run/dkw-pg-token/token",
      (svols.get("/run/dkw-pg-token"), senv.get("PG_WIRE_TOKEN_FILE")))
check("the studio has the same PG_WIRE switch", senv.get("PG_WIRE") == "off", senv.get("PG_WIRE"))
check("the studio tells users the published port", senv.get("PG_WIRE_PUBLIC_PORT") == "5433", senv.get("PG_WIRE_PUBLIC_PORT"))
snets = studio.get("networks") or {}
check("the studio is on pg-net", "pg-net" in snets, snets)
others = [n for n, s in cfg["services"].items() if n not in ("pg-gateway", "datakilnworks-studio") and
          ({"pg-net", "pg-edge"} & set(s.get("networks") or {}) or any((v.get("source") or "") in ("pg-gateway-token", "pg-gateway-tls")
                                                                       for v in s.get("volumes") or []))]
check("no other service shares its networks or volumes", not others, others)

print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
