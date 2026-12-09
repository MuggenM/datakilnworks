"""
The one way the studio starts dbt (and evaluates SQL a dbt model wrote): under an OS user of its own.

Why: power users create and edit models (`require_role(["admin", "power_user"])`) and dbt runs their SQL and Jinja with DuckDB
outside the query gateway. As root with the studio's environment, a model could read the session signing key, `.metadata`, other
processes' environment (Git tokens) or the studio's code: a power user could make themselves admin.

How (the pattern of web/kernel_isolation.py): uid DBT_UID (outside the kernel range), supplementary group = the warehouse data group
only, umask 002, a clean allow-listed environment, home `<kernel home root>/<DBT_UID>` prepared by root through O_NOFOLLOW directory
fds. dbt writes only there (`DBT_TARGET_PATH`, `DBT_LOG_PATH`) and into the warehouse (group-writable, like a notebook kernel); the
project files stay read-only to it. Environment: what dbt itself needs, plus the variables the admin-controlled `profiles.yml` /
`dbt_project.yml` name (`DKW_MOUNT_<ID>_*` of a mount they use, any `env_var('NAME')`): whoever edits a model can read those too.

`DBT_ISOLATION=off` restores the old behaviour (dbt as the studio, with its environment): unsafe once power users edit models.
With isolation on and a studio that is not root, dbt is refused (fail closed).
"""

import json
import logging
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional

from web import kernel_isolation

logger = logging.getLogger("localspark.dbt_launch")

DBT_UID = int(os.getenv("DBT_UID", "29999"))
DATA_GID = kernel_isolation.DATA_GID
PREVIEW_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dbt_preview.py")
_D = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ENV_PASS = ("LANG", "LC_ALL", "TZ", "WAREHOUSE_DIR", "DBT_TARGET")


class DbtIsolationUnavailable(RuntimeError):
    """Isolation is on but cannot be provided (the studio is not root): dbt is not started."""


def isolated() -> bool:
    return os.getenv("DBT_ISOLATION", "on").strip().lower() not in ("off", "0", "false", "no")


def home() -> str:
    return kernel_isolation.home_for(DBT_UID)


def project_dir() -> str:
    return os.getenv("DBT_PROJECT_DIR", "/workspace/dbt_project")


def target_dir() -> str:
    """Where dbt writes manifest.json and compiled SQL: the dbt account's own folder (the project stays read-only to it)."""
    return os.path.join(home(), "target") if isolated() else os.path.join(project_dir(), "target")


def _require_root() -> None:
    if os.geteuid() != 0:
        raise DbtIsolationUnavailable(
            "dbt runs under an OS user of its own, which needs the studio to run as root (the default image does). Run the studio "
            "as root, or set DBT_ISOLATION=off to accept dbt models that can read the studio's secrets.")


def _subdir(parent_fd: int, name: str, mode: int = 0o700) -> int:
    """Open (creating) a directory below parent_fd without following a link; a link or file in its place is removed. The dbt
    account's earlier run could have planted one, so every step is relative to an already opened directory."""
    try:
        os.mkdir(name, mode, dir_fd=parent_fd)
    except FileExistsError:
        pass
    try:
        fd = os.open(name, _D, dir_fd=parent_fd)
    except OSError:
        os.unlink(name, dir_fd=parent_fd)
        os.mkdir(name, mode, dir_fd=parent_fd)
        fd = os.open(name, _D, dir_fd=parent_fd)
    os.fchown(fd, DBT_UID, DBT_UID)
    return fd


def _link_extensions(home_fd: int) -> None:
    """DuckDB's extensions as read-only links in ~/.duckdb/extensions (root's own copies are unreachable for this uid), the way
    web/kernel_launch.py does it for kernels."""
    shared = kernel_isolation.EXT_SHARED
    if not os.path.isdir(shared):
        return
    duck_fd = _subdir(home_fd, ".duckdb")
    ext_fd = _subdir(duck_fd, "extensions")
    try:
        for version in sorted(os.listdir(shared)):
            vdir = os.path.join(shared, version)
            if not os.path.isdir(vdir) or os.path.islink(vdir):
                continue
            v_fd = _subdir(ext_fd, version)
            for platform in sorted(os.listdir(vdir)):
                pdir = os.path.join(vdir, platform)
                if not os.path.isdir(pdir) or os.path.islink(pdir):
                    continue
                p_fd = _subdir(v_fd, platform)
                for name in os.listdir(pdir):
                    try:
                        os.symlink(os.path.join(pdir, name), name, dir_fd=p_fd)
                        os.chown(name, DBT_UID, DBT_UID, dir_fd=p_fd, follow_symlinks=False)
                    except FileExistsError:
                        pass
                os.close(p_fd)
            os.close(v_fd)
    finally:
        os.close(ext_fd)
        os.close(duck_fd)


def prepare_home() -> None:
    """Root prepares the dbt account's home: owned by it, 0700, with target/, logs/, tmp/ and the DuckDB extension links."""
    root = kernel_isolation.HOME_ROOT
    os.makedirs(root, mode=0o711, exist_ok=True)
    root_fd = os.open(root, _D)
    try:
        home_fd = _subdir(root_fd, str(DBT_UID))
    finally:
        os.close(root_fd)
    try:
        os.fchmod(home_fd, 0o700)
        for name in ("target", "logs", "tmp"):
            os.close(_subdir(home_fd, name))
        _link_extensions(home_fd)
    finally:
        os.close(home_fd)


def give(path: str) -> None:
    """Hand a fresh scratch folder (made by the studio, e.g. a validation copy of the project) to the dbt account. Links are
    never followed or changed."""
    if not isolated():
        return
    for base, dirs, files in os.walk(path):
        for name in [None] + dirs + files:
            p = base if name is None else os.path.join(base, name)
            try:
                os.lchown(p, DBT_UID, DATA_GID)
            except OSError as exc:
                logger.debug(f"could not hand {p} to dbt: {exc}")


def _admin_config_text(config_dir: Optional[str] = None) -> str:
    text = ""
    for name in ("profiles.yml", "dbt_project.yml"):
        try:
            with open(os.path.join(config_dir or project_dir(), name), encoding="utf-8") as f:
                text += f.read() + "\n"
        except OSError:
            pass
    return text


def environment(extra: Optional[Dict[str, str]] = None, config_dir: Optional[str] = None) -> Dict[str, str]:
    """The allow-listed environment of a dbt process (isolated), or the old one (studio's environment + mounts). `config_dir`: the
    project whose profiles.yml / dbt_project.yml say which variables pass (a validation copy holds the files being saved)."""
    from web.dbt_config import mount_env
    if not isolated():
        return {**os.environ, **mount_env(), **(extra or {})}
    h = home()
    env = {k: os.environ[k] for k in _ENV_PASS if k in os.environ}
    config = _admin_config_text(config_dir)
    mounts = mount_env()
    for k, v in mounts.items():                     # DKW_MOUNT_<ID>_*: only of a mount the profile or project names
        if any(p in config for p in _mount_prefixes(k)):
            env[k] = v
    for name in set(re.findall(r"env_var\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]", config)):
        if name in os.environ and name not in env:
            env[name] = os.environ[name]
        elif name in mounts:
            env[name] = mounts[name]
    env.update({"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": h, "TMPDIR": os.path.join(h, "tmp"),
                "DBT_TARGET_PATH": os.path.join(h, "target"), "DBT_LOG_PATH": os.path.join(h, "logs"),
                "DBT_PROJECT_DIR": project_dir(), "DBT_SEND_ANONYMOUS_USAGE_STATS": "false", "DO_NOT_TRACK": "1",
                "PYTHONUNBUFFERED": "1", "PYTHONUSERBASE": os.path.join(h, ".local")})
    env.update(extra or {})
    return env


def _mount_prefixes(key: str) -> List[str]:
    """`DKW_MOUNT_LANDING_SECRET` -> ["DKW_MOUNT_LANDING_"]: the prefix that names the mount (ids may hold underscores)."""
    for suffix in ("BUCKET", "ENDPOINT_URL", "ENDPOINT", "KEY_ID", "SECRET", "REGION", "URL_STYLE", "USE_SSL"):
        if key.endswith("_" + suffix):
            return [key[: -len(suffix)]]
    return [key]


def run(args: List[str], *, cwd: Optional[str] = None, timeout: float = 180, extra_env: Optional[Dict[str, str]] = None,
        **kwargs: Any) -> subprocess.CompletedProcess:
    """`dbt <args>` as the dbt account (or, with isolation off, as the studio). kwargs go to subprocess.run (stdout, text, ...)."""
    cwd = cwd or project_dir()
    return _spawn(["dbt", *args], cwd=cwd, timeout=timeout, env=environment(extra_env, config_dir=cwd), **kwargs)


def _spawn(argv: List[str], *, cwd: str, timeout: float, env: Dict[str, str], **kwargs: Any) -> subprocess.CompletedProcess:
    if not isolated():
        return subprocess.run(argv, cwd=cwd, timeout=timeout, env=env, **kwargs)
    _require_root()
    prepare_home()
    return subprocess.run(argv, cwd=cwd, timeout=timeout, env=env, user=DBT_UID, group=DATA_GID, extra_groups=[DATA_GID],
                          umask=0o002, **kwargs)


def preview(db_path: str, sql: str, *, limit: int, count_sql: Optional[str] = None, setup: Optional[List[str]] = None,
            timeout: float = 60) -> Dict[str, Any]:
    """Run model SQL on dbt's DuckDB file (read-only) as the dbt account and return {columns, rows, row_count, error}: a view a model
    defined is model code too, so the studio never evaluates it itself."""
    job = {"db": db_path, "sql": sql, "count_sql": count_sql, "limit": int(limit), "setup": setup or []}
    env = environment()
    try:
        r = _spawn([sys.executable, "-I", PREVIEW_SCRIPT], cwd=home() if isolated() else project_dir(), timeout=timeout, env=env,
                   input=json.dumps(job), capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        return {"columns": [], "rows": [], "row_count": 0, "error": "The preview timed out."}
    except DbtIsolationUnavailable as exc:
        return {"columns": [], "rows": [], "row_count": 0, "error": str(exc)}
    try:
        out = json.loads((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        logger.warning(f"dbt preview gave no answer (exit {r.returncode}): {(r.stderr or '')[-300:]}")
        return {"columns": [], "rows": [], "row_count": 0, "error": "The preview failed."}
    return out
