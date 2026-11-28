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
    def __init__(self, name, env=None):
        self.name, self.env = name, dict(env or {})

    def start(self, timeout=120):
        sh("docker", "rm", "-f", self.name)
        args = ["docker", "run", "-d", "--name", self.name, "--network", NET, "--dns-search", ".", "-p", "127.0.0.1:8117:8891",
                "-v", f"{ROOT}/web:/workspace/web", "-v", f"{ROOT}/docs:/workspace/docs", "-w", "/workspace",
                "-e", "WAREHOUSE_DIR=/workspace/warehouse", "-e", "INIT_ADMIN_USERNAME=admin", "-e", f"INIT_ADMIN_PASSWORD_HASH={HASH}"]
        for k, v in self.env.items():
            args += ["-e", f"{k}={v}"]
        r = sh(*args, IMAGE, "python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8891", "--no-proxy-headers")
        if r.returncode != 0:
            raise RuntimeError(f"could not start the studio: {r.stderr[-500:]}")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if sh("curl", "-sf", "-o", "/dev/null", f"{BASE}/healthz").returncode == 0:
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
