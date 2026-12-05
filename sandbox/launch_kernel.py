"""
Kernel launcher for the notebook sandbox. Runs as root (started by the worker through the `sandbox` kernelspec), prepares the
user's home, then drops to the user's uid before ipykernel starts, so user code never runs with any privilege.

argv: launch_kernel.py <connection_file>          env: SANDBOX_UID, HOME, IPYTHONDIR, SANDBOX_SHIM (set by the worker)
"""

import os
import resource
import runpy
import sys

uid = int(os.environ["SANDBOX_UID"])
if uid < 1000:
    raise SystemExit("refusing to start a kernel for a system uid")
home = os.environ["HOME"]
connection_file = sys.argv[1]

with open(connection_file, "rb") as f:            # root-owned, mode 0600; the kernel gets its own copy
    connection = f.read()

# The home belongs to the user's uid, and the user's earlier kernel (same uid) may have swapped anything in it for a link. Root
# therefore walks it through directory fds opened with O_NOFOLLOW and replaces files with fresh ones (O_EXCL|O_NOFOLLOW), the
# same way web/kernel_launch.py prepares local kernels: before, a link planted as ~/.kernel.json made root chown and overwrite
# whatever it pointed at (another user's gateway token file included).
_D = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _subdir(parent_fd, name):
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass
    try:
        fd = os.open(name, _D, dir_fd=parent_fd)
    except OSError:                                 # a link or a file where the directory belongs: remove it, never follow it
        os.unlink(name, dir_fd=parent_fd)
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        fd = os.open(name, _D, dir_fd=parent_fd)
    os.fchown(fd, uid, uid)
    return fd


def _write_file(dir_fd, name, data, mode):
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except IsADirectoryError:
        raise SystemExit(f"refusing to start: {name} in the home is a directory")
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        os.fchown(f.fileno(), uid, uid)


homes, home_name = os.path.split(home.rstrip("/"))
if os.path.join(home, ".ipython") != os.environ["IPYTHONDIR"].rstrip("/"):
    raise SystemExit("IPYTHONDIR must be <home>/.ipython")
homes_fd = os.open(homes, _D)                       # root-owned (sandbox/worker.py)
home_fd = _subdir(homes_fd, home_name)
os.close(_subdir(home_fd, "tmp"))
ipy_fd = _subdir(home_fd, ".ipython")
profile_fd = _subdir(ipy_fd, "profile_default")
startup_fd = _subdir(profile_fd, "startup")
own_connection = os.path.join(home, ".kernel.json")
_write_file(home_fd, ".kernel.json", connection, 0o600)
with open(os.environ["SANDBOX_SHIM"], "rb") as f:
    _write_file(startup_fd, "00_sandbox_shim.py", f.read(), 0o600)
for fd in (startup_fd, profile_fd, ipy_fd, homes_fd):
    os.close(fd)
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_NOFILE, (4096, 4096))
resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))

os.setgroups([])
os.setgid(uid)
os.setuid(uid)
os.umask(0o077)
os.fchdir(home_fd)
os.close(home_fd)
for name in ("SANDBOX_UID", "SANDBOX_SHIM"):
    os.environ.pop(name, None)

sys.argv = ["ipykernel_launcher", "-f", own_connection]
runpy.run_module("ipykernel_launcher", run_name="__main__")
