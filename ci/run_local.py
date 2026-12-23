#!/usr/bin/env python3
"""Runs the CI jobs of ci/plan.json on this machine instead of GitHub: the static checks, the tests in the image, the host tests and the
browser tests, a few at a time. With --gate it is the check before main (below).

    ci/run_local.py                      everything (static, tests, host, ui)
    ci/run_local.py -k notebook -k csp   only jobs whose name matches one of the patterns (regular expressions)
    ci/run_local.py --only ui            only one kind (static, tests, host, ui, supply, kind; comma-separated)
    ci/run_local.py --failed             again the jobs that failed or ran out of time in the last run
    ci/run_local.py --build              build the image first (needed after a Dockerfile / requirements / shim change)
    ci/run_local.py --list               show what would run, and what each job holds
    ci/run_local.py --ui-retries 0       a failed browser test is not run again (default: once; a pass then is listed as flaky)
    ci/run_local.py -j 10 --ui-jobs 3    10 jobs at once, at most 3 of them browser tests (the default; their fixed waits time
                                         out on a busy machine: 6 of 31 failed at 10 at once)

The local gate (the default check before main; GitHub's CI runs only when asked):
    ci/run_local.py --gate [REF]         tests the COMMITTED tree of REF (default HEAD) in a clean checkout under ci/.local/gate-src:
                                         builds the image from it, then every job incl. the supply-chain scans and, where kind
                                         can run, the cluster test (ci/kind-smoke.sh). Results are kept per
                                         git tree, so running it again for the same tree runs only the jobs that have not passed yet,
                                         and a merge commit with the same tree (development into main) counts as tested.
    ci/run_local.py --check REF          exit 0 when the tree of REF has passed the gate

What differs from GitHub:
- The jobs test the WORKING TREE (uncommitted changes included): image tests mount ./web, ./docs, ./model_runner and ./pg_gateway
  (CI_MOUNT_SOURCES=1), the browser tests mount ./web themselves. The image is the existing `localspark-lakehouse-notebook` (the dev
  stack's tag, `docker compose build` makes the same one); the runner warns when it is older than the files it is built from.
- Jobs run side by side (--jobs, default 3), but two jobs that publish the same host port, or that both use the test services stack
  (ci/services, project dkwci), never run at the same time. A new job starts only while --min-free-gb (default 4) of memory is free
  (or when nothing else runs), and at most one every 5 s.
- The cluster test (ci/kind-smoke.sh, kind = a throwaway Kubernetes cluster in Docker) runs with --only kind or --gate, only where
  kind, kubectl and helm are found (PATH or ~/.local/bin) and Docker is not rootless (kind cannot run on rootless Docker); elsewhere
  the gate notes a Helm chart change instead. The supply-chain scans run with --only supply or --gate.
- A job that runs past its limit (as on GitHub: 15 / 25 / 30 min), or every running job on Ctrl+C, is stopped with everything it
  started: its process group, its containers and networks (the names its script spells out that did not exist when the run began),
  and the services stack when it held it.

Browser tests run with CI's pinned Playwright (ci/requirements-ui.txt), set up once in ci/.local/ui-python (a venv, or a --target
folder where Python has no venv module); an older Playwright here lost the page's context now and then.
Logs go to ci/.local/<time>/ (git-ignored; ci/.local/last points to the newest): one file per job, results.json, summary.txt.
Environment: DOCKER_NETWORK (default datakilnworks_default when that network exists: a plain `docker run` here has no internet),
UI_SLOW (scales the browser scripts' fixed waits; unset = 1), CI_IMAGE (default localspark-lakehouse-notebook)."""
import argparse, json, os, re, shlex, shutil, signal, subprocess, sys, threading, time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = ROOT                           # this checkout (ROOT moves to the clean checkout during --gate)
IMAGE = os.environ.get("CI_IMAGE", "localspark-lakehouse-notebook")
DEFAULT_KINDS = ("static", "tests", "host", "ui")
GATE_KINDS = DEFAULT_KINDS + ("supply",)
PLAYWRIGHT_PIN = next((l.split("==")[1].strip() for l in open(os.path.join(ROOT, "ci", "requirements-ui.txt"))
                       if l.startswith("playwright==")), "")
LOCAL_DIR = os.environ.get("DKW_LOCAL_CI_DIR") or os.path.join(ROOT, "ci", ".local")   # logs and gate records (never the gate's checkout)
TIMEOUTS = {"static": 15 * 60, "tests": 25 * 60, "host": 25 * 60, "ui": 30 * 60, "supply": 30 * 60, "kind": 40 * 60}
KIND_TOOLS = ("kind", "kubectl", "helm")
KIND_CLUSTER = "dkw-smoke"            # ci/kind-smoke.sh's default cluster name
BASE_PORT_UI_STUDIO = "8117"          # scratch/_ui_studio.py's default port


@dataclass(eq=False)
class Job:
    kind: str
    name: str
    cmd: List[str]
    env: dict = field(default_factory=dict)
    resources: frozenset = frozenset()
    timeout: int = 1500
    cleanup: Optional[Callable] = None    # called with the job when it is stopped (time limit, Ctrl+C)
    names: frozenset = frozenset()        # container / network names its script spells out (removed on a stop when new)

    @property
    def key(self):
        return f"{self.kind}_{self.name}"


@dataclass
class Result:
    job: Job
    status: str          # passed | failed | timeout | cancelled
    seconds: float
    log: str
    fail_lines: list
    attempts: int = 1


# ----------------------------------------------------------------------------------------------------------------------- scheduler
def mem_available_gb():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return float("inf")


def _fail_lines(path):
    try:
        lines = open(path, errors="replace").read().splitlines()
    except OSError:
        return []
    fails = [l.strip() for l in lines if "[FAIL]" in l and "[FAIL] |" not in l]
    return fails[:8] if fails else [l.strip() for l in lines[-6:] if l.strip()]


def _stop(proc):
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def run_jobs(jobs, parallel, outdir, say=print, min_free_gb=0.0, mem_available=mem_available_gb, start_gap=0.0,
             on_result: Optional[Callable] = None, stop_event: Optional[threading.Event] = None, limits: Optional[dict] = None,
             retry: Optional[dict] = None):
    """Runs the jobs, at most `parallel` at once and at most limits[kind] of one kind, never two that share a resource, a new one only while `min_free_gb` is free (or when
    none runs) and `start_gap` s after the previous start. A failed job of a kind in `retry` runs again, up to retry[kind] more
    times (its earlier log kept as <key>.try<n>.log); its result says how many attempts it took. Returns the results in the order
    the jobs finished."""
    os.makedirs(outdir, exist_ok=True)
    pending = list(jobs)
    running = {}            # Job -> (Popen, started, logfile)
    held = set()
    results = []
    last_start = 0.0
    total = len(jobs)
    tries = {}

    def finish(job, status):
        proc, started, logf = running.pop(job)
        logf.close()
        held.difference_update(job.resources)
        n = tries.get(job, 0) + 1
        tries[job] = n
        if status == "failed" and n <= (retry or {}).get(job.kind, 0):
            os.replace(logf.name, os.path.join(outdir, f"{job.key}.try{n}.log"))
            say(None, job, f"retry {n}")
            pending.insert(0, job)
            return
        r = Result(job, status, time.time() - started, logf.name, [] if status == "passed" else _fail_lines(logf.name), n)
        results.append(r)
        say(r, len(results), total)
        if on_result:
            on_result(r)

    try:
        while pending or running:
            if stop_event is not None and stop_event.is_set():
                raise KeyboardInterrupt
            for job, (proc, started, _) in list(running.items()):
                rc = proc.poll()
                if rc is not None:
                    finish(job, "passed" if rc == 0 else "failed")
                elif time.time() - started > job.timeout:
                    _stop(proc)
                    if job.cleanup:
                        job.cleanup(job)
                    finish(job, "timeout")
            while pending and len(running) < parallel and time.time() - last_start >= start_gap:
                if running and mem_available() < min_free_gb:
                    break
                busy = {}
                for j in running:
                    busy[j.kind] = busy.get(j.kind, 0) + 1
                job = next((j for j in pending if not (j.resources & held)
                            and busy.get(j.kind, 0) < (limits or {}).get(j.kind, parallel)), None)
                if job is None:
                    break
                pending.remove(job)
                logf = open(os.path.join(outdir, job.key + ".log"), "w")
                env = dict(os.environ, **job.env)
                proc = subprocess.Popen(job.cmd, cwd=ROOT, env=env, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        start_new_session=True)
                running[job] = (proc, time.time(), logf)
                held.update(job.resources)
                last_start = time.time()
                say(None, job, None)
            time.sleep(0.2)
    except KeyboardInterrupt:
        for job, (proc, _, _) in list(running.items()):
            _stop(proc)
            if job.cleanup:
                job.cleanup(job)
            finish(job, "cancelled")
        raise
    return results


# ----------------------------------------------------------------------------------------------------------------------- the jobs
def _sh(script, **env):
    return ["bash", "-c", script], env


def _literals(source):
    return frozenset(re.findall(r"""["']([a-z][a-z0-9_-]{2,40})["']""", source))


def _ports(source):
    ports = set(re.findall(r"(?:localhost|127\.0\.0\.1):(\d{4,5})\b", source))
    ports.update(re.findall(r'"-p",\s*"(?:127\.0\.0\.1:)?(\d{4,5}):', source))
    ports.update(re.findall(r"self_started\([^,]+,\s*(\d{4,5})", source))
    ports.update(re.findall(r"\bPORT\s*=\s*(\d{4,5})\b", source))
    if "_ui_studio" in source and "self_started" not in source:
        ports.add(BASE_PORT_UI_STUDIO)
    return {f"port:{p}" for p in ports}


def _containers(source):
    """The containers a script starts by a fixed name: a studio (`Studio("x"`, `self_started("x"`) or a plain `--name x`. Held like a
    port: starting one runs `docker rm -f <name>` first, so two jobs with one name removed each other's studio mid-test (the gate's
    flaky git_pr_ui + grant_user_picker_ui, both `gpui`)."""
    names = set(re.findall(r"""(?:Studio|self_started)\(\s*["']([a-z0-9_.-]+)["']""", source))
    names.update(re.findall(r"""["']--name["'],\s*["']([a-z0-9_.-]+)["']""", source))
    return {f"container:{n}" for n in names}


_BEFORE = {"containers": set(), "networks": set()}


def _docker_names(what):
    cmd = ["docker", "ps", "-a", "--format", "{{.Names}}"] if what == "containers" else ["docker", "network", "ls", "--format", "{{.Name}}"]
    try:
        return set(subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.split())
    except Exception:
        return set()


def prepare_ui_python(say=print):
    """The browser tests run with CI's pinned Playwright (ci/requirements-ui.txt), never whatever this machine has (an older one
    lost the page's context now and then). Kept in <LOCAL_DIR>/ui-python: a venv, or, where Python has no venv module, a --target
    folder on PYTHONPATH. Returns (python, extra env); falls back to /usr/bin/python3 with a warning."""
    base = os.path.join(LOCAL_DIR, "ui-python")
    mark = os.path.join(base, f"ready-{PLAYWRIGHT_PIN}.json")
    try:
        got = json.load(open(mark))
        return got["python"], got["env"]
    except (OSError, ValueError, KeyError):
        pass
    req = os.path.join(REPO, "ci", "requirements-ui.txt")
    say(f"preparing Playwright {PLAYWRIGHT_PIN} for the browser tests in {os.path.relpath(base, REPO)} ...")
    subprocess.run(["rm", "-rf", base])
    os.makedirs(base)
    q = dict(capture_output=True, text=True)
    venv = os.path.join(base, "venv")
    if subprocess.run(["/usr/bin/python3", "-m", "venv", venv], **q).returncode == 0:
        python, env = os.path.join(venv, "bin", "python"), {}
        r = subprocess.run([python, "-m", "pip", "install", "-q", "-r", req], **q)
    else:
        subprocess.run(["rm", "-rf", venv])
        python, env = "/usr/bin/python3", {"PYTHONPATH": os.path.join(base, "site")}
        r = subprocess.run([python, "-m", "pip", "install", "-q", "--target", env["PYTHONPATH"], "-r", req], **q)
    if r.returncode == 0:
        r = subprocess.run([python, "-m", "playwright", "install", "chromium"], env=dict(os.environ, **env), **q)
    if r.returncode:
        say("warning: could not prepare the pinned Playwright, using /usr/bin/python3's: " + (r.stderr or r.stdout).strip()[-300:])
        return "/usr/bin/python3", {}
    json.dump({"python": python, "env": env}, open(mark, "w"))
    return python, env


def remember_docker_state():
    _BEFORE["containers"] = _docker_names("containers")
    _BEFORE["networks"] = _docker_names("networks")


def _cleanup(job):
    """Removes what a stopped job left: containers and networks its script names (new since the run began), and the services stack."""
    names = set(job.names)
    if job.env.get("CI_CONTAINER_NAME"):
        names.add(job.env["CI_CONTAINER_NAME"])
    for c in sorted((_docker_names("containers") - _BEFORE["containers"]) & names):
        subprocess.run(["docker", "rm", "-f", c], capture_output=True)
    for n in sorted((_docker_names("networks") - _BEFORE["networks"]) & names):
        subprocess.run(["docker", "network", "rm", n], capture_output=True)
    if "services" in job.resources:
        subprocess.run(["ci/services/down.sh"], cwd=ROOT, capture_output=True)


def _with_services(profiles, body, publish=""):
    """A bash script that starts the services stack's profiles, runs `body` with their env files loaded, shows the stack's logs when the
    body failed, and always stops the stack (CI's steps for a test on the stack)."""
    pub = f"CI_SERVICES_PUBLISH={shlex.quote(publish)} " if publish else ""
    load = "; ".join(f'set -a; . ci/services/out/{p}.env; set +a' for p in profiles.split())
    return (f"{pub}ci/services/up.sh {profiles} || {{ rc=$?; [ $rc -eq 3 ] && ci/services/down.sh; exit $rc; }}\n"
            f"export REQUIRE_SERVICES=1; {load}\n"
            f"{body}; rc=$?\n"
            f"if [ $rc -ne 0 ]; then echo '--- logs of the services stack'; docker compose -p dkwci logs --no-color --tail 200; fi\n"
            f"ci/services/down.sh; exit $rc")


STATIC = r"""
set -u; rc=0
step() { echo "== $1"; shift; if "$@"; then echo "   ok"; else echo "  [FAIL] $(printf '%s' "$STEP")"; rc=1; fi; }
STEP="Python compiles"; step "$STEP" docker run --rm -v "$PWD:/src:ro" -w /src "$CI_IMAGE" python -c '
import pathlib, sys
bad = 0
for d in ("web", "sandbox", "controller", "ci"):
    for p in pathlib.Path(d).rglob("*.py"):
        try:
            compile(p.read_bytes(), str(p), "exec")
        except SyntaxError as e:
            print(e); bad += 1
sys.exit(1 if bad else 0)'
STEP="Every place that runs SQL is governed"; step "$STEP" /usr/bin/python3 scratch/test_governance_coverage.py
STEP="The CI docker wrapper"; step "$STEP" ci/test_docker_retry.sh
STEP="The local CI runner"; step "$STEP" python3 ci/test_run_local.py
STEP="The remote gate command"; step "$STEP" python3 ci/test_gate_remote.py
STEP="Shell scripts (shellcheck)"; step "$STEP" docker run --rm -v "$PWD:/mnt:ro" -w /mnt koalaman/shellcheck:stable -S error ci/*.sh ci/bin/docker ci/services/*.sh ci/services/seed/*.sh deploy/backup/*.sh
STEP="Compose files"; step "$STEP" bash -c 'docker compose config -q && docker compose --profile proxy config -q && docker compose -f ci/services/docker-compose.yml $(docker compose -f ci/services/docker-compose.yml config --profiles | sed "s/^/--profile /") config -q'
helm() { docker run --rm -v "$PWD:/apps" -w /apps alpine/helm:3 "$@"; }
H='secrets.initAdminPasswordHash=pbkdf2_sha256$100000$00$00'
T="$(mktemp -d)"
P=(--set portal.enabled=true --set-string portal.publicUrl=https://portal.example.org --set-string portal.rpId=portal.example.org)
STEP="Helm lint and template"; step "$STEP" bash -c "$(declare -f helm); set -e
  helm lint deploy/helm/datakilnworks --set-string '$H'
  helm lint deploy/helm/datakilnworks -f ci/kind-values.yaml --set-string '$H'
  helm template dkw deploy/helm/datakilnworks --set-string '$H' > $T/default.yaml
  helm template dkw deploy/helm/datakilnworks -f ci/kind-values.yaml --set-string '$H' > $T/kind.yaml
  helm template dkw deploy/helm/datakilnworks --set-string '$H' --set ingress.enabled=true --set ingress.host=studio.example.org --set networkPolicy.enabled=true > $T/full.yaml
  helm lint deploy/helm/datakilnworks --set-string '$H' ${P[*]}
  helm template dkw deploy/helm/datakilnworks --set-string '$H' --set ingress.enabled=true --set ingress.host=studio.example.org --set networkPolicy.enabled=true ${P[*]} --set-string portal.host=portal.example.org > $T/portal.yaml"
STEP="Rendered manifests are valid Kubernetes objects"; step "$STEP" bash -c "set -e; for f in default kind full portal; do docker run --rm -v $T/\$f.yaml:/r.yaml:ro ghcr.io/yannh/kubeconform:latest -strict -summary -kubernetes-version 1.30.0 /r.yaml; done"
rm -rf "$T"
exit $rc
"""


def kind_path(search=None, rootless=None):
    """PATH for the cluster test (ci/kind-smoke.sh) when it can run here, else None: kind, kubectl and helm must be found (also in
    ~/.local/bin, which a non-interactive ssh session does not have on its PATH) and Docker must not be rootless (kind cannot run there)."""
    if search is None:
        search = [os.path.expanduser("~/.local/bin")] + os.environ.get("PATH", "").split(os.pathsep)
    if rootless is None:
        info = subprocess.run(["docker", "info", "--format", "{{.SecurityOptions}}"], capture_output=True, text=True)
        rootless = info.returncode != 0 or "rootless" in info.stdout
    if rootless:
        return None
    dirs = []
    for tool in KIND_TOOLS:
        d = next((d for d in search if d and os.access(os.path.join(d, tool), os.X_OK)), None)
        if d is None:
            return None
        if d not in dirs:
            dirs.append(d)
    return os.pathsep.join(dirs + [p for p in os.environ.get("PATH", "").split(os.pathsep) if p not in dirs])


def gate_kinds(kpath):
    return GATE_KINDS + (("kind",) if kpath else ())


def _kind_cleanup(job):
    """A stopped cluster test: delete its kind cluster (its node is a container) and the port-forward it started."""
    subprocess.run(["kind", "delete", "cluster", "--name", KIND_CLUSTER], env=job.env, capture_output=True)
    subprocess.run(["pkill", "-f", "kubectl port-forward -n dkw svc/dkw 18891"], capture_output=True)


# Browser tests run in their own network namespace: Chromium aborts every request in flight (net::ERR_NETWORK_CHANGED, "Failed to
# fetch" in the page) whenever the machine's interfaces change, and the other jobs start containers and networks all the time (found
# 2026-12-20: 321 of 840 requests failed in a burst loop while containers started; 0 inside the namespace). pasta gives the test its
# own namespace with the host's listening ports forwarded to its localhost (-T auto: picked up within a second as studios start);
# IPv4 only, and IPv6 switched off before the test starts, or the kernel's link-local address on pasta's own interface is one more
# change a second later (and `localhost` would go to ::1, where the studios do not listen). DKW_UI_NETNS=off: run them as before.
NETNS_IPV6_OFF = 'sysctl -qw net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 && exec "$@"'


def netns_prefix():
    """The command prefix that runs a browser job in its own network namespace, or None (no pasta, refused, DKW_UI_NETNS=off)."""
    if os.environ.get("DKW_UI_NETNS", "").lower() in ("off", "0", "no", "false") or not shutil.which("pasta"):
        return None
    prefix = ["pasta", "--quiet", "--config-net", "--ipv4-only", "-T", "auto", "--", "sh", "-c", NETNS_IPV6_OFF, "netns"]
    try:
        ok = subprocess.run(prefix + ["true"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    return prefix if ok else None


def build_jobs(plan, kinds=DEFAULT_KINDS, network=None, ui=("/usr/bin/python3", {}), kind_path=None, netns=None):
    jobs = []
    base_env = {"PATH": os.path.join(ROOT, "ci", "bin") + os.pathsep + os.environ.get("PATH", ""), "CI_IMAGE": IMAGE,
                "PYTHONUNBUFFERED": "1", "NODE_OPTIONS": "--dns-result-order=ipv4first"}
    net = {"DOCKER_NETWORK": network} if network else {}
    if "static" in kinds:
        jobs.append(Job("static", "checks", ["bash", "-c", STATIC], dict(base_env), frozenset(), TIMEOUTS["static"]))
    for t in plan["tests"]:
        name, services, extras = t["name"], t.get("services", ""), t.get("extras", "")
        if t.get("host"):
            if "host" not in kinds:
                continue
            path = os.path.join(ROOT, "scratch", f"test_{name}.py")
            src = open(path).read() if os.path.exists(path) else ""
            jobs.append(Job("host", name, ["/usr/bin/python3", f"scratch/test_{name}.py"], dict(base_env, **net),
                            frozenset(_ports(src) | _containers(src)), TIMEOUTS["host"], _cleanup, _literals(src)))
            continue
        if "tests" not in kinds:
            continue
        env = dict(base_env, CI_MOUNT_SOURCES="1", CI_CONTAINER_NAME=f"dkwlocal-{name}")
        run = f"ci/run_test.sh {shlex.quote(name)} {shlex.quote(extras)}"
        if services:
            cmd = ["bash", "-c", _with_services(services, f"CI_SERVICES={shlex.quote(services)} CI_SERVICES_UP=0 {run}")]
        else:
            env.update(net)
            cmd = ["bash", "-c", run]
        jobs.append(Job("tests", name, cmd, env, frozenset({"services"} if services else ()), TIMEOUTS["tests"], _cleanup))
    if "ui" in kinds:
        for u in plan["ui"]:
            name, services = u["name"], u.get("services", "")
            path = os.path.join(ROOT, "scratch", f"verify_{name}.py")
            src = open(path).read() if os.path.exists(path) else ""
            res = set(_ports(src)) | _containers(src) | ({"services"} if services else set())
            env = dict(base_env, ARTIFACT_DIR=os.path.join(LOCAL_DIR, "shots", name), **ui[1])
            os.makedirs(env["ARTIFACT_DIR"], exist_ok=True)
            body = f"{shlex.quote(ui[0])} scratch/verify_{shlex.quote(name)}.py"
            if services:
                cmd = ["bash", "-c", _with_services(services, body, u.get("publish", ""))]
            else:
                env.update(net)
                cmd = ["bash", "-c", body]
            jobs.append(Job("ui", name, list(netns or []) + cmd, env, frozenset(res), TIMEOUTS["ui"], _cleanup, _literals(src)))
    if "supply" in kinds:
        sock = f"/run/user/{os.getuid()}/docker.sock"
        extra = {"IMAGE": IMAGE, **net, **({"DOCKER_SOCKET_PATH": sock} if os.path.exists(sock) else {})}
        jobs.append(Job("supply", "pip_audit", ["ci/pip_audit.sh"], dict(base_env, **extra), frozenset(), TIMEOUTS["supply"]))
        jobs.append(Job("supply", "trivy_scan", ["ci/trivy_scan.sh"], dict(base_env, **extra), frozenset(), TIMEOUTS["supply"]))
    if "kind" in kinds and kind_path:
        env = dict(base_env, PATH=os.path.join(ROOT, "ci", "bin") + os.pathsep + kind_path, IMAGE=IMAGE, CLUSTER=KIND_CLUSTER)
        jobs.append(Job("kind", "cluster_smoke", ["bash", "ci/kind-smoke.sh"], env, frozenset({"port:18891", f"kind:{KIND_CLUSTER}"}),
                        TIMEOUTS["kind"], _kind_cleanup))
    return jobs


def select(jobs, patterns=None, failed_from=None):
    out = jobs
    if patterns:
        rx = [re.compile(p) for p in patterns]
        out = [j for j in out if any(r.search(j.name) or r.search(j.key) for r in rx)]
    if failed_from:
        with open(os.path.join(failed_from, "results.json")) as f:
            bad = {(r["kind"], r["name"]) for r in json.load(f) if r["status"] in ("failed", "timeout", "cancelled")}
        out = [j for j in out if (j.kind, j.name) in bad]
    return out


# ----------------------------------------------------------------------------------------------------------------------- gate
# The gate is kept per git TREE, not per commit: a merge commit whose tree is the tested one (development merged into main with
# nothing else) counts as tested. <gate dir>/<tree>.json = {job key: status of its latest run}; <tree>.passed once every job passed.
def _gate_state(gdir, key):
    try:
        return json.load(open(os.path.join(gdir, f"{key}.json")))
    except (OSError, ValueError):
        return {}


def gate_record(gdir, key, rows, jobs):
    """Adds a run's results to the tree's record; True (and the .passed mark) once every job of `jobs` has passed."""
    os.makedirs(gdir, exist_ok=True)
    state = _gate_state(gdir, key)
    state.update({f"{r['kind']}_{r['name']}": r["status"] for r in rows})
    with open(os.path.join(gdir, f"{key}.json"), "w") as f:
        json.dump(state, f, indent=1)
    ok = all(state.get(j.key) == "passed" for j in jobs)
    if ok:
        with open(os.path.join(gdir, f"{key}.passed"), "w") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + f" {len(jobs)} jobs\n")
    return ok


def gate_passed(gdir, key):
    return os.path.exists(os.path.join(gdir, f"{key}.passed"))


def gate_pending(gdir, key, jobs):
    state = _gate_state(gdir, key)
    return [j for j in jobs if state.get(j.key) != "passed"]


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd or ROOT, capture_output=True, text=True)


KIND_PATHS = ("deploy/helm/", "ci/kind-", "ci/smoke_api.py")


def _remove_checkout(src):
    """Removes the gate's checkout. With rootful Docker the test containers leave root-owned files in it (__pycache__, warehouses),
    which only a container can delete."""
    _git("worktree", "remove", "--force", src)
    if os.path.exists(src):
        subprocess.run(["rm", "-rf", src], capture_output=True)
    if os.path.exists(src):
        parent, name = os.path.split(src)
        subprocess.run(["docker", "run", "--rm", "-v", f"{parent}:/w", "--entrypoint", "rm", IMAGE, "-rf", f"/w/{name}"],
                       capture_output=True)
    _git("worktree", "prune")
    return not os.path.exists(src)


# ----------------------------------------------------------------------------------------------------------------------- main
def _fmt(sec):
    return f"{int(sec // 60)}m{int(sec % 60):02d}s"


def _image_warning():
    try:
        created = subprocess.run(["docker", "image", "inspect", "-f", "{{.Created}}", IMAGE], capture_output=True, text=True).stdout.strip()
    except Exception:
        created = ""
    if not created:
        return f"the image {IMAGE} does not exist: run with --build"
    from datetime import datetime
    made = datetime.fromisoformat(re.sub(r"\.\d+", "", created).replace("Z", "+00:00")).timestamp()
    newer = [p for p in ("Dockerfile", "requirements.txt", "requirements-lock.txt", "config/00_dkw_shim.py")
             if os.path.exists(os.path.join(ROOT, p)) and os.path.getmtime(os.path.join(ROOT, p)) > made]
    return f"the image {IMAGE} is older than {', '.join(newer)}: run with --build to test those changes" if newer else ""


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("-j", "--jobs", type=int, default=3)
    ap.add_argument("-k", dest="patterns", action="append", help="regular expression on the job name (repeatable)")
    ap.add_argument("--only", help="kinds, comma-separated: static, tests, host, ui, supply, kind")
    ap.add_argument("--failed", action="store_true", help="the jobs that did not pass in the last run")
    ap.add_argument("--build", action="store_true", help=f"docker build -t {IMAGE} . first")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--min-free-gb", type=float, default=4.0)
    ap.add_argument("--ui-retries", type=int, default=1,
                    help="a failed browser test runs again this many times (default 1); one that passes then is listed as flaky")
    ap.add_argument("--ui-jobs", type=int, default=3,
                    help="at most this many browser tests at once (their fixed waits time out on a busy machine; default 3)")
    ap.add_argument("--gate", nargs="?", const="HEAD", metavar="REF",
                    help="test the COMMITTED tree of REF (default HEAD) in a clean checkout, every kind incl. supply chain; "
                         "a run continues where the last one for that tree stopped")
    ap.add_argument("--check", metavar="REF", help="exit 0 when the tree of REF has passed the gate, else 1")
    a = ap.parse_args(argv)
    gdir = os.path.join(LOCAL_DIR, "gate")
    if a.check:
        r = _git("rev-parse", f"{a.check}^{{tree}}")
        if r.returncode:
            ap.error(f"unknown ref {a.check}")
        ok = gate_passed(gdir, r.stdout.strip())
        print(f"{a.check}: {'passed the local gate' if ok else 'has NOT passed the local gate'}")
        return 0 if ok else 1
    if a.gate:
        return _gate(a, gdir)

    kinds = tuple(k.strip() for k in a.only.split(",")) if a.only else DEFAULT_KINDS
    unknown = set(kinds) - set(DEFAULT_KINDS) - {"supply", "kind"}
    if unknown:
        ap.error(f"unknown kind(s): {', '.join(sorted(unknown))}")
    network = os.environ.get("DOCKER_NETWORK")
    if network is None and subprocess.run(["docker", "network", "inspect", "datakilnworks_default"], capture_output=True).returncode == 0:
        network = "datakilnworks_default"
    plan = json.load(open(os.path.join(ROOT, "ci", "plan.json")))
    local = LOCAL_DIR
    last = os.path.join(local, "last")
    ui = prepare_ui_python() if "ui" in kinds and not a.list else ("/usr/bin/python3", {})
    kpath = kind_path() if "kind" in kinds else None
    if "kind" in kinds and not kpath:
        print("the cluster test needs kind, kubectl and helm (PATH or ~/.local/bin) and Docker that is not rootless: not run here")
    netns = netns_prefix() if "ui" in kinds and not a.list else None
    if "ui" in kinds and not a.list:
        print("browser tests: own network namespace (pasta)" if netns else
              "browser tests: NOT in their own network namespace (no working pasta, or DKW_UI_NETNS=off): other jobs' containers can "
              "abort their requests (Failed to fetch)")
    jobs = build_jobs(plan, kinds, network, ui, kind_path=kpath, netns=netns)
    if a.failed and not os.path.exists(os.path.join(last, "results.json")):
        ap.error("no earlier run (ci/.local/last/results.json)")
    jobs = select(jobs, a.patterns, last if a.failed else None)
    # longest first (by the last run's durations), so the slow ones do not end up alone at the end
    try:
        took = {(r["kind"], r["name"]): r["seconds"] for r in json.load(open(os.path.join(last, "results.json")))}
    except (OSError, ValueError):
        took = {}
    jobs.sort(key=lambda j: (j.kind != "static", -took.get((j.kind, j.name), 600)))

    if a.list:
        for j in jobs:
            print(f"{j.kind:7} {j.name:40} {' '.join(sorted(j.resources))}")
        print(f"{len(jobs)} job(s)" + ("" if "supply" in kinds else "; not run unless asked: the cluster test (--only kind) and the "
                                       "supply chain (--only supply); --gate runs both (the cluster test where kind can run)"))
        return 0
    if not jobs:
        print("nothing selected")
        return 0
    return _execute(jobs, a, network)


def _execute(jobs, a, network, gate=None):
    """Runs the jobs (after an optional --build) and prints the summary; gate = (gate dir, tree, all gate jobs) records the run."""
    local = LOCAL_DIR
    last = os.path.join(local, "last")
    if os.path.exists(os.path.join(ROOT, "ci", "services", "out", ".lock")) and any("services" in j.resources for j in jobs):
        print("the test services stack (dkwci) is already up: stop it with ci/services/down.sh first")
        return 2

    if a.build and not gate:
        print(f"building {IMAGE} ...", flush=True)
        if subprocess.run(["docker", "build", "-q", "-t", IMAGE, "."], cwd=ROOT).returncode != 0:
            print("the image did not build")
            return 1
    elif not gate and any(j.kind in ("tests", "host", "ui", "static") for j in jobs):
        w = _image_warning()
        if w:
            print("warning:", w)

    run = os.path.join(local, time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(run, exist_ok=True)
    try:
        if os.path.islink(last) or os.path.exists(last):
            os.remove(last)
        os.symlink(os.path.basename(run), last)
    except OSError:
        pass
    remember_docker_state()
    subprocess.run(["bash", "-c", f"ci/print_versions.sh > {shlex.quote(os.path.join(run, 'versions.txt'))} 2>&1"], cwd=ROOT,
                   env=dict(os.environ, IMAGE=IMAGE))
    print(f"{len(jobs)} job(s), {a.jobs} at a time; logs in {os.path.relpath(run, REPO)}" + (f"; network {network}" if network else ""), flush=True)

    started = time.time()
    rows = []

    def say(r, job_or_n, total):
        if r is None:
            what = f"{total}: again" if isinstance(total, str) else "start"
            print(f"   {what} {job_or_n.kind} {job_or_n.name}", flush=True)
            return
        mark = {"passed": "PASS", "failed": "FAIL", "timeout": "TIME", "cancelled": "STOP"}[r.status]
        print(f"[{job_or_n:>3}/{total}] {mark} {r.job.kind} {r.job.name} ({_fmt(r.seconds)})", flush=True)
        if r.status != "passed":
            for l in r.fail_lines[:5]:
                print(f"          {l[:200]}")
            print(f"          log: {os.path.relpath(r.log, REPO)}", flush=True)

    def record(r):
        rows.append({"kind": r.job.kind, "name": r.job.name, "status": r.status, "seconds": round(r.seconds, 1),
                     "log": os.path.relpath(r.log, REPO), "fail_lines": r.fail_lines, "attempts": r.attempts})
        with open(os.path.join(run, "results.json"), "w") as f:
            json.dump(rows, f, indent=1)

    cancelled = False
    try:
        run_jobs(jobs, a.jobs, run, say=say, min_free_gb=a.min_free_gb, start_gap=5.0, on_result=record, limits={"ui": a.ui_jobs},
                 retry={"ui": a.ui_retries})
    except KeyboardInterrupt:
        cancelled = True
    done = {(r["kind"], r["name"]) for r in rows}
    for j in jobs:
        if (j.kind, j.name) not in done:
            rows.append({"kind": j.kind, "name": j.name, "status": "cancelled", "seconds": 0, "log": "", "fail_lines": []})
    with open(os.path.join(run, "results.json"), "w") as f:
        json.dump(rows, f, indent=1)
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("passed", "failed", "timeout", "cancelled")}
    lines = [f"{counts['passed']} passed, {counts['failed']} failed, {counts['timeout']} out of time, {counts['cancelled']} not run"
             f" in {_fmt(time.time() - started)}" + (" (stopped with Ctrl+C)" if cancelled else "")]
    lines += [f"  {r['status']:9} {r['kind']} {r['name']}  {r['log']}" for r in rows if r["status"] != "passed"]
    flaky = [r for r in rows if r["status"] == "passed" and r.get("attempts", 1) > 1]
    if flaky:
        lines.append(f"passed on the second try ({len(flaky)}; the failed try's log is <name>.try1.log):")
        lines += [f"  flaky     {r['kind']} {r['name']}  {r['log'].replace('.log', '.try1.log')}" for r in flaky]
    if any(r["status"] != "passed" for r in rows) and not gate:
        lines.append("again only these: ci/run_local.py --failed")
    if gate:
        gdir, key, all_jobs, label = gate
        if gate_record(gdir, key, rows, all_jobs):
            lines.append(f"{label} PASSED the local gate (all {len(all_jobs)} jobs): a pull request / merge of it to main is safe")
        else:
            left = len(gate_pending(gdir, key, all_jobs))
            lines.append(f"{label} has not passed the local gate yet: {left} job(s) left; `ci/run_local.py --gate {label}` runs only those")
    open(os.path.join(run, "summary.txt"), "w").write("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines))
    return 0 if all(r["status"] == "passed" for r in rows) else 1


def _gate(a, gdir):
    global ROOT
    ref = a.gate
    sha = _git("rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()
    if not sha:
        print(f"unknown ref {ref}")
        return 2
    key = _git("rev-parse", f"{sha}^{{tree}}").stdout.strip()
    label = f"{ref} ({sha[:9]})"
    if gate_passed(gdir, key):
        print(f"{label} has already passed the local gate")
        return 0
    if a.list:
        plan = json.loads(_git("show", f"{sha}:ci/plan.json").stdout)
        kp = kind_path()
        pend = select(gate_pending(gdir, key, build_jobs(plan, gate_kinds(kp), kind_path=kp)), a.patterns)
        for j in pend:
            print(f"{j.kind:7} {j.name}")
        print(f"gate for {label}: {len(pend)} job(s) still to pass")
        return 0
    if _git("status", "--porcelain", "--untracked-files=no").stdout.strip() and ref == "HEAD":
        print("note: uncommitted changes are not part of the gate (it tests the commit)")
    if os.path.exists(os.path.join(ROOT, "ci", "services", "out", ".lock")):
        print("the test services stack (dkwci) is already up: stop it with ci/services/down.sh first")
        return 2
    kpath = kind_path()
    base = _git("merge-base", "origin/main", sha).stdout.strip()
    if not kpath and base and any(p.startswith(KIND_PATHS) for p in _git("diff", "--name-only", base, sha).stdout.split()):
        print("note: this change touches the Helm chart or the cluster test, which cannot run on this machine (kind, kubectl and helm "
              "are needed, and Docker that is not rootless): run the gate where it can (ci/gate_remote.py) or GitHub's CI "
              "(gh workflow run ci.yml --ref <branch>)")
    src = os.path.join(LOCAL_DIR, "gate-src")
    if not _remove_checkout(src):
        print(f"could not remove the previous checkout {src}")
        return 2
    r = _git("worktree", "add", "--detach", src, sha)
    if r.returncode:
        print("could not check out", ref, r.stderr.strip())
        return 2
    try:
        print(f"building {IMAGE} from {label} ...", flush=True)
        if subprocess.run(["docker", "build", "-q", "-t", IMAGE, "."], cwd=src, stdout=subprocess.DEVNULL).returncode != 0:
            print("the image did not build")
            return 1
        ROOT = src
        network = os.environ.get("DOCKER_NETWORK")
        if network is None and subprocess.run(["docker", "network", "inspect", "datakilnworks_default"], capture_output=True).returncode == 0:
            network = "datakilnworks_default"
        plan = json.load(open(os.path.join(src, "ci", "plan.json")))
        netns = netns_prefix()
        print("browser tests: own network namespace (pasta)" if netns else
              "browser tests: NOT in their own network namespace (no working pasta, or DKW_UI_NETNS=off): other jobs' containers can "
              "abort their requests (Failed to fetch)")
        all_jobs = build_jobs(plan, gate_kinds(kpath), network, prepare_ui_python(), kind_path=kpath, netns=netns)
        jobs = select(gate_pending(gdir, key, all_jobs), a.patterns)
        try:
            took = {(r["kind"], r["name"]): r["seconds"] for r in json.load(open(os.path.join(LOCAL_DIR, "last", "results.json")))}
        except (OSError, ValueError):
            took = {}
        jobs.sort(key=lambda j: (j.kind != "static", -took.get((j.kind, j.name), 600)))
        print(f"gate for {label}: {len(jobs)} of {len(all_jobs)} job(s) still to pass", flush=True)
        return _execute(jobs, a, network, gate=(gdir, key, all_jobs, ref))
    finally:
        ROOT = REPO
        _remove_checkout(src)


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    # Ctrl+C and a plain kill stop every running job with what it started (a shell that starts this in the background would
    # otherwise hand it an ignored SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, _interrupt)
    sys.exit(main())
