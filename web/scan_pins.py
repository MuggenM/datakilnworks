"""
What a query reads by path is what was checked.

Governance checks a path and DuckDB opens it later, by name: in between, a file or folder can be replaced by a symbolic link (an
admin's notebook kernel and dbt can create one in the warehouse), and the studio would follow it as root. And a Delta table's log
names its own data files, so a log that names files elsewhere makes `delta_scan` read them, whatever folder was checked.

`pin(path)` closes both. It walks from the warehouse folder through directory fds opened with O_NOFOLLOW, hard-links the regular files
it finds into `$WAREHOUSE_DIR/.metadata/scan_pins/<key>/<same relative path>` (a folder only root can enter) and returns the path there; the
governed SQL then names the pin. Compute nodes and Ray actors see the same folder. A Delta log is COPIED (a hard link's content could
still be changed by its owner) and its copy is checked: only plain relative paths, so everything it names is inside the pin.
The key is made from the files' identity, size and time: an unchanged file is pinned once and the governed SQL (a cache key) is stable.

`plan_output(path)` is the same for COPY ... TO: DuckDB writes into an own pin folder, and `Output.finish()` moves the result to its place
through O_NOFOLLOW directory fds.

`check_table(root)` is the light form for tables read by NAME (their folder is fixed, the engine's view reads it): no link in it and a
log that names only its own files; remembered until the folder or its log changes.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import stat as stat_mod
import threading
import time
import uuid
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

logger = logging.getLogger("localspark.governance")

MAX_ENTRIES = 200_000
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_GLOB = re.compile(r"[*?\[]")
_LOG_FILE = re.compile(r"^\d{20}(\.\d{20}\.compacted)?\.json$|^\d{20}\.checkpoint(\.[0-9A-Za-z.-]+)?\.(parquet|json)$")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_PIN_TEXT = re.compile(r"/\.metadata/scan_pins/[0-9a-f]{32}/")
_LOCK = threading.Lock()


class PinError(Exception):
    """The path cannot be read or written safely; the text is for the user."""


def warehouse_dir() -> str:
    return os.path.realpath(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"))


def pins_dir() -> str:
    return os.path.join(warehouse_dir(), ".metadata", "scan_pins")


def max_age_seconds() -> float:
    return float(os.getenv("SCAN_PIN_HOURS", "6") or 6) * 3600


def public_text(text: str) -> str:
    """A message with pin folders replaced by the place the user named."""
    if "remote_logs" in text:
        from web import remote_logs
        text = remote_logs.public_text(text)
    return _PIN_TEXT.sub("/", text) if "scan_pins" in text else text


# ---------------------------------------------------------------- opening without links

def _split(path: str, allowed: List[str]) -> Tuple[str, str]:
    """(base, relative path) of a local path: the base is the warehouse or a folder the operator allowed, reached as configured;
    everything below it is opened without following links."""
    p = os.path.abspath(path)
    for base in [warehouse_dir()] + allowed:
        if p == base or p.startswith(base + os.sep):
            return base, os.path.relpath(p, base)
    raise PinError(f"'{path}' is outside the warehouse.")


def _parts(rel: str) -> List[str]:
    return [x for x in rel.split(os.sep) if x and x != "."]


def _open_dir(base: str, rel: str) -> int:
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in _parts(rel):
            try:
                nxt = os.open(name, _DIR, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError:
                # NotADirectoryError / ELOOP: a link, or a file where a folder is expected
                if stat_mod.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    raise PinError(f"'{rel}' is reached through a link; links are not followed.") from None
                raise FileNotFoundError(rel) from None
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _walk(base: str, rel: str, depth: Optional[int], skip: Tuple[str, ...] = ()) -> List[Tuple[str, os.stat_result]]:
    """Regular files below base/rel as (path relative to base, stat): exactly `depth` levels down, or all levels (None). Any link on
    the levels looked at is refused. `skip`: names at the first level that are left out."""
    out, seen = [], 0
    todo = [(_open_dir(base, rel), "" if rel == "." else rel, 1)]
    try:
        while todo:
            fd, here, level = todo.pop()
            try:
                with os.scandir(fd) as entries:
                    for e in entries:
                        seen += 1
                        if seen > MAX_ENTRIES:
                            raise PinError(f"More than {MAX_ENTRIES:,} files: name a smaller folder.")
                        if level == 1 and e.name in skip:
                            continue
                        path = os.path.join(here, e.name)
                        try:
                            st = e.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue                                     # removed meanwhile
                        if stat_mod.S_ISLNK(st.st_mode):
                            raise PinError(f"'{path}' is a link; links are not followed.")
                        if stat_mod.S_ISDIR(st.st_mode):
                            if depth is None or level < depth:
                                try:
                                    todo.append((os.open(e.name, _DIR, dir_fd=fd), path, level + 1))
                                except FileNotFoundError:
                                    continue
                                except OSError:
                                    raise PinError(f"'{path}' is a link; links are not followed.") from None
                        elif stat_mod.S_ISREG(st.st_mode) and (depth is None or level == depth):
                            out.append((path, st))
            finally:
                os.close(fd)
    finally:
        for fd, _, _ in todo:
            os.close(fd)
    return sorted(out, key=lambda x: x[0])


# ---------------------------------------------------------------- the Delta log

def _unsafe_path(path) -> bool:
    """Whether a log's file path could mean anything but a file below the table: an absolute path or address, a way up, or characters
    a URL parser drops or rewrites. Both the text and its percent-decoded form are checked."""
    if not isinstance(path, str) or not path:
        return True
    for p in (path, unquote(path), unquote(unquote(path))):
        if any(ord(ch) < 32 for ch in p) or p != p.strip() or _SCHEME.match(p) or p[0] in "/\\" or ".." in re.split(r"[/\\]", p):
            return True
    return False


def _own_file(path, root: Optional[str]) -> bool:
    """An absolute path that stays inside the table's own folder `root` (only for tables read by name)."""
    if not root or not isinstance(path, str):
        return False
    p = unquote(path[7:] if path.startswith("file:///") else path)
    return p.startswith(root + os.sep) and "\\" not in p and ".." not in p.split("/") and not any(ord(ch) < 32 for ch in p)


def _check_action(add: Optional[dict], sidecar: Optional[dict], root: Optional[str]) -> None:
    if add is not None:
        if not isinstance(add, dict) or (_unsafe_path(add.get("path")) and not _own_file(add.get("path"), root)):
            raise PinError("The table's Delta log names a file outside the table.")
        dv = add.get("deletionVector")
        if dv:
            kind, where = dv.get("storageType"), dv.get("pathOrInlineDv")
            # 'i' = inline; 'u' = a file below the table: <plain prefix><20 characters of encoded uuid>; 'p' = an absolute path
            if kind != "i" and not (kind == "u" and isinstance(where, str) and len(where) >= 20 and re.fullmatch(r"[A-Za-z0-9_-]*", where[:-20])):
                raise PinError("The table's Delta log names a deletion vector outside the table.")
    if sidecar is not None and (not isinstance(sidecar, dict) or _unsafe_path(sidecar.get("path"))):
        raise PinError("The table's Delta log names a file outside the table.")


def _no_duplicates(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):                                           # which of the two a reader takes is its own choice
        raise PinError("The table's Delta log cannot be verified (a key is given twice).")
    return out


def _check_log_file(f, name: str, root: Optional[str] = None) -> None:
    """Checks one log file (an open binary file). Raises PinError."""
    try:
        if name.endswith(".json"):
            for line in f:
                if line.strip():
                    rec = json.loads(line, object_pairs_hook=_no_duplicates)
                    _check_action(rec.get("add"), rec.get("sidecar"), root)
            return
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(f)
        wanted = [c for c in ("add.path", "add.deletionVector.storageType", "add.deletionVector.pathOrInlineDv", "sidecar.path")
                  if any(pf.schema.column(i).path == c for i in range(len(pf.schema)))]
        if not wanted:
            return
        for batch in pf.iter_batches(columns=wanted):
            for rec in batch.to_pylist():
                _check_action(rec.get("add"), rec.get("sidecar"), root)
    except PinError:
        raise
    except Exception as exc:
        raise PinError(f"The table's Delta log cannot be verified ({type(exc).__name__} in {name}).") from exc


def _log_files(base: str, rel: str) -> List[Tuple[str, os.stat_result]]:
    """The commits, checkpoints and sidecars of a table's log (`_last_checkpoint` is only a hint and is left out)."""
    log = os.path.join(rel, "_delta_log") if rel != "." else "_delta_log"
    out = []
    for path, st in _walk(base, log, 2):
        if os.path.dirname(path) == os.path.join(log, "_sidecars") and path.endswith(".parquet"):
            out.append((path, st))
    out += [(p, st) for p, st in _walk(base, log, 1) if _LOG_FILE.match(os.path.basename(p))]
    return out


# ---------------------------------------------------------------- pins

def _make_dirs(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)


def _ensure_pins_dir() -> str:
    d = pins_dir()
    _make_dirs(d)
    os.chmod(d, 0o700)
    return d


def _place(base: str, rel: str, dest: str, copy: bool) -> None:
    """Puts base/rel (a regular file, opened without following links) at `dest`: a hard link, or a copy for log files and where a hard
    link is impossible (another file system)."""
    dfd = _open_dir(base, os.path.dirname(rel) or ".")
    try:
        try:
            fd = os.open(os.path.basename(rel), _FILE, dir_fd=dfd)
        except FileNotFoundError:
            raise
        except OSError:
            raise PinError(f"'{rel}' is a link; links are not followed.") from None
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise PinError(f"'{rel}' is not a regular file.")
        _make_dirs(os.path.dirname(dest))
        if not copy:
            into = os.open(os.path.dirname(dest), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                # through the fd: exactly the file that was opened. A dir fd is needed for linkat (plain link() does not follow /proc)
                os.link(f"/proc/self/fd/{fd}", os.path.basename(dest), dst_dir_fd=into, follow_symlinks=True)
                return
            except FileExistsError:
                return
            except OSError as exc:
                limit = int(os.getenv("SCAN_PIN_COPY_MAX_MB", "1024") or 1024)
                if st.st_size > limit * 1024 * 1024:
                    raise PinError(f"'{rel}' is larger than {limit} MB and on a file system without hard links to the warehouse "
                                   f"({exc.strerror}); raise SCAN_PIN_COPY_MAX_MB to read it.") from exc
            finally:
                os.close(into)
        with os.fdopen(os.dup(fd), "rb") as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
    finally:
        os.close(fd)


def _build(key: str, base: str, files: List[Tuple[str, os.stat_result]], logs: List[Tuple[str, os.stat_result]]) -> str:
    final = os.path.join(_ensure_pins_dir(), key)
    if os.path.isdir(final):
        try:
            os.utime(final)                                              # in use: prune() counts from now
            return final
        except FileNotFoundError:
            pass                                                         # pruned this moment
    tmp = os.path.join(pins_dir(), f".{uuid.uuid4().hex}")
    try:
        _make_dirs(tmp)
        for rel, _ in logs:                                              # the log first: the files it names were there before it
            dest = os.path.join(tmp, rel)
            _place(base, rel, dest, copy=True)
            with open(dest, "rb") as f:
                _check_log_file(f, os.path.basename(rel))
        for rel, _ in files:
            try:
                _place(base, rel, os.path.join(tmp, rel), copy=False)
            except FileNotFoundError:
                continue                                                 # removed since the walk (vacuum)
        try:
            os.rename(tmp, final)
        except OSError:
            if not os.path.isdir(final):
                raise
        return final
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _released_copy(text: str, path: str, delta: bool) -> str:
    """The supplier portal's process (web/portal.py) reads released copies only, and has nowhere to put a pin: its data is mounted
    read-only. Nobody but the studio can write a copy's folder, so a copy is checked like a table read by name, and read where it is."""
    base, rel = _split(text, [])
    if not delta or len(_parts(rel)) < 2 or _parts(rel)[0] != ".portal":
        raise PinError(f"'{path}' is not released data.")
    try:
        os.close(_open_dir(base, os.path.join(rel, "_delta_log")))
        check_table(os.path.join(base, rel))
    except FileNotFoundError:
        raise PinError(f"No files found that match '{path}'.") from None
    except OSError as exc:
        raise PinError(f"'{path}' cannot be opened: {exc.strerror}.") from exc
    return os.path.join(base, rel)


def pin(path: str, allowed: List[str] = (), delta: bool = False) -> str:
    """The path to read instead of the local `path` (a file, a pattern, or with `delta` a table's folder). Raises PinError."""
    text = path.strip()
    if text.lower().startswith("file://"):
        text = "/" + text[7:].lstrip("/")
    if not os.path.isabs(text):
        text = os.path.join(os.getcwd(), text)
    from web.secrets_store import studio_data_readonly
    if studio_data_readonly():
        return _released_copy(text, path, delta)
    allowed = [os.path.realpath(a) for a in allowed]
    missing = PinError(f"No files found that match '{path}'.")
    logs: List[Tuple[str, os.stat_result]] = []
    tail = ""
    try:
        if delta:
            base, rel = _split(text, allowed)
            logs = _log_files(base, rel)
            files = _walk(base, rel, None, skip=("_delta_log", "_change_data"))
        elif _GLOB.search(text):
            static = _GLOB.split(text)[0].rpartition("/")[0] or "/"
            tail = re.sub(r"/+", "/", text[len(static):]).strip("/")
            base, rel = _split(static, allowed)
            files = _walk(base, rel, None if "**" in tail else tail.count("/") + 1)
        else:
            base, rel = _split(text, allowed)
            dfd = _open_dir(base, os.path.dirname(rel) or ".")
            try:
                st = os.stat(os.path.basename(rel), dir_fd=dfd, follow_symlinks=False)
            finally:
                os.close(dfd)
            if stat_mod.S_ISLNK(st.st_mode):
                raise PinError(f"'{path}' is a link; links are not followed.")
            files = _walk(base, rel, None) if stat_mod.S_ISDIR(st.st_mode) else [(rel, st)]
        if not files and not logs:
            raise missing
        sig = [base, rel, "delta" if delta else ""] + [f"{p}\0{s.st_dev}:{s.st_ino}:{s.st_size}:{s.st_mtime_ns}" for p, s in logs + files]
        key = hashlib.sha256("\n".join(sig).encode("utf-8", "surrogateescape")).hexdigest()[:32]
        root = _build(key, base, files, logs)
    except FileNotFoundError:
        raise missing from None
    except PinError:
        raise
    except OSError as exc:
        raise PinError(f"'{path}' cannot be opened: {exc.strerror}.") from exc
    out = os.path.join(root, rel) if rel != "." else root
    return os.path.join(out, tail) if tail else out


def prune(max_age: Optional[float] = None) -> int:
    """Removes pins not used for `max_age` seconds (default SCAN_PIN_HOURS). Hard links: the files themselves stay."""
    limit = time.time() - (max_age_seconds() if max_age is None else max_age)
    removed = 0
    try:
        names = os.listdir(pins_dir())
    except FileNotFoundError:
        return 0
    for name in names:
        p = os.path.join(pins_dir(), name)
        try:
            if os.stat(p).st_mtime <= limit:
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
        except FileNotFoundError:
            pass
    return removed


# ---------------------------------------------------------------- COPY ... TO

class Output:
    """One COPY ... TO target: DuckDB writes to `path`; finish() moves the result to its place."""

    def __init__(self, base: str, rel: str, shown: str, merge: bool, clear: bool):
        self.base, self.rel, self.shown, self.merge, self.clear = base, rel, shown, merge, clear
        self.root = os.path.join(_ensure_pins_dir(), uuid.uuid4().hex)
        self.path = os.path.join(self.root, rel)
        _make_dirs(os.path.dirname(self.path))

    def discard(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def finish(self) -> None:
        try:
            if not os.path.lexists(self.path):
                return                                                   # nothing was written (an empty partitioned result)
            parent = _open_dir(self.base, os.path.dirname(self.rel) or ".")
            try:
                self._move(self.path, parent, os.path.basename(self.rel), top=True)
            finally:
                os.close(parent)
        except FileNotFoundError:
            raise PinError(f"Cannot write '{self.shown}': its folder does not exist.") from None
        finally:
            self.discard()

    def _move(self, src: str, parent: int, name: str, top: bool = False) -> None:
        gid = os.fstat(parent).st_gid
        if not os.path.isdir(src):
            try:
                if stat_mod.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                    raise PinError(f"Cannot write '{self.shown}': a folder has that name.")
            except FileNotFoundError:
                pass
            self._own(src, gid, 0o664)
            try:
                os.rename(src, name, dst_dir_fd=parent)                  # replaces a link, never follows one
            except OSError:
                part = f".part-{uuid.uuid4().hex}"                       # another file system
                out = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o664, dir_fd=parent)
                with os.fdopen(out, "wb") as dst, open(src, "rb") as f:
                    shutil.copyfileobj(f, dst, 1024 * 1024)
                os.rename(part, name, src_dir_fd=parent, dst_dir_fd=parent)
            return
        try:
            os.mkdir(name, 0o2775, dir_fd=parent)
        except FileExistsError:
            pass
        try:
            fd = os.open(name, _DIR, dir_fd=parent)
        except OSError:
            raise PinError(f"Cannot write '{self.shown}': '{name}' is a link or a file.") from None
        try:
            if os.fstat(fd).st_uid == os.geteuid():
                try:
                    os.fchown(fd, -1, gid)
                    os.fchmod(fd, 0o2775)
                except OSError:
                    pass
            if top and os.listdir(fd):
                if self.clear:
                    for entry in os.listdir(fd):
                        _remove(fd, entry)
                elif not self.merge:
                    raise PinError(f"Cannot write '{self.shown}': the folder is not empty (use OVERWRITE_OR_IGNORE).")
            for entry in sorted(os.listdir(src)):
                self._move(os.path.join(src, entry), fd, entry)
        finally:
            os.close(fd)

    @staticmethod
    def _own(path: str, gid: int, mode: int) -> None:
        try:
            os.chown(path, -1, gid)
            os.chmod(path, mode)
        except OSError:
            pass


def _remove(dir_fd: int, name: str) -> None:
    """Removes an entry below a directory fd; links are removed, never followed."""
    if stat_mod.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
        shutil.rmtree(name, dir_fd=dir_fd)
    else:
        os.unlink(name, dir_fd=dir_fd)


def plan_output(path: str, allowed: List[str] = (), options: Tuple[str, ...] = ()) -> Output:
    """Where COPY ... TO `path` writes instead. The same refusals as DuckDB's own, before anything runs. Raises PinError."""
    text = path.strip()
    if text.lower().startswith("file://"):
        text = "/" + text[7:].lstrip("/")
    base, rel = _split(text if os.path.isabs(text) else os.path.join(os.getcwd(), text), [os.path.realpath(a) for a in allowed])
    opts = {o.upper() for o in options}
    merge, clear = bool(opts & {"OVERWRITE_OR_IGNORE", "APPEND"}), "OVERWRITE" in opts
    if not _parts(rel):
        raise PinError(f"Cannot write '{path}': name a file or folder in it.")
    try:
        parent = _open_dir(base, os.path.dirname(rel) or ".")
    except FileNotFoundError:
        raise PinError(f"Cannot write '{path}': its folder does not exist.") from None
    except OSError as exc:
        raise PinError(f"Cannot write '{path}': {exc.strerror}.") from exc
    try:
        try:
            fd = os.open(os.path.basename(rel), _DIR, dir_fd=parent)
        except OSError:
            fd = None                                                    # not there, or a file (replaced, like DuckDB does)
        if fd is not None:
            try:
                if os.listdir(fd) and not (merge or clear):
                    raise PinError(f"Cannot write '{path}': the folder is not empty (use OVERWRITE_OR_IGNORE).")
            finally:
                os.close(fd)
    finally:
        os.close(parent)
    return Output(base, rel, path, merge, clear)


# ---------------------------------------------------------------- tables read by name

_CHECKED: "OrderedDict[str, dict]" = OrderedDict()
_CHECKED_MAX = 2000


def check_table(root: str) -> None:
    """Refuses (PinError) a local Delta table whose folder is or contains a link, or whose log names files outside it. Remembered per
    table: only new log files are read, and the folder is walked again only when it or its log changed."""
    path = os.path.abspath(root)
    try:
        base, rel = _split(path, [])
    except PinError:
        return                                                           # not in the warehouse: not a table this studio attached by name
    try:
        rfd = _open_dir(base, rel)
        try:
            root_sig = os.fstat(rfd).st_mtime_ns, os.fstat(rfd).st_ino
        finally:
            os.close(rfd)
        logs = _log_files(base, rel)
    except FileNotFoundError:
        return                                                           # no Delta table there: the engine says so
    sigs = {p: (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for p, s in logs}
    with _LOCK:
        known = _CHECKED.get(path) or {"logs": {}, "root": None}
    if known["root"] == root_sig and known["logs"] == sigs:
        return
    for p, sig in sigs.items():
        if known["logs"].get(p) == sig:
            continue
        try:
            dfd = _open_dir(base, os.path.dirname(p))
            try:
                fd = os.open(os.path.basename(p), _FILE, dir_fd=dfd)
            finally:
                os.close(dfd)
        except FileNotFoundError:
            continue
        except OSError:
            raise PinError(f"'{p}' is a link; links are not followed.") from None
        with os.fdopen(fd, "rb") as f:
            _check_log_file(f, os.path.basename(p), root=path)
    _walk(base, rel, None, skip=("_delta_log",))                         # raises for a link
    with _LOCK:
        _CHECKED[path] = {"logs": sigs, "root": root_sig}
        _CHECKED.move_to_end(path)
        while len(_CHECKED) > _CHECKED_MAX:
            _CHECKED.popitem(last=False)
