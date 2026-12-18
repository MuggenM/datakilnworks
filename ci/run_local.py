#!/usr/bin/env python3
"""Runs the CI jobs of ci/plan.json on this machine instead of GitHub: the static checks, the tests in the image, the host tests and the
browser tests, a few at a time. GitHub stays the gate before main; this is for checking a change before pushing it.

    ci/run_local.py                      everything (static, tests, host, ui)
    ci/run_local.py -k notebook -k csp   only jobs whose name matches one of the patterns (regular expressions)
    ci/run_local.py --only ui            only one kind (static, tests, host, ui, supply; comma-separated)
    ci/run_local.py --failed             again the jobs that failed or ran out of time in the last run
    ci/run_local.py --build              build the image first (needed after a Dockerfile / requirements / shim change)
    ci/run_local.py --list               show what would run, and what each job holds

What differs from GitHub:
- The jobs test the WORKING TREE (uncommitted changes included): image tests mount ./web, ./docs, ./model_runner and ./pg_gateway
  (CI_MOUNT_SOURCES=1), the browser tests mount ./web themselves. The image is the existing `localspark-lakehouse-notebook` (the dev
  stack's tag, `docker compose build` makes the same one); the runner warns when it is older than the files it is built from.
- Jobs run side by side (--jobs, default 3), but two jobs that publish the same host port, or that both use the test services stack
  (ci/services, project dkwci), never run at the same time. A new job starts only while --min-free-gb (default 4) of memory is free
  (or when nothing else runs), and at most one every 5 s.
- Not run: the kind cluster test (kind does not run on this machine: rootless Docker), and the supply-chain scans unless --only supply.
- A job that runs past its limit (as on GitHub: 15 / 25 / 30 min), or every running job on Ctrl+C, is stopped with everything it
  started: its process group, its containers and networks (the names its script spells out that did not exist when the run began),
  and the services stack when it held it.

Logs go to ci/.local/<time>/ (git-ignored; ci/.local/last points to the newest): one file per job, results.json, summary.txt.
Environment: DOCKER_NETWORK (default datakilnworks_default when that network exists: a plain `docker run` here has no internet),
UI_SLOW (scales the browser scripts' fixed waits; unset = 1), CI_IMAGE (default localspark-lakehouse-notebook)."""
import argparse, json, os, re, shlex, signal, subprocess, sys, threading, time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = os.environ.get("CI_IMAGE", "localspark-lakehouse-notebook")
DEFAULT_KINDS = ("static", "tests", "host", "ui")
TIMEOUTS = {"static": 15 * 60, "tests": 25 * 60, "host": 25 * 60, "ui": 30 * 60, "supply": 30 * 60}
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
             on_result: Optional[Callable] = None, stop_event: Optional[threading.Event] = None):
    """Runs the jobs, at most `parallel` at once, never two that share a resource, a new one only while `min_free_gb` is free (or when
    none runs) and `start_gap` s after the previous start. Returns the results in the order the jobs finished."""
    os.makedirs(outdir, exist_ok=True)
    pending = list(jobs)
    running = {}            # Job -> (Popen, started, logfile)
    held = set()
    results = []
    last_start = 0.0
    total = len(jobs)

    def finish(job, status):
        proc, started, logf = running.pop(job)
        logf.close()
        held.difference_update(job.resources)
        r = Result(job, status, time.time() - started, logf.name, [] if status == "passed" else _fail_lines(logf.name))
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
                job = next((j for j in pending if not (j.resources & held)), None)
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


_BEFORE = {"containers": set(), "networks": set()}


def _docker_names(what):
    cmd = ["docker", "ps", "-a", "--format", "{{.Names}}"] if what == "containers" else ["docker", "network", "ls", "--format", "{{.Name}}"]
    try:
        return set(subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.split())
    except Exception:
        return set()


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


def build_jobs(plan, kinds=DEFAULT_KINDS, network=None):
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
                            frozenset(_ports(src)), TIMEOUTS["host"], _cleanup, _literals(src)))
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
            res = set(_ports(src)) | ({"services"} if services else set())
            env = dict(base_env, ARTIFACT_DIR=os.path.join("ci", ".local", "shots", name))
            body = f"/usr/bin/python3 scratch/verify_{shlex.quote(name)}.py"
            if services:
                cmd = ["bash", "-c", _with_services(services, body, u.get("publish", ""))]
            else:
                env.update(net)
                cmd = ["bash", "-c", body]
            jobs.append(Job("ui", name, cmd, env, frozenset(res), TIMEOUTS["ui"], _cleanup, _literals(src)))
    if "supply" in kinds:
        sock = f"/run/user/{os.getuid()}/docker.sock"
        extra = {"IMAGE": IMAGE, **net, **({"DOCKER_SOCKET_PATH": sock} if os.path.exists(sock) else {})}
        jobs.append(Job("supply", "pip_audit", ["ci/pip_audit.sh"], dict(base_env, **extra), frozenset(), TIMEOUTS["supply"]))
        jobs.append(Job("supply", "trivy_scan", ["ci/trivy_scan.sh"], dict(base_env, **extra), frozenset(), TIMEOUTS["supply"]))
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
    ap.add_argument("--only", help="kinds, comma-separated: static, tests, host, ui, supply")
    ap.add_argument("--failed", action="store_true", help="the jobs that did not pass in the last run")
    ap.add_argument("--build", action="store_true", help=f"docker build -t {IMAGE} . first")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--min-free-gb", type=float, default=4.0)
    a = ap.parse_args(argv)

    kinds = tuple(k.strip() for k in a.only.split(",")) if a.only else DEFAULT_KINDS
    unknown = set(kinds) - set(DEFAULT_KINDS) - {"supply"}
    if unknown:
        ap.error(f"unknown kind(s): {', '.join(sorted(unknown))}")
    network = os.environ.get("DOCKER_NETWORK")
    if network is None and subprocess.run(["docker", "network", "inspect", "datakilnworks_default"], capture_output=True).returncode == 0:
        network = "datakilnworks_default"
    plan = json.load(open(os.path.join(ROOT, "ci", "plan.json")))
    local = os.path.join(ROOT, "ci", ".local")
    last = os.path.join(local, "last")
    jobs = build_jobs(plan, kinds, network)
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
        print(f"{len(jobs)} job(s)" + ("" if "supply" in kinds else "; not run locally: kind (ci/kind-smoke.sh needs a machine where kind runs), "
                                       "supply chain (--only supply)"))
        return 0
    if not jobs:
        print("nothing selected")
        return 0
    if os.path.exists(os.path.join(ROOT, "ci", "services", "out", ".lock")) and any("services" in j.resources for j in jobs):
        print("the test services stack (dkwci) is already up: stop it with ci/services/down.sh first")
        return 2

    if a.build:
        print(f"building {IMAGE} ...", flush=True)
        if subprocess.run(["docker", "build", "-q", "-t", IMAGE, "."], cwd=ROOT).returncode != 0:
            print("the image did not build")
            return 1
    elif any(j.kind in ("tests", "host", "ui", "static") for j in jobs):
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
    print(f"{len(jobs)} job(s), {a.jobs} at a time; logs in {os.path.relpath(run, ROOT)}" + (f"; network {network}" if network else ""), flush=True)

    started = time.time()
    rows = []

    def say(r, job_or_n, total):
        if r is None:
            print(f"   start {job_or_n.kind} {job_or_n.name}", flush=True)
            return
        mark = {"passed": "PASS", "failed": "FAIL", "timeout": "TIME", "cancelled": "STOP"}[r.status]
        print(f"[{job_or_n:>3}/{total}] {mark} {r.job.kind} {r.job.name} ({_fmt(r.seconds)})", flush=True)
        if r.status != "passed":
            for l in r.fail_lines[:5]:
                print(f"          {l[:200]}")
            print(f"          log: {os.path.relpath(r.log, ROOT)}", flush=True)

    def record(r):
        rows.append({"kind": r.job.kind, "name": r.job.name, "status": r.status, "seconds": round(r.seconds, 1),
                     "log": os.path.relpath(r.log, ROOT), "fail_lines": r.fail_lines})
        with open(os.path.join(run, "results.json"), "w") as f:
            json.dump(rows, f, indent=1)

    cancelled = False
    try:
        run_jobs(jobs, a.jobs, run, say=say, min_free_gb=a.min_free_gb, start_gap=5.0, on_result=record)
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
    if any(r["status"] != "passed" for r in rows):
        lines.append("again only these: ci/run_local.py --failed")
    open(os.path.join(run, "summary.txt"), "w").write("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines))
    return 0 if all(r["status"] == "passed" for r in rows) else 1


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    # Ctrl+C and a plain kill stop every running job with what it started (a shell that starts this in the background would
    # otherwise hand it an ignored SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, _interrupt)
    sys.exit(main())
