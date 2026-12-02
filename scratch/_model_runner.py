"""Start a throwaway model runner (model_runner/runner.py) on a Unix socket, for tests that run as root inside the studio image.

    sock, token, stop = start_runner(tmpdir, MODEL_RUNNER_MAX_WORKERS="2")
"""
import os
import secrets
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER_DIR = os.environ.get("MODEL_RUNNER_DIR") or ("/opt/model_runner" if os.path.isdir("/opt/model_runner")
                                                    else os.path.join(HERE, "..", "model_runner"))


def start_runner(tmpdir, **env):
    os.makedirs(tmpdir, exist_ok=True)
    os.chmod(tmpdir, 0o711)
    d = os.path.dirname(os.path.abspath(tmpdir))
    while d != "/":          # the workers' uids pass through every folder above (mkdtemp makes them 0700)
        mode = os.stat(d).st_mode
        if not mode & 0o001:
            os.chmod(d, (mode & 0o7777) | 0o001)
        d = os.path.dirname(d)
    sock = os.path.join(tmpdir, "runner.sock")
    token = secrets.token_hex(16)
    full = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "MODEL_RUNNER_TOKEN": token,
            "MODEL_RUNNER_WORK_DIR": os.path.join(tmpdir, "work"), "MODEL_RUNNER_SOCKET": sock}
    full.update({k: str(v) for k, v in env.items()})
    log = open(os.path.join(tmpdir, "runner.log"), "ab")
    # The capabilities of the compose service (cap_drop ALL + these, no-new-privileges): a root without DAC_OVERRIDE, as in production.
    caps = ["setpriv", "--bounding-set=-all,+setuid,+setgid,+chown,+fowner,+kill", "--inh-caps=-all", "--no-new-privs"]
    proc = subprocess.Popen(caps + [sys.executable, "-m", "uvicorn", "runner:app", "--uds", sock, "--app-dir", RUNNER_DIR, "--log-level", "warning"],
                            env=full, stdout=log, stderr=log, start_new_session=True)
    import httpx
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        if os.path.exists(sock):
            try:
                with httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://runner", timeout=5) as c:
                    if c.get("/health", headers={"Authorization": f"Bearer {token}"}).status_code == 200:
                        break
            except Exception:
                pass
        time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("the model runner did not start: " + open(os.path.join(tmpdir, "runner.log")).read()[-2000:])
    if proc.poll() is not None:
        raise RuntimeError("the model runner stopped: " + open(os.path.join(tmpdir, "runner.log")).read()[-2000:])

    def stop():
        try:
            os.killpg(proc.pid, 15)
            proc.wait(15)
        except Exception:
            try: os.killpg(proc.pid, 9)
            except Exception: pass
        log.close()

    return sock, token, stop
