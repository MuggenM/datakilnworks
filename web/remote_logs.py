"""
A Delta table in a bucket names only files of its own table.

DuckDB's `delta_scan('s3://...')` reads whatever files the table's log names, with the studio's rights: a path on this server or another
bucket the studio can reach. Who may write the bucket decides what the log says, so it is never read in place.

`mirror(url, con)` keeps a checked copy of the log in `$WAREHOUSE_DIR/.metadata/remote_logs/<table>/<generation>/_delta_log` (root only) and
returns the folder to scan instead. Every entry is checked like a local table's (web/scan_pins.py) and its relative path is written out
as a full address below the table, so the data files are still read from the bucket, with the same secrets. Deletion vector files are
copied (the engine reads them next to the log). Nothing is read twice: what was checked is what DuckDB reads.

A call lists the log and fetches only what is new. A file that changed or disappeared (a table made again) starts a new generation;
`prune()` removes generations that are no longer used. `view_body(url, con)` is what a view over such a table is made of, `install()`
makes duckrun's own views use it.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import threading
import time
import uuid
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import quote

from web import scan_pins
from web.scan_pins import PinError

logger = logging.getLogger("localspark.governance")

MAX_LOG_FILES = 100_000
_BATCH_BYTES = 64 * 1024 * 1024
_Z85 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ.-:+=^!/*?&<>()[]{}@%$#"
_MIRROR = re.compile(r"[^\s'\"]*/\.metadata/remote_logs/([0-9a-f]{32})/[0-9a-f]{32}")
_REMOTE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCAN = re.compile(r"\bdelta_scan\(\s*'((?:[^']|'')+)'", re.IGNORECASE)
_LOCKS: Dict[str, threading.Lock] = {}
_LOCK = threading.Lock()


def is_remote(path: str) -> bool:
    return bool(_REMOTE.match(path)) and not path.lower().startswith("file://")


def logs_dir() -> str:
    return os.path.join(scan_pins.warehouse_dir(), ".metadata", "remote_logs")


def _key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:32]


def _clean(url: str) -> str:
    u = url.strip().rstrip("/")
    scheme, _, rest = u.partition("://")
    if not rest or re.search(r"[*?\[\]\\]", u) or any(ord(c) < 32 for c in u) or ".." in rest.split("/"):
        raise PinError(f"'{url}' is not the plain address of a table's folder.")
    return f"{scheme.lower()}://{rest}"


# ---------------------------------------------------------------- checking and rewriting

def _vector_file(where: str) -> str:
    """The file of a 'u' deletion vector, relative to the table: <prefix/>deletion_vector_<uuid>.bin"""
    prefix, text = where[:-20], where[-20:]
    raw = b""
    for i in range(0, 20, 5):
        n = 0
        for ch in text[i:i + 5]:
            n = n * 85 + _Z85.index(ch)
        raw += struct.pack(">I", n)
    return (prefix + "/" if prefix else "") + f"deletion_vector_{uuid.UUID(bytes=raw)}.bin"


def _nullable(t):
    """A type without "not null" inside: pyarrow refuses such a field below a struct that is null in some rows (every log row has one
    action and nulls for the others). Readers of a checkpoint go by the names."""
    import pyarrow as pa
    if pa.types.is_struct(t):
        return pa.struct([pa.field(f.name, _nullable(f.type), metadata=f.metadata) for f in t])
    if pa.types.is_list(t):
        return pa.list_(pa.field(t.value_field.name, _nullable(t.value_type), metadata=t.value_field.metadata))
    return t


class _Rewriter:
    def __init__(self, url: str):
        self.url = url
        scheme, _, rest = url.partition("://")
        self.base = f"{scheme}://{quote(rest, safe='/@:=+,;!$&()~')}/"
        self.vectors: Set[str] = set()

    def path(self, path: str) -> str:
        return path if path.startswith(self.url + "/") else self.base + path

    def action(self, act: Optional[dict]) -> None:
        """Checks an add / remove and notes its deletion vector. Raises PinError."""
        scan_pins._check_action(act, None, self.url)
        dv = (act or {}).get("deletionVector")
        if dv and dv.get("storageType") == "u":
            try:
                self.vectors.add(_vector_file(dv["pathOrInlineDv"]))
            except (ValueError, struct.error):
                raise PinError("The table's Delta log names a deletion vector outside the table.") from None

    def json(self, data: bytes) -> bytes:
        out = []
        for line in data.split(b"\n"):
            if not line.strip():
                continue
            rec = json.loads(line, object_pairs_hook=scan_pins._no_duplicates)
            scan_pins._check_action(None, rec.get("sidecar"), None)
            for kind in ("add", "remove"):
                if rec.get(kind) is not None:
                    self.action(rec[kind])
                    rec[kind]["path"] = self.path(rec[kind]["path"])
            rec.pop("cdc", None)                                         # change files are never part of a scan
            if rec:
                out.append(json.dumps(rec).encode())
        return b"\n".join(out) + b"\n"

    def parquet(self, data: bytes, dest: str) -> None:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(pa.BufferReader(data))
        schema = pa.schema([pa.field(f.name, _nullable(f.type), metadata=f.metadata) for f in pf.schema_arrow])
        with pq.ParquetWriter(dest, schema) as writer:
            for batch in pf.iter_batches():
                cols = [c.cast(f.type) if c.type != f.type else c for c, f in zip(batch.columns, schema)]
                for i, f in enumerate(schema):
                    if f.name == "sidecar":
                        for rec in cols[i].to_pylist():
                            scan_pins._check_action(None, rec, None)
                    if f.name not in ("add", "remove") or not pa.types.is_struct(f.type):
                        continue
                    kids = list(f.type)
                    names = [k.name for k in kids]
                    want = [n for n in ("path", "deletionVector") if n in names]
                    flat = cols[i].flatten()                             # with the struct's own nulls applied
                    given = cols[i].is_valid().to_pylist()
                    seen = {n: flat[names.index(n)].to_pylist() for n in want}
                    paths = []
                    for r, there in enumerate(given):
                        act = {n: seen[n][r] for n in want} if there else None
                        self.action(act)
                        paths.append(self.path(act["path"]) if act else None)
                    flat[names.index("path")] = pa.array(paths, type=kids[names.index("path")].type)
                    cols[i] = pa.StructArray.from_arrays(flat, fields=kids, mask=pc.is_null(cols[i]))
                writer.write_batch(pa.record_batch(cols, schema=schema))


# ---------------------------------------------------------------- the mirror

def _first_line(exc: Exception) -> str:
    return str(exc).strip().split("\n")[0][:300]


def _list_log(url: str, con) -> Dict[str, Tuple[int, str]]:
    """name below _delta_log -> (size, time) of the commits, checkpoints and sidecars."""
    prefix = f"{url}/_delta_log/"
    try:
        rows = con.execute("SELECT filename, size, last_modified::VARCHAR FROM read_blob(?)", [prefix + "**"]).fetchall()
    except Exception as exc:
        if "No files found" in str(exc):
            return {}
        raise PinError(f"The Delta log of '{url}' cannot be read: {_first_line(exc)}") from None
    out = {}
    for name, size, when in rows:
        at = name.find("/_delta_log/")
        rel = name[at + len("/_delta_log/"):] if name.startswith(prefix) else None
        if rel and (scan_pins._LOG_FILE.match(rel) or re.fullmatch(r"_sidecars/[0-9A-Za-z._-]+\.parquet", rel)):
            out[rel] = (int(size), str(when))
    if len(out) > MAX_LOG_FILES:
        raise PinError(f"The Delta log of '{url}' has more than {MAX_LOG_FILES:,} files.")
    return out


def _fetch(url: str, rels: List[str], sizes: Dict[str, int], con):
    """(relative name, content) in batches, so that a long log does not fill the memory."""
    i = 0
    while i < len(rels):
        batch, total = [], 0
        while i < len(rels) and (not batch or total + sizes.get(rels[i], 0) <= _BATCH_BYTES):
            batch.append(rels[i])
            total += sizes.get(rels[i], 0)
            i += 1
        try:
            rows = con.execute("SELECT filename, content FROM read_blob(?)", [[f"{url}/{r}" for r in batch]]).fetchall()
        except Exception as exc:
            raise PinError(f"The Delta log of '{url}' cannot be read: {_first_line(exc)}") from None
        for name, content in rows:
            yield name[len(url) + 1:], content


def _write(dest: str, put) -> None:
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    tmp = os.path.join(os.path.dirname(dest), f".{uuid.uuid4().hex}.tmp")
    try:
        put(tmp)
        os.rename(tmp, dest)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _put_bytes(data: bytes):
    def put(path):
        with open(path, "wb") as f:
            f.write(data)
    return put


def _add(url: str, root: str, rels: List[str], sizes: Dict[str, Tuple[int, str]], con) -> None:
    """Fetches, checks and stores log files: the sidecars and deletion vectors first, then the log in the order of its names, so a
    reader of the folder never sees an entry before what it needs."""
    rw = _Rewriter(url)
    staged: List[Tuple[str, str]] = []
    stage = os.path.join(root, f".{uuid.uuid4().hex}")
    os.makedirs(stage, mode=0o700)
    try:
        for rel, data in _fetch(url, [f"_delta_log/{r}" for r in rels], {f"_delta_log/{r}": s for r, (s, _) in sizes.items()}, con):
            tmp = os.path.join(stage, uuid.uuid4().hex)
            try:
                if rel.endswith(".json"):
                    _put_bytes(rw.json(bytes(data)))(tmp)
                else:
                    rw.parquet(bytes(data), tmp)
            except PinError:
                raise
            except Exception as exc:
                raise PinError(f"The table's Delta log cannot be verified ({type(exc).__name__} in {os.path.basename(rel)}).") from exc
            staged.append((rel, tmp))
        for rel in sorted(rw.vectors):
            dest = os.path.join(root, rel)
            if os.path.exists(dest):
                continue
            try:
                for _, data in _fetch(url, [rel], {}, con):
                    _write(dest, _put_bytes(bytes(data)))
            except PinError as exc:
                logger.info("Deletion vector not copied (vacuumed?): %s", exc)      # needed only by a version that still uses it
        for rel, tmp in sorted(staged, key=lambda x: ("/_sidecars/" not in x[0], x[0])):
            dest = os.path.join(root, rel)
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            os.rename(tmp, dest)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _load(folder: str) -> dict:
    try:
        with open(os.path.join(folder, "state.json")) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def mirror(url: str, con) -> str:
    """The folder to scan instead of the remote Delta table `url`, brought up to date. `con`: a DuckDB connection or cursor that has the
    secrets for it. Raises PinError."""
    url = _clean(url)
    folder = os.path.join(logs_dir(), _key(url))
    with _LOCK:
        lock = _LOCKS.setdefault(url, threading.Lock())
    with lock:
        now = _list_log(url, con)
        if not now:
            raise PinError(f"'{url}' is not a Delta table (it has no log).")
        state = _load(folder)
        have = {k: tuple(v) for k, v in (state.get("files") or {}).items()}
        root = os.path.join(folder, state["generation"]) if state.get("generation") else None
        if root and have == now and os.path.isdir(root):
            os.utime(root)
            return root
        if not root or not os.path.isdir(root) or any(now.get(k) != v for k, v in have.items()):
            root, have = os.path.join(folder, uuid.uuid4().hex), {}
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(logs_dir(), 0o700)
        try:
            _add(url, root, sorted(k for k in now if k not in have), now, con)
        except BaseException:
            if not have:
                shutil.rmtree(root, ignore_errors=True)
            raise
        data = json.dumps({"url": url, "generation": os.path.basename(root), "files": now}).encode()
        _write(os.path.join(folder, "state.json"), _put_bytes(data))
        return root


def prune(max_age: Optional[float] = None) -> int:
    """Removes generations that are not the current one, and tables not read, for `max_age` seconds (default SCAN_PIN_HOURS)."""
    limit = time.time() - (scan_pins.max_age_seconds() if max_age is None else max_age)
    removed = 0
    try:
        tables = os.listdir(logs_dir())
    except FileNotFoundError:
        return 0
    for t in tables:
        folder = os.path.join(logs_dir(), t)
        url = _load(folder).get("url")
        with _LOCK:
            lock = _LOCKS.setdefault(url or t, threading.Lock())
        with lock:
            current = _load(folder).get("generation")
            for name in os.listdir(folder):
                p = os.path.join(folder, name)
                # the current one stays while the studio runs: its views name it, and every use brings it up to date first
                if name not in (current, "state.json") and os.path.isdir(p) and os.stat(p).st_mtime <= limit:
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
    return removed


# ---------------------------------------------------------------- names and texts

def public_text(text: str) -> str:
    """A text with mirror folders replaced by the address of their table."""
    if "remote_logs" not in text:
        return text
    return _MIRROR.sub(lambda m: _load(os.path.join(logs_dir(), m.group(1))).get("url") or "the table", text)


def url_of(path: str) -> Optional[str]:
    """The address of the bucket table whose checked log `path` is (exactly `<logs_dir>/<table key>/<generation>`), else None. Any
    generation counts: the caller reads `mirror(url, con)` again, never the folder it was given."""
    p = (path or "").rstrip("/")
    head = logs_dir().rstrip("/") + "/"
    m = re.fullmatch(r"([0-9a-f]{32})/[0-9a-f]{32}", p[len(head):]) if p.startswith(head) else None
    if not m:
        return None
    url = _load(os.path.join(logs_dir(), m.group(1))).get("url")
    return url if url and _key(url) == m.group(1) else None


def without_copies(text: str) -> str:
    """`text` without the checked log copies url_of() recognises (time travel writes them into the SQL it governs): what is left
    is checked for any other mention of the metadata folder."""
    if "remote_logs" not in text:
        return text
    return _MIRROR.sub(lambda m: "" if url_of(m.group(0)) else m.group(0), text)


def literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def view_body(url: str, con) -> str:
    """The SELECT of a view over the remote table: its checked log, or the reason why it is refused (raised when the view is read)."""
    try:
        return f"SELECT * FROM delta_scan({literal(mirror(url, con))})"
    except PinError as exc:
        logger.warning("Delta table %s is not readable: %s", url, exc)
        return f"SELECT error({literal(str(exc))}) AS refused"


def refusal(body_sql: str) -> Optional[str]:
    """Why the table behind a view of view_body() is refused, if it is."""
    m = re.search(r"\bSELECT\s+(?:main\.)?\"?error\"?\('((?:[^']|'')*)'\)\s+AS\s+\"?refused\"?", body_sql, re.IGNORECASE)
    return m.group(1).replace("''", "'") if m else None


def direct_scan(body_sql: Optional[str]) -> Optional[str]:
    """The remote address a view's definition reads in place, if any."""
    for m in _SCAN.finditer(body_sql or ""):
        if is_remote(m.group(1)):
            return m.group(1).replace("''", "'")
    return None


_installed = False


def install() -> None:
    """duckrun registers the tables of an attached bucket as views over `delta_scan('s3://...')`, at attach and at every refresh: make
    those views read the mirror. (duckrun is pinned; without this method every such view is refused by governance, never read in place.)"""
    global _installed
    if _installed:
        return
    from duckrun.session import DuckSession, _qid
    original = DuckSession._register_view

    def _register_view(self, catalog, schema, table):
        entry = self._catalogs[catalog]
        path = f"{entry.root_path}/{schema}/{table}"
        if not is_remote(path):
            return original(self, catalog, schema, table)
        self.con.execute(f"CREATE OR REPLACE VIEW {_qid(catalog)}.{_qid(schema)}.{_qid(table)} AS {view_body(path, self.con)}")
        return True

    DuckSession._register_view = _register_view
    _installed = True
