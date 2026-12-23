#!/usr/bin/env python3
"""Tests ci/gate_remote.py (starts the local gate on another machine over SSH) without SSH: where the host comes from, which refs it
refuses, and the shell script it sends. Run: python3 ci/test_gate_remote.py (static CI job)."""
import os, shlex, subprocess, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gate_remote as gr  # noqa: E402

FAIL = []
def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {str(detail)[:300]}" if detail and not cond else ""))
    if not cond: FAIL.append(name)

print("host")
tmp = tempfile.mkdtemp()
cfg = os.path.join(tmp, "gate-host")
check("--host wins", gr.resolve_host("a", {"DKW_GATE_HOST": "b"}, cfg) == "a")
check("then DKW_GATE_HOST", gr.resolve_host(None, {"DKW_GATE_HOST": "b"}, cfg) == "b")
open(cfg, "w").write("c\n")
check("then ci/.local/gate-host", gr.resolve_host(None, {}, cfg) == "c")
check("no host at all is None", gr.resolve_host(None, {}, os.path.join(tmp, "missing")) is None)
for bad in ("-oProxyCommand=x", "a b", "a;b", ""):
    check(f"a host that is no plain SSH name is refused: {bad!r}", not gr.valid_host(bad))
check("a plain SSH name is fine", gr.valid_host("ci-box.example") and gr.valid_host("user@box"))

print("refs")
for bad in ("-x", "a b", "a;b", "$(x)", "a..b", ""):
    check(f"a ref that is no plain branch name is refused: {bad!r}", not gr.valid_ref(bad))
check("a branch name is fine", gr.valid_ref("development") and gr.valid_ref("dependabot/pip/foo-1.2"))
check("the local branch ahead of origin means: push first",
      "push" in (gr.push_problem("development", local="aaa", remote="bbb") or ""))
check("the same commit is fine", gr.push_problem("development", local="aaa", remote="aaa") is None)
check("no local branch of that name is fine (a Dependabot branch)", gr.push_problem("dependabot/x", local=None, remote="bbb") is None)
check("a branch origin does not have is refused", "origin" in (gr.push_problem("development", local="aaa", remote=None) or ""))

print("script")
s = gr.start_script("development", "~/dkw-ci", "https://github.com/o/r.git", 10)
check("it clones the repository when the folder is missing", "git clone" in s and "https://github.com/o/r.git" in s)
check("it fetches and checks out origin/<ref>", "git fetch" in s and "origin/development" in s)
check("it refuses while a gate already runs there", "gate.pid" in s and "kill -0" in s)
check("it starts the gate detached, with the job count", "setsid" in s and "--gate origin/development" in s and "-j 10" in s)
check("the script is valid bash", subprocess.run(["bash", "-n"], input=s, text=True).returncode == 0)
check("a folder with spaces stays one word", "'my ci'" in gr.start_script("development", "my ci", "https://x/y.git", 4))

print("free memory")
GB = 1024 * 1024          # /proc/meminfo counts kB
def meminfo(avail_gb, total_gb=124):
    return f"MemTotal: {total_gb * GB} kB\nMemFree: 1000 kB\nMemAvailable: {avail_gb * GB} kB\n"
TOP = "  RSS COMMAND\n23700000 llama-server\n 120000 unsloth\n  90000 dockerd\n"
low = gr.memory_problem(meminfo(2), TOP, min_gb=48)
check("too little free memory refuses to start", low is not None, low)
check("...says how much is free and how much the gate needs", low and "2 GB" in low and "48 GB" in low, low)
check("...names the biggest programs (the model server)", low and "llama-server" in low, low)
check("...and how to go on anyway", low and "--min-free-gb 0" in low, low)
check("enough free memory is fine", gr.memory_problem(meminfo(70), TOP, min_gb=48) is None)
check("--min-free-gb 0 switches the check off", gr.memory_problem(meminfo(2), TOP, min_gb=0) is None)
check("an answer without MemAvailable does not block the gate", gr.memory_problem("garbage", TOP, min_gb=48) is None)
check("the default is DKW_GATE_MIN_FREE_GB, else 48", gr.min_free_gb({"DKW_GATE_MIN_FREE_GB": "30"}) == 30 and gr.min_free_gb({}) == 48)
check("a bad DKW_GATE_MIN_FREE_GB falls back to 48", gr.min_free_gb({"DKW_GATE_MIN_FREE_GB": "lots"}) == 48)

print(f"\n{len(FAIL)} FAILED: {FAIL}" if FAIL else "\nALL PASSED")
sys.exit(1 if FAIL else 0)
