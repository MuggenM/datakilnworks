"""A throwaway studio for the browser scripts that use the CI services stack: one container on the stack's network
(dkwci_default, no DNS search domain, so it reaches `gitea`, `lldap`, `keycloak` ... by name and has internet for DuckDB's
extensions), 127.0.0.1:8117 published for the browser, the bootstrap admin admin/adminpassword123 with the forced password
change cleared. Started by `Studio(env).start()`, removed by `.stop()` (call it in a `finally`)."""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _services  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NET = os.getenv("CI_SERVICES_NETWORK", "dkwci_default")
IMAGE = os.getenv("CI_IMAGE", "localspark-lakehouse-notebook")
BASE = "http://localhost:8117"
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"   # adminpassword123


def sh(*a, **kw):
    return subprocess.run(a, capture_output=True, text=True, **kw)


class Studio:
    """`port` and `network` default to the services stack's (8117, dkwci_default); a self-contained script passes its own port and
    network=os.getenv("DOCKER_NETWORK") (None = Docker's default bridge, which has internet on a CI runner)."""
    def __init__(self, name, env=None, port=8117, network=NET):
        self.name, self.env, self.port, self.network = name, dict(env or {}), port, network
        self.base = f"http://localhost:{port}"

    def start(self, timeout=120):
        sh("docker", "rm", "-f", self.name)
        args = ["docker", "run", "-d", "--name", self.name, *(["--network", self.network] if self.network else []), "--dns-search", ".",
                "-p", f"127.0.0.1:{self.port}:8891",
                "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace",
                "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}"]
        for k, v in self.env.items():
            args += ["-e", f"{k}={v}"]
        r = sh(*args, IMAGE, "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
        if r.returncode != 0:
            raise RuntimeError(f"could not start the studio: {r.stderr[-500:]}")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if sh("curl", "-sf", "-o", "/dev/null", f"{self.base}/healthz").returncode == 0:
                self.py("import sqlite3; c = sqlite3.connect('/workspace/warehouse/.metadata/auth.db'); "
                        "c.execute('UPDATE users SET must_change_password = 0'); c.commit()")
                return True
            time.sleep(1)
        return False

    def sh(self, cmd):
        return sh("docker", "exec", "-w", "/workspace", self.name, "sh", "-c", cmd)

    def py(self, code):
        return sh("docker", "exec", "-w", "/workspace", self.name, "python", "-c", code)

    def reaches(self, host, port, timeout=2.0):
        return self.py(f"import socket; socket.create_connection(({host!r}, {int(port)}), timeout={timeout}).close()").returncode == 0

    def require(self, name, host, port):
        """_services.require_or_skip, seen from inside this studio (the host cannot resolve the stack's names)."""
        return _services.require_or_skip(name, host, port, probe=self.reaches)

    def logs(self, n=40):
        r = sh("docker", "logs", "--tail", str(n), self.name)
        return (r.stdout + r.stderr)[-2500:]

    def stop(self):
        sh("docker", "rm", "-f", self.name)


# Runs inside the studio container before a setup script: `api(method, path, body)` calls the running studio as the bootstrap admin
# (catalogs must be created through it, the running process attaches them), the web modules import as usual.
_PRELUDE = '''
import json, sys, urllib.request
sys.path.insert(0, "/workspace")
_jar = {}
def api(method, path, body=None):
    req = urllib.request.Request("http://127.0.0.1:8891" + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"Cookie": _jar["c"]} if _jar else {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        if "c" not in _jar and r.headers.get("Set-Cookie"):
            _jar["c"] = r.headers["Set-Cookie"].split(";")[0]
        return json.loads(r.read() or b"null")
api("POST", "/api/auth/login", {"username": "admin", "password": "adminpassword123"})
'''


_EXIT = {"code": 0, "watching": False}


def _watch_exit():
    """Remembers how the script ends (sys.exit's code, or an uncaught exception), for _stop_and_report."""
    if _EXIT["watching"]:
        return
    _EXIT["watching"] = True
    real_exit, real_hook = sys.exit, sys.excepthook

    def exit_(code=0):
        _EXIT["code"] = code
        real_exit(code)

    def hook(*a):
        _EXIT["code"] = 1
        real_hook(*a)

    sys.exit, sys.excepthook = exit_, hook


def _stop_and_report(st):
    """At exit: the studio's log tail when the script failed (its answers and tracebacks: a page's "Failed to fetch" alone says
    nothing about why), then the container goes."""
    try:
        if _EXIT["code"] not in (0, None):
            r = sh("docker", "logs", "--tail", "120", st.name)
            tail = ((r.stdout or "") + (r.stderr or ""))[-12000:]
            print("\n--- the throwaway studio's log (last 120 lines) ---\n" + tail + "\n--- end of the studio's log ---")
    finally:
        st.stop()


def self_started(name, port, setup="", env=None):
    """A self-contained browser script's studio: GIT_UI_URL = one you started and prepared yourself (returns (url, None)); otherwise a
    throwaway one on `port` (network DOCKER_NETWORK, else Docker's default bridge), `setup` (Python, after _PRELUDE) run inside it, and
    removed when the script exits (its log printed when the script failed: pass `failed`, a callable). Exits 1 when it does not start."""
    import atexit
    if os.getenv("GIT_UI_URL"):
        return os.environ["GIT_UI_URL"].rstrip("/"), None
    st = Studio(name, env=env, port=port, network=os.getenv("DOCKER_NETWORK") or None)
    if not st.start():
        print("the throwaway studio did not start:\n" + st.logs()); st.stop(); sys.exit(1)
    atexit.register(_stop_and_report, st)
    _watch_exit()
    if setup:
        r = st.py(_PRELUDE + setup)
        if r.returncode != 0:
            print("preparing the throwaway studio failed:\n" + (r.stdout + r.stderr)[-2500:] + "\n" + st.logs()); sys.exit(1)
    return st.base, st
