"""
The token an isolated local notebook kernel uses to call the studio's MLflow API as its owner.

Local kernels run under their own uid (web/kernel_isolation.py) and cannot open `.metadata`, so the notebook's `mlflow`
(web/mlflow_shim.py) talks to the studio over HTTP. This module mints a short-lived token bound to the kernel's owner, writes it
where only that kernel's uid can read it, and turns it back into the owner's account, ONLY for the MLflow routes:

    mint(username, ttl=None)        JWT, audience dkw-kernel-api, signed with the sandbox gateway key (another audience there)
    write_for(owner, ttl=None)      <kernel home>/.dkw_api_token, 0600, owned by the kernel's uid, never through a link
    user_for(token, path)           the owner's live account when `path` is an MLflow route and the token is valid, else None

KERNEL_API_TOKEN_TTL   lifetime in seconds (default 900; renewed before every cell run)
KERNEL_API_URL         how a kernel reaches the studio (default http://127.0.0.1:8000: kernels run in the studio container)
"""
import datetime
import logging
import os
import secrets
import stat
from typing import Any, Dict, Optional

import jwt

from web import secrets_store

logger = logging.getLogger("localspark.kernel_api_token")

AUDIENCE = "dkw-kernel-api"
TOKEN_NAME = ".dkw_api_token"
PATH_PREFIXES = ("/api/2.0/mlflow/", "/api/kernel/")   # MLflow, and the model functions of notebooks
ROLES = ("admin", "power_user", "user")


def _key() -> str:
    return secrets_store.load_or_create_secret("sandbox_gateway_key")


def ttl() -> int:
    try:
        return max(60, int(os.getenv("KERNEL_API_TOKEN_TTL", "900")))
    except ValueError:
        return 900


def api_url() -> str:
    return (os.getenv("KERNEL_API_URL", "") or "http://127.0.0.1:8000").strip().rstrip("/")


def mint(username: str, lifetime: Optional[int] = None) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    seconds = max(60, int(lifetime)) if lifetime else ttl()
    return jwt.encode({"sub": username, "aud": AUDIENCE, "iat": now, "exp": now + datetime.timedelta(seconds=seconds)},
                      _key(), algorithm="HS256")


def verify(token: str) -> str:
    """Username the token was minted for; raises jwt.PyJWTError when it is forged, expired or for another audience."""
    claims = jwt.decode(token, _key(), algorithms=["HS256"], audience=AUDIENCE, options={"require": ["exp", "sub", "aud"]})
    return str(claims["sub"])


def covers(path: str) -> bool:
    return any(path.startswith(p) for p in PATH_PREFIXES)


def user_for(token: str, path: str) -> Optional[Dict[str, Any]]:
    """The token owner's account, resolved again now, when `path` is a route the token is for. None otherwise (the caller answers
    401 as for any unknown token)."""
    if not token or not covers(path or ""):
        return None
    try:
        username = verify(token)
    except jwt.PyJWTError:
        return None
    from web import auth
    user = auth.get_user_by_username(username)
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at") or user.get("role") not in ROLES:
        return None
    if auth.account_expired(user):
        return None
    return user


def write_for(owner: str, lifetime: Optional[int] = None) -> bool:
    """Puts a fresh token in the owner's kernel home. The home lives in a root-owned folder, so the kernel cannot swap the home
    itself; inside it, a temp file is created exclusively (no link followed) and renamed over the token's name (a folder planted
    there makes the rename fail: no token, nothing else touched). False when there is no home yet or it is not the uid's."""
    from web import kernel_isolation
    if not kernel_isolation.enabled() or os.geteuid() != 0:
        return False
    uid = kernel_isolation.uid_for(owner)
    home = kernel_isolation.home_for(uid)
    try:                                           # first use (e.g. a scheduled task before any kernel): make the home like the launcher
        os.makedirs(os.path.dirname(home), mode=0o711, exist_ok=True)
        os.mkdir(home, 0o700)
        os.chown(home, uid, uid)
    except FileExistsError:
        pass
    except OSError as exc:
        logger.warning("could not create the kernel home of uid %s: %s", uid, exc)
    try:
        home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return False
    try:
        st = os.fstat(home_fd)
        if st.st_uid != uid or not stat.S_ISDIR(st.st_mode):
            logger.warning("kernel home of uid %s is not owned by it; no API token written", uid)
            return False
        tmp = f".dkw_api_token.{secrets.token_hex(6)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=home_fd)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(mint(owner, lifetime))
                os.fchown(f.fileno(), uid, uid)
                os.fchmod(f.fileno(), 0o600)
            os.rename(tmp, TOKEN_NAME, src_dir_fd=home_fd, dst_dir_fd=home_fd)
            return True
        except OSError as exc:
            logger.warning("could not write the kernel API token for uid %s: %s", uid, exc)
            try:
                os.unlink(tmp, dir_fd=home_fd)
            except OSError:
                pass
            return False
    finally:
        os.close(home_fd)
