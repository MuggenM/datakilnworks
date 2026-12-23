#!/usr/bin/env python3
"""Tests ci/run_local.py (the local CI runner) without Docker: the scheduler with small shell jobs, and the job list built from the real
ci/plan.json. Run: python3 ci/test_run_local.py (static CI job)."""
import collections, json, os, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_local as rl  # noqa: E402

FAIL = []
def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:300]}" if detail and not cond else ""))
    if not cond: FAIL.append(name)

tmp = tempfile.mkdtemp()
def job(name, script, resources=(), timeout=60, cleanup=None):
    return rl.Job(kind="tests", name=name, cmd=["bash", "-c", script], resources=frozenset(resources), timeout=timeout, cleanup=cleanup)
quiet = lambda *a, **k: None

print("scheduler")
t = time.time()
res = rl.run_jobs([job(f"p{i}", "sleep 1") for i in range(3)], parallel=3, outdir=tmp, say=quiet)
check("jobs run side by side", time.time() - t < 2.5 and all(r.status == "passed" for r in res), (time.time() - t, [r.status for r in res]))

stamp = os.path.join(tmp, "stamps")
open(stamp, "w").close()
w = lambda n: f"echo start {n} $(date +%s.%N) >> {stamp}; sleep 1; echo end {n} $(date +%s.%N) >> {stamp}"
res = rl.run_jobs([job("a", w("a"), ["port:8117"]), job("b", w("b"), ["port:8117"]), job("c", w("c"), ["services"])],
                  parallel=3, outdir=tmp, say=quiet)
ev = {(l.split()[0], l.split()[1]): float(l.split()[2]) for l in open(stamp)}
overlap = ev[("start", "b")] < ev[("end", "a")] and ev[("start", "a")] < ev[("end", "b")]
check("two jobs that need the same port never run together", not overlap, ev)
check("...while a job needing something else runs alongside", ev[("start", "c")] < max(ev[("end", "a")], ev[("end", "b")]), ev)

res = rl.run_jobs([job("bad", "echo ok line; echo '  [FAIL] something broke -> x'; exit 1")], parallel=1, outdir=tmp, say=quiet)
check("a failing job is failed", res[0].status == "failed", res[0].status)
check("...and its [FAIL] lines are kept", any("something broke" in l for l in res[0].fail_lines), res[0].fail_lines)
check("...and its output is in its log file", "ok line" in open(res[0].log).read())
res = rl.run_jobs([job("crash", "exit 3")], parallel=1, outdir=tmp, say=quiet)
check("a job that exits non-zero without [FAIL] lines is failed too", res[0].status == "failed")

cleaned = []
marker = os.path.join(tmp, "child_alive")
t = time.time()
res = rl.run_jobs([job("slow", f"(sleep 3; touch {marker}) & sleep 30", timeout=1, cleanup=lambda j: cleaned.append(j.name))],
                  parallel=1, outdir=tmp, say=quiet)
check("a job past its time limit is stopped", res[0].status == "timeout" and time.time() - t < 6, (res[0].status, time.time() - t))
time.sleep(3)
check("...with everything it started", not os.path.exists(marker))
check("...and its cleanup runs", cleaned == ["slow"], cleaned)

t = time.time()
res = rl.run_jobs([job(f"m{i}", "sleep 1") for i in range(3)], parallel=3, outdir=tmp, say=quiet, min_free_gb=4, mem_available=lambda: 1.0)
check("with too little free memory jobs run one at a time (never none)", time.time() - t >= 2.9 and all(r.status == "passed" for r in res), time.time() - t)

print("the job list from ci/plan.json")
plan = json.load(open(os.path.join(rl.ROOT, "ci", "plan.json")))
jobs = rl.build_jobs(plan, kinds=rl.DEFAULT_KINDS)
by = {}
for j in jobs: by.setdefault(j.kind, []).append(j)
n_host = sum(1 for x in plan["tests"] if x.get("host"))
check("one static job", len(by.get("static", [])) == 1, len(by.get("static", [])))
check("every image test", len(by.get("tests", [])) == len(plan["tests"]) - n_host, len(by.get("tests", [])))
check("every host test", len(by.get("host", [])) == n_host, len(by.get("host", [])))
check("every browser test", len(by.get("ui", [])) == len(plan["ui"]), len(by.get("ui", [])))
check("no kind or supply-chain job unless asked", "kind" not in by and "supply" not in by)
find = lambda kind, name: next(j for j in jobs if j.kind == kind and j.name == name)
check("a browser test on port 8117 holds that port", "port:8117" in find("ui", "jobs_graph_ui").resources, find("ui", "jobs_graph_ui").resources)
check("a browser test holds its studio container's name", "container:gpui" in find("ui", "grant_user_picker_ui").resources, find("ui", "grant_user_picker_ui").resources)
check("...found in each way a script names one", rl._containers('Studio("aa1", {}); _ui_studio.self_started("bb2", 8100); ["docker", "run", "--name", "cc3"]')
      == {"container:aa1", "container:bb2", "container:cc3"}, rl._containers('Studio("aa1"); self_started("bb2", 8100); "--name", "cc3"'))
_held = collections.Counter(r for j in jobs if j.kind in ("ui", "host") for r in j.resources if r.startswith("container:"))
_names = {}
for j in jobs:
    for r in j.resources:
        if r.startswith("container:"):
            _names.setdefault(r, []).append(j.name)
check("no two browser or host tests start a container of the same name (one removes the other's at start)",
      not [n for n, c in _held.items() if c > 1], {n: _names[n] for n, c in _held.items() if c > 1})
check("a test on the services stack holds the stack", "services" in find("tests", "ldap_auth").resources)
check("...and so does a browser test on it", "services" in find("ui", "git_sync_ui").resources)
check("an image test without services holds nothing", not find("tests", "sql_ddl").resources, find("tests", "sql_ddl").resources)
check("image tests use the working tree", find("tests", "sql_ddl").env.get("CI_MOUNT_SOURCES") == "1")
check("image tests get a container name to remove", find("tests", "sql_ddl").env.get("CI_CONTAINER_NAME", "").startswith("dkwlocal-"))
check("a pattern selects jobs", [j.name for j in rl.select(jobs, patterns=["^sql_ddl$"])] == ["sql_ddl"])

print("--failed")
run = os.path.join(tmp, "run1"); os.makedirs(run)
json.dump([{"kind": "tests", "name": "sql_ddl", "status": "failed"}, {"kind": "ui", "name": "csp_ui", "status": "passed"},
           {"kind": "ui", "name": "mobile_ui", "status": "timeout"}], open(os.path.join(run, "results.json"), "w"))
again = rl.select(jobs, failed_from=run)
check("--failed picks the failed and timed-out jobs of the last run", sorted((j.kind, j.name) for j in again) == [("tests", "sql_ddl"), ("ui", "mobile_ui")],
      [(j.kind, j.name) for j in again])

print("browser tests")
pin = [l.split("==")[1].strip() for l in open(os.path.join(rl.ROOT, "ci", "requirements-ui.txt")) if l.startswith("playwright==")][0]
check("the browser tests use CI's pinned Playwright version", rl.PLAYWRIGHT_PIN == pin, (rl.PLAYWRIGHT_PIN, pin))
ujobs = rl.build_jobs(plan, ("ui",), ui=("/opt/x/python", {"PYTHONPATH": "/opt/pw"}))
u = [j for j in ujobs if j.name == "csp_ui"][0]
check("...through the Python the runner prepared for them", "/opt/x/python scratch/verify_csp_ui.py" in u.cmd[-1], u.cmd)
check("...with its environment", u.env.get("PYTHONPATH") == "/opt/pw", u.env.get("PYTHONPATH"))
check("their screenshot folder exists", os.path.isdir(u.env["ARTIFACT_DIR"]), u.env["ARTIFACT_DIR"])

print("browser tests in their own network namespace")
# Chromium aborts every request in flight (net::ERR_NETWORK_CHANGED, "Failed to fetch" in the page) when the machine's interfaces
# change, and other jobs start containers and networks all the time: the gate's flaky browser tests (2026-12-20).
PREFIX = ["pasta-like", "--"]
njobs = rl.build_jobs(plan, ("ui",), ui=("/opt/x/python", {}), netns=PREFIX)
n = [j for j in njobs if j.name == "csp_ui"][0]
check("with isolation a browser job runs inside the wrapper", n.cmd[:len(PREFIX)] == PREFIX and n.cmd[len(PREFIX):] == u.cmd, n.cmd)
check("...every browser job", all(j.cmd[:len(PREFIX)] == PREFIX for j in njobs), [j.name for j in njobs if j.cmd[:len(PREFIX)] != PREFIX])
check("...and only browser jobs", all(j.cmd[:len(PREFIX)] != PREFIX for j in rl.build_jobs(plan, ("tests", "host", "static"), netns=PREFIX)))
check("without isolation the command is unchanged", u.cmd[0] == "bash", u.cmd)
os.environ["DKW_UI_NETNS"] = "off"
check("DKW_UI_NETNS=off switches it off", rl.netns_prefix() is None)
del os.environ["DKW_UI_NETNS"]
real = rl.netns_prefix()
if real is None:
    print("  [SKIP] pasta is not available or refused here: the real namespace is not tried")
else:
    import http.server, threading as _th
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    _th.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_port
    probe = ("test \"$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6)\" = 1 || { echo '  [FAIL] ipv6 is on'; exit 1; }; "
             "for i in $(seq 1 30); do curl -sf -o /dev/null http://localhost:%d/ && exit 0; sleep 0.2; done; echo '  [FAIL] localhost unreachable'; exit 1" % port)
    res = rl.run_jobs([rl.Job(kind="ui", name="ns", cmd=real + ["bash", "-c", probe], timeout=60)], parallel=1, outdir=tmp, say=quiet)
    check("a wrapped job runs with IPv6 off and reaches a server on the host's localhost", res[0].status == "passed", open(res[0].log).read()[-300:])
    srv.shutdown()

print("browser test limit")
stamp2 = os.path.join(tmp, "stamps2"); open(stamp2, "w").close()
w2 = lambda n: f"echo start {n} $(date +%s.%N) >> {stamp2}; sleep 1; echo end {n} $(date +%s.%N) >> {stamp2}"
ui_job = lambda n: rl.Job(kind="ui", name=n, cmd=["bash", "-c", w2(n)], timeout=60)
res = rl.run_jobs([ui_job("u1"), ui_job("u2"), job("t1", w2("t1"))], parallel=3, outdir=tmp, say=quiet, limits={"ui": 1})
ev2 = {(l.split()[0], l.split()[1]): float(l.split()[2]) for l in open(stamp2)}
check("at most `limits` browser tests run at once", not (ev2[("start", "u2")] < ev2[("end", "u1")] and ev2[("start", "u1")] < ev2[("end", "u2")]), ev2)
check("...while other jobs still run beside them", ev2[("start", "t1")] < max(ev2[("end", "u1")], ev2[("end", "u2")]), ev2)

print("retry of browser tests")
flag = os.path.join(tmp, "flaky-once")
flaky = rl.Job(kind="ui", name="flaky", cmd=["bash", "-c", f"[ -f {flag} ] || {{ touch {flag}; echo '  [FAIL] x'; exit 1; }}"], timeout=60)
broken = rl.Job(kind="ui", name="broken", cmd=["bash", "-c", "echo '  [FAIL] always'; exit 1"], timeout=60)
plain = job("plain_fail", "exit 1")
res = {r.job.name: r for r in rl.run_jobs([flaky, broken, plain], parallel=3, outdir=tmp, say=quiet, retry={"ui": 1})}
check("a browser test that fails once and then passes is passed", res["flaky"].status == "passed", res["flaky"].status)
check("...and marked as passed on the second try", res["flaky"].attempts == 2, res["flaky"].attempts)
check("a browser test that fails twice is failed", res["broken"].status == "failed" and res["broken"].attempts == 2, (res["broken"].status, res["broken"].attempts))
check("other kinds are not retried", res["plain_fail"].status == "failed" and res["plain_fail"].attempts == 1, res["plain_fail"].attempts)
check("the first try's log is kept", os.path.exists(os.path.join(tmp, "ui_flaky.try1.log")))

print("gate")
gjobs = rl.build_jobs(plan, rl.GATE_KINDS)
check("the gate runs every kind but kind, supply chain included", {j.kind for j in gjobs} == {"static", "tests", "host", "ui", "supply"},
      {j.kind for j in gjobs})
gdir = os.path.join(tmp, "gate"); sha = "a" * 40
row = lambda j, st: {"kind": j.kind, "name": j.name, "status": st}
half = len(gjobs) // 2
check("an unknown commit has not passed", not rl.gate_passed(gdir, sha))
ok = rl.gate_record(gdir, sha, [row(j, "passed") for j in gjobs[:half]] + [row(j, "failed") for j in gjobs[half:]], gjobs)
check("a run with failures does not pass the gate", not ok and not rl.gate_passed(gdir, sha))
pend = rl.gate_pending(gdir, sha, gjobs)
check("...and only the jobs that did not pass are left", sorted(j.key for j in pend) == sorted(j.key for j in gjobs[half:]),
      len(pend))
ok = rl.gate_record(gdir, sha, [row(j, "passed") for j in pend], gjobs)
check("once every job has passed for that commit, it passes the gate", ok and rl.gate_passed(gdir, sha))
check("...and only that commit", not rl.gate_passed(gdir, "b" * 40))
rl.gate_record(gdir, "c" * 40, [row(j, "passed") for j in gjobs[1:]], gjobs)
check("a commit with one job never run has not passed", not rl.gate_passed(gdir, "c" * 40))

print("cluster test (kind)")
kb = os.path.join(tmp, "kindbin"); os.makedirs(kb)
for t in ("kind", "kubectl", "helm"):
    p = os.path.join(kb, t); open(p, "w").write("#!/bin/sh\n"); os.chmod(p, 0o755)
check("the cluster test runs where kind, kubectl and helm are found and Docker is not rootless",
      rl.kind_path(search=[kb], rootless=False) is not None)
check("...the folder that holds them comes first on its PATH", (rl.kind_path(search=[kb], rootless=False) or "").split(os.pathsep)[0] == kb)
check("...not with rootless Docker (kind cannot run there)", rl.kind_path(search=[kb], rootless=True) is None)
os.remove(os.path.join(kb, "helm"))
check("...not when one of the three is missing", rl.kind_path(search=[kb], rootless=False) is None)
kjobs = rl.build_jobs(plan, ("kind",), kind_path="/k/bin" + os.pathsep + "/usr/bin")
check("one cluster job", [(j.kind, j.name) for j in kjobs] == [("kind", "cluster_smoke")], [(j.kind, j.name) for j in kjobs])
kj = kjobs[0] if kjobs else rl.Job("kind", "none", [])
check("...runs ci/kind-smoke.sh with the image the gate built", kj.cmd[-1:] == ["ci/kind-smoke.sh"] and kj.env.get("IMAGE") == rl.IMAGE, (kj.cmd, kj.env.get("IMAGE")))
kp = kj.env.get("PATH", "").split(os.pathsep)
check("...finds the tools through its PATH (after the docker retry wrapper ci/bin, like every job)",
      kp[:2] == [os.path.join(rl.ROOT, "ci", "bin"), "/k/bin"], kp[:3])
check("...has GitHub's 40-minute limit", kj.timeout == 40 * 60, kj.timeout)
check("...holds its port-forward port and its cluster", {"port:18891", "kind:dkw-smoke"} <= set(kj.resources), kj.resources)
check("...and removes its cluster when stopped", kj.cleanup is rl._kind_cleanup)
check("no cluster job without the tools", rl.build_jobs(plan, ("kind",), kind_path=None) == [])
check("the gate includes the cluster test where it can run", "kind" in rl.gate_kinds("/k/bin") and "kind" not in rl.gate_kinds(None))

print("GitHub")
wf = open(os.path.join(rl.ROOT, ".github", "workflows", "ci.yml")).read()
on = wf.split("\non:", 1)[1].split("\n\n", 1)[0]
check("GitHub's CI runs only when asked (the local gate is the default)", "workflow_dispatch" in on and "push" not in on and "pull_request" not in on, on)

print(f"\n{len(FAIL)} FAILED: {FAIL}" if FAIL else "\nALL PASSED")
sys.exit(1 if FAIL else 0)
