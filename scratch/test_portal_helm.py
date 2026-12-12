#!/usr/bin/env python3
"""The supplier portal in the Helm chart is locked down like the Compose service (scratch/test_portal_compose.py): no capabilities, no
privilege escalation, the runtime's default seccomp profile (Kubernetes runs a pod Unconfined unless asked; Docker applies its default),
a read-only root, the warehouse and auth.db read-only, none of the studio's keys and none of the compute-shared keys either: in the chart
those (governance_salt, mounts.key, which decrypts the stored S3 mount credentials) used to stay in warehouse/.metadata, which the
portal mounts. They now live in the keys volume's `compute` folder (studio, init and compute nodes), and the portal gets only the
governance_salt copy the studio puts in its own store (`portal-state/shared`), waiting for it before it starts. With an https public
address its cookie is always Secure.
Host test: renders the chart with `helm` (on PATH, else the alpine/helm image). CI runs it as a host job."""
import json, os, shutil, subprocess, sys
try:
    import yaml
except ImportError:                             # a runner's system Python without PyYAML: the studio image has it
    yaml = None

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CHART = os.path.join(REPO, "deploy", "helm", "datakilnworks")
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

def render(*sets):
    args = ["template", "dkw", "/chart", "--set-string", "secrets.initAdminPasswordHash=pbkdf2_sha256$100000$00$00", *sets]
    if shutil.which("helm"):
        cmd = ["helm"] + [a.replace("/chart", CHART) if a == "/chart" else a for a in args]
    else:
        cmd = ["docker", "run", "--rm", "-v", f"{CHART}:/chart:ro", "alpine/helm:latest"] + args
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        print(out.stderr); sys.exit(1)
    if yaml is not None:
        return [d for d in yaml.safe_load_all(out.stdout) if d]
    conv = subprocess.run(["docker", "run", "--rm", "-i", os.getenv("CI_IMAGE", "localspark-lakehouse-notebook"), "python", "-c",
                           "import json, sys, yaml; print(json.dumps([d for d in yaml.safe_load_all(sys.stdin) if d]))"],
                          input=out.stdout, capture_output=True, text=True)
    if conv.returncode != 0:
        print(conv.stderr); sys.exit(1)
    return json.loads(conv.stdout)

PORTAL = ["--set", "portal.enabled=true", "--set-string", "portal.publicUrl=https://portal.example.org", "--set-string", "portal.rpId=portal.example.org"]
docs = render(*PORTAL)
deps = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}
portal = deps.get("dkw-datakilnworks-portal") or next((v for k, v in deps.items() if k.endswith("-portal")), None)
studio = next((v for k, v in deps.items() if k.endswith("-studio")), None)
computes = [v for k, v in deps.items() if (v["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/component") == "compute")]
check("the chart renders a portal, a studio and compute nodes", bool(portal and studio and computes), list(deps))
if not (portal and studio and computes):
    sys.exit(1)

def env_of(c): return {e["name"]: e.get("value") for e in c.get("env") or []}
def mounts_of(c): return {m["mountPath"]: m for m in c.get("volumeMounts") or []}
pspec = portal["spec"]["template"]["spec"]
pc = pspec["containers"][0]
sc = pc.get("securityContext") or {}
psc = pspec.get("securityContext") or {}

print("the portal pod: what a compromised portal process could do")
check("no capabilities", (sc.get("capabilities") or {}).get("drop") == ["ALL"] and not (sc.get("capabilities") or {}).get("add"), sc)
check("no privilege escalation", sc.get("allowPrivilegeEscalation") is False, sc)
check("read-only root", sc.get("readOnlyRootFilesystem") is True, sc)
seccomp = (sc.get("seccompProfile") or psc.get("seccompProfile") or {}).get("type")
check("the runtime's default seccomp profile (Kubernetes' own default is Unconfined)", seccomp == "RuntimeDefault", (sc, psc))
check("no service account token", pspec.get("automountServiceAccountToken") is False)
check("a memory limit", bool(((pc.get("resources") or {}).get("limits") or {}).get("memory")), pc.get("resources"))

print("the portal pod: what it can read")
m = mounts_of(pc)
vols = {v["name"]: v for v in pspec.get("volumes") or []}
wh = m.get("/workspace/warehouse") or {}
check("the warehouse read-only", wh.get("readOnly") is True, wh)
keys_vol = next((v["name"] for v in pspec["volumes"] if "persistentVolumeClaim" in v and v["persistentVolumeClaim"]["claimName"].endswith("-keys")), None)
key_mounts = [x for x in pc.get("volumeMounts") or [] if x["name"] == keys_vol]
check("from the keys volume only accounts (read-only) and portal-state",
      sorted((x.get("subPath"), bool(x.get("readOnly"))) for x in key_mounts) == [("accounts", True), ("portal-state", False)], key_mounts)
pe = env_of(pc)
check("its compute-shared folder is its own store's shared/ (never .metadata)", pe.get("DKW_COMPUTE_SECRETS_DIR") == "/workspace/portal-state/shared", pe.get("DKW_COMPUTE_SECRETS_DIR"))
check("with an https address its cookie is always Secure", pe.get("COOKIE_SECURE") == "true", pe.get("COOKIE_SECURE"))
inits = pspec.get("initContainers") or []
waits = [c for c in inits if "governance_salt" in " ".join(c.get("command") or []) + " ".join(c.get("args") or [])]
check("it waits until the studio has shared governance_salt with it", bool(waits), [c.get("name") for c in inits])
for c in waits:
    isc = c.get("securityContext") or {}
    check("...that wait is locked down as well", isc.get("readOnlyRootFilesystem") is True and isc.get("allowPrivilegeEscalation") is False
          and (isc.get("capabilities") or {}).get("drop") == ["ALL"], isc)
    check("...and sees only the portal store, read-only",
          all(x["name"] == keys_vol and x.get("subPath") == "portal-state" and x.get("readOnly") for x in c.get("volumeMounts") or []), c.get("volumeMounts"))

print("the compute-shared keys are off the warehouse volume")
sspec = studio["spec"]["template"]["spec"]
for c in sspec["containers"] + (sspec.get("initContainers") or []):
    e = env_of(c)
    check(f"studio {c['name']}: DKW_COMPUTE_SECRETS_DIR in the keys volume", (e.get("DKW_COMPUTE_SECRETS_DIR") or "").startswith("/workspace/secrets/"), e.get("DKW_COMPUTE_SECRETS_DIR"))
for d in computes:
    cspec = d["spec"]["template"]["spec"]
    w = cspec["containers"][0]
    e = env_of(w)
    path = e.get("DKW_COMPUTE_SECRETS_DIR") or ""
    ckeys = next((v["name"] for v in cspec.get("volumes") or [] if "persistentVolumeClaim" in v and v["persistentVolumeClaim"]["claimName"].endswith("-keys")), None)
    mnt = mounts_of(w).get(path) or {}
    check(f"{d['metadata']['name']}: reads them from the keys volume's compute folder, and nothing else of it",
          bool(path) and mnt.get("name") == ckeys and mnt.get("subPath") == "compute"
          and [x.get("subPath") for x in w.get("volumeMounts") or [] if x["name"] == ckeys] == ["compute"], (path, w.get("volumeMounts")))
    check(f"{d['metadata']['name']}: next to the studio (ReadWriteOnce keys volume)", "podAffinity" in (cspec.get("affinity") or {}), cspec.get("affinity"))

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
