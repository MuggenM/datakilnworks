#!/usr/bin/env python3
"""Starts the local gate (ci/run_local.py --gate) on another machine over SSH and follows it until it ends: a machine with more cores
runs the 157 jobs in ~20 minutes. It gates what ORIGIN has, so push first; the gate's records stay on that machine.

    ci/gate_remote.py                    gate origin/development there and follow it (exit 0 = passed)
    ci/gate_remote.py dependabot/pip/x   another branch (a Dependabot pull request)
    ci/gate_remote.py --detach           start it and return; later: --follow, --status
    ci/gate_remote.py --check [REF]      exit 0 when origin/REF has passed the gate there
    ci/gate_remote.py -j 10              jobs at once there (default 10; at most 3 browser tests among them, run_local's default)

Before it starts a gate it checks the machine's free memory (MemAvailable): below --min-free-gb (DKW_GATE_MIN_FREE_GB, default 48) it
refuses and names the biggest programs there. A model server holding the memory failed 4 jobs of one run (Ray out of memory, the kind
cluster, two browser tests losing their studio); --min-free-gb 0 skips the check.

The machine: --host, else DKW_GATE_HOST, else the first line of ci/.local/gate-host (git-ignored), an SSH name from ~/.ssh/config.
It needs Docker (rootful is fine), git, python3 and, once, Chromium's system packages (ci/README.md). The checkout there
(--dir, default ~/datakilnworks-ci) is cloned from origin on the first run and moved to origin/REF on every run: do not work in it.
Ctrl+C while following leaves the gate running there."""
import argparse, os, re, shlex, subprocess, sys, time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST_FILE = os.path.join(REPO, "ci", ".local", "gate-host")
DEFAULT_DIR = "~/datakilnworks-ci"


def valid_host(h):
    return bool(h) and re.fullmatch(r"(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]*", h) is not None


def valid_ref(r):
    return bool(r) and ".." not in r and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", r) is not None


def resolve_host(arg, env=os.environ, path=HOST_FILE):
    if arg:
        return arg
    if env.get("DKW_GATE_HOST"):
        return env["DKW_GATE_HOST"]
    try:
        return open(path).readline().strip() or None
    except OSError:
        return None


def push_problem(ref, local, remote):
    """Why origin/<ref> is not what should be gated, or None."""
    if remote is None:
        return f"origin has no branch {ref}: push it first"
    if local and local != remote:
        return f"your {ref} ({local[:9]}) is not what origin has ({remote[:9]}): push first (the gate tests what origin has)"
    return None


DEFAULT_MIN_FREE_GB = 48


def min_free_gb(env=os.environ):
    try:
        return max(0, int(env.get("DKW_GATE_MIN_FREE_GB", DEFAULT_MIN_FREE_GB)))
    except ValueError:
        return DEFAULT_MIN_FREE_GB


def memory_problem(meminfo, top, min_gb):
    """A message when the machine has less than `min_gb` GB available (from /proc/meminfo's text), else None. `top` is
    `ps -eo rss,comm --sort=-rss` output, for naming what holds the memory. An unreadable answer never blocks the gate."""
    if not min_gb:
        return None
    m = re.search(r"^MemAvailable:\s+(\d+)\s*kB", meminfo or "", re.M)
    if not m:
        return None
    free = int(m.group(1)) / (1024 * 1024)
    if free >= min_gb:
        return None
    big = []
    for line in (top or "").splitlines()[1:]:
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) >= 1024 * 1024:   # 1 GB or more
            big.append(f"{parts[1].strip()} ({int(parts[0]) / (1024 * 1024):.0f} GB)")
    held = (" The biggest programs there: " + ", ".join(big[:5]) + ".") if big else ""
    return (f"Only {free:.0f} GB of memory is free on the gate machine; the gate needs {min_gb} GB.{held} "
            f"Stop what holds it (a model server?) and run this again, or pass --min-free-gb 0 to start anyway.")


def free_memory_problem(host, min_gb):
    if not min_gb:
        return None
    r = _ssh(host, "cat /proc/meminfo; echo ---DKW---; ps -eo rss,comm --sort=-rss | head -8", capture_output=True)
    if r.returncode:
        return None
    meminfo, _, top = (r.stdout or "").partition("---DKW---")
    return memory_problem(meminfo, top.strip("\n"), min_gb)


def _qdir(d):
    return '"$HOME"/' + shlex.quote(d[2:]) if d.startswith("~/") else shlex.quote(d)


def start_script(ref, folder, url, jobs):
    r = shlex.quote(f"origin/{ref}")
    return f"""set -e
D={_qdir(folder)}
[ -d "$D/.git" ] || git clone -q {shlex.quote(url)} "$D"
cd "$D"
mkdir -p ci/.local
if [ -f ci/.local/gate.pid ] && kill -0 "$(cat ci/.local/gate.pid)" 2>/dev/null; then
  echo "a gate is already running on $(hostname): ci/gate_remote.py --follow"; exit 3
fi
git fetch -q --prune origin
git checkout -q --force --detach {r}
if python3 ci/run_local.py --check {r} >/dev/null 2>&1; then python3 ci/run_local.py --check {r}; exit 10; fi
setsid nohup python3 ci/run_local.py --gate {r} -j {int(jobs)} > ci/.local/gate.out 2>&1 < /dev/null &
echo $! > ci/.local/gate.pid
echo "started on $(hostname): gate for {r} ($(git rev-parse --short HEAD)), {int(jobs)} jobs at once"
"""


def _ssh(host, script, **kw):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host, "bash", "-s"], input=script, text=True, **kw)


def follow(host, folder, every=20):
    off = 0
    d = _qdir(folder)
    try:
        while True:
            r = _ssh(host, f"""cd {d} || exit 2
f=ci/.local/gate.out; s=$(stat -c %s "$f" 2>/dev/null || echo 0); run=0
[ -f ci/.local/gate.pid ] && kill -0 "$(cat ci/.local/gate.pid)" 2>/dev/null && run=1
echo "$s $run"; tail -c +{off + 1} "$f" 2>/dev/null | head -c $((s - {off}))""", capture_output=True)
            if r.returncode:
                print(f"could not reach {host}: {r.stderr.strip()[-200:]}", file=sys.stderr)
                time.sleep(every)
                continue
            head, _, body = r.stdout.partition("\n")
            size, running = (int(x) for x in head.split())
            if size < off:          # a new gate started: from its beginning
                off = 0
                continue
            if body:
                sys.stdout.write(body)
                sys.stdout.flush()
            off = size
            if not running:
                return
            time.sleep(every)
    except KeyboardInterrupt:
        print(f"\nstopped following; the gate keeps running on {host}: ci/gate_remote.py --follow")
        raise SystemExit(130)


def remote_check(host, folder, ref):
    r = shlex.quote(f"origin/{ref}")
    return _ssh(host, f"cd {_qdir(folder)} && git fetch -q origin && python3 ci/run_local.py --check {r}").returncode


def _git(*a):
    r = subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("ref", nargs="?", default="development", help="branch on origin (default development)")
    ap.add_argument("--host")
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("-j", "--jobs", type=int, default=10)
    ap.add_argument("--min-free-gb", type=int, default=None, help=f"refuse to start below this much free memory there (default "
                    f"DKW_GATE_MIN_FREE_GB or {DEFAULT_MIN_FREE_GB}; 0 = no check)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--detach", action="store_true", help="start and return")
    g.add_argument("--follow", action="store_true", help="follow the gate running there")
    g.add_argument("--status", action="store_true", help="is one running, and the end of its output")
    g.add_argument("--check", action="store_true", help="exit 0 when origin/REF has passed the gate there")
    a = ap.parse_args(argv)

    host = resolve_host(a.host)
    if not host:
        ap.error("no machine: --host, DKW_GATE_HOST or ci/.local/gate-host")
    if not valid_host(host):
        ap.error(f"not a plain SSH name: {host!r}")
    if not valid_ref(a.ref):
        ap.error(f"not a plain branch name: {a.ref!r}")

    if a.check:
        return remote_check(host, a.dir, a.ref)
    if a.status:
        return _ssh(host, f"""cd {_qdir(a.dir)} || exit 2
if [ -f ci/.local/gate.pid ] && kill -0 "$(cat ci/.local/gate.pid)" 2>/dev/null; then echo "a gate is running on $(hostname)"; else echo "no gate running on $(hostname)"; fi
tail -n 15 ci/.local/gate.out 2>/dev/null""").returncode
    if a.follow:
        follow(host, a.dir)
        return remote_check(host, a.dir, a.ref)

    subprocess.run(["git", "fetch", "-q", "origin"], cwd=REPO)
    problem = push_problem(a.ref, _git("rev-parse", "--verify", "-q", f"refs/heads/{a.ref}"),
                           _git("rev-parse", "--verify", "-q", f"refs/remotes/origin/{a.ref}"))
    if problem:
        print(problem)
        return 2
    low = free_memory_problem(host, min_free_gb() if a.min_free_gb is None else max(0, a.min_free_gb))
    if low:
        print(low)
        return 3
    url = _git("remote", "get-url", "origin") or ""
    url = re.sub(r"^git@github\.com:", "https://github.com/", url)
    r = _ssh(host, start_script(a.ref, a.dir, url, a.jobs))
    if r.returncode == 10:          # that tree has passed already
        return 0
    if r.returncode:
        return r.returncode
    if a.detach:
        print("follow it: ci/gate_remote.py --follow")
        return 0
    time.sleep(3)
    follow(host, a.dir)
    return remote_check(host, a.dir, a.ref)


if __name__ == "__main__":
    sys.exit(main())
