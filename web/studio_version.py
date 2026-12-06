"""The studio page's version: a short hash of the files that make up the page (the template and the top-level files of
web/static). The page carries the value it was rendered with; an open page asks `GET /api/studio/version` now and then and
offers a reload when the answer differs. Signing out and in does not reload the page, so without this a page left open
across an update kept running the old code without saying so (hand test L1)."""
import hashlib
import os
import threading
from typing import List, Tuple

WEB_DIR = os.path.dirname(os.path.abspath(__file__))
_lock = threading.Lock()
_cache: Tuple[tuple, str] = ((), "")


def _files() -> List[str]:
    out = [os.path.join(WEB_DIR, "templates", "index.html")]
    static = os.path.join(WEB_DIR, "static")
    try:
        out += sorted(os.path.join(static, n) for n in os.listdir(static) if os.path.isfile(os.path.join(static, n)))
    except OSError:
        pass
    return out


def current() -> str:
    """16 hex characters; recomputed only when a file's size or modification time changed."""
    global _cache
    files = _files()
    sig = []
    for f in files:
        try:
            st = os.stat(f)
            sig.append((f, st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append((f, -1, 0))
    sig = tuple(sig)
    with _lock:
        if _cache[0] == sig:
            return _cache[1]
        h = hashlib.sha256()
        for f, size, _ in sig:
            h.update(os.path.basename(f).encode() + b"\0")
            if size >= 0:
                with open(f, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
        _cache = (sig, h.hexdigest()[:16])
        return _cache[1]
