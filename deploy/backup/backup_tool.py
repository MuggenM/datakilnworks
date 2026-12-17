#!/usr/bin/env python3
"""The part of the backup that works on the files (deploy/backup/README.md). Runs inside a container of the studio image, without network, as
`python -I /tool.py <command>`; backup.sh and restore.sh call it.

  size                       bytes of everything that will be copied
  copy [--final]             /src -> /staging/data. The first pass runs while the services write; the final one, while they are paused,
                             copies what changed since
  check <root>               checks <root>/data; prints JSON with the counts and the problems
  manifest                   check /staging and write manifest.json and files.json (time, commit and label from the environment)
  verify <root>              the files of a restored backup are exactly the ones in its files.json, and the check passes
"""
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import urllib.parse

SRC, STAGING = "/src", "/staging"
STATE = "/tmp/first-pass.json"
# Made again by the studio: temporary hard links (governance scan pins) and dbt's build output.
SKIP = {"warehouse/.metadata/scan_pins", "dbt_project/target", "dbt_project/logs"}
DATABASE_SUFFIXES = (".db", ".duckdb", "-wal", "-journal", ".wal")
RACY_SECONDS = 2.0


def walk(root):
    """(relative path, lstat) of everything below root, folders before their content; links are never followed."""
    def below(rel):
        try:
            entries = sorted(os.scandir(os.path.join(root, rel) if rel else root), key=lambda e: e.name)
        except FileNotFoundError:
            return
        for e in entries:
            r = f"{rel}/{e.name}" if rel else e.name
            if r in SKIP or e.name.endswith((".db-shm",)):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:                           # gone while the services run: the final pass decides
                continue
            yield r, st
            if stat.S_ISDIR(st.st_mode):
                yield from below(r)
    yield from below("")


def cmd_size():
    print(sum(st.st_size for _, st in walk(SRC) if stat.S_ISREG(st.st_mode)))


def _mark(st):
    return [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def cmd_copy(final):
    dst_root = os.path.join(STAGING, "data")
    os.makedirs(dst_root, exist_ok=True)
    before = {}
    if final:
        with open(STATE, encoding="utf-8") as f:
            before = json.load(f)
    seen, marks, inodes, folders, copied = set(), {}, {}, [], 0
    for rel, st in walk(SRC):
        src, dst = os.path.join(SRC, rel), os.path.join(dst_root, rel)
        mode = st.st_mode
        try:
            if stat.S_ISDIR(mode):
                if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isdir(dst)):
                    _remove(dst)
                os.makedirs(dst, exist_ok=True)
                folders.append((dst, st))
            elif stat.S_ISLNK(mode):
                _remove(dst)
                os.symlink(os.readlink(src), dst)
                os.chown(dst, st.st_uid, st.st_gid, follow_symlinks=False)
            elif stat.S_ISREG(mode):
                # A change within the clock's resolution of the moment we looked could keep the same times: such a file counts as changed.
                old = before.get(rel)
                same = (final and old and old[0] == _mark(st) and old[1] - st.st_ctime > RACY_SECONDS
                        and not rel.endswith(DATABASE_SUFFIXES) and os.path.lexists(dst))
                marks[rel] = [_mark(st), time.time()]
                if not same:
                    _remove(dst)
                    twin = inodes.get((st.st_dev, st.st_ino)) if st.st_nlink > 1 else None
                    if twin:
                        os.link(twin, dst)
                    else:
                        shutil.copyfile(src, dst, follow_symlinks=False)
                        os.chown(dst, st.st_uid, st.st_gid)
                        os.chmod(dst, stat.S_IMODE(mode))
                        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
                        copied += 1
                if st.st_nlink > 1:
                    inodes.setdefault((st.st_dev, st.st_ino), dst)
            else:                                               # sockets, pipes: nothing to keep
                continue
        except FileNotFoundError:
            if final:
                raise                                           # nothing may disappear while the services are paused
            continue
        seen.add(rel)
    for rel, _ in list(_below_first(dst_root)):
        if rel not in seen:
            _remove(os.path.join(dst_root, rel))
    for dst, st in reversed(folders):
        if os.path.isdir(dst):
            os.chown(dst, st.st_uid, st.st_gid)
            os.chmod(dst, stat.S_IMODE(st.st_mode))
            os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(marks, f)
    print(f"{len(seen)} entries, {copied} files copied")


def _below_first(root):
    """Like walk, but the content before its folder (for removing) and without leaving anything out."""
    for base, dirs, names in os.walk(root, topdown=False):
        for n in names + dirs:
            p = os.path.join(base, n)
            yield os.path.relpath(p, root), p


# ── the check ────────────────────────────────────────────────────────────────

def _scratch_copy(path, folder, extras):
    """Databases are opened on a copy: opening one may replay its journal, and the backup must stay what was copied."""
    target = os.path.join(folder, os.path.basename(path))
    for x in ("",) + extras:
        if os.path.isfile(path + x):
            shutil.copyfile(path + x, target + x)
    return target


def _check_sqlite(path):
    with open(path, "rb") as f:
        head = f.read(16)
    if not head:
        return                                                  # created, never written
    if head != b"SQLite format 3\0":
        raise ValueError("not a SQLite database")
    with tempfile.TemporaryDirectory() as d:
        c = sqlite3.connect(_scratch_copy(path, d, ("-wal", "-journal")))
        try:
            answer = c.execute("PRAGMA integrity_check").fetchone()[0]
            if answer != "ok":
                raise ValueError(answer[:200])
        finally:
            c.close()


def _accounts(path):
    with tempfile.TemporaryDirectory() as d:
        c = sqlite3.connect(_scratch_copy(path, d, ("-wal", "-journal")))
        try:
            return c.execute("SELECT count(*) FROM users").fetchone()[0]
        finally:
            c.close()


def _check_duckdb(path):
    import duckdb
    with tempfile.TemporaryDirectory() as d:
        c = duckdb.connect(_scratch_copy(path, d, (".wal",)))
        try:
            c.execute("SELECT count(*) FROM duckdb_tables()").fetchone()
        finally:
            c.close()


def _check_delta(folder):
    import pyarrow as pa
    from deltalake import DeltaTable
    missing = 0
    for row in pa.table(DeltaTable(folder).get_add_actions(flatten=True)).to_pylist():
        sizes = [os.path.getsize(p) for p in (os.path.join(folder, row["path"]), os.path.join(folder, urllib.parse.unquote(row["path"])))
                 if os.path.isfile(p)]
        if row["size_bytes"] not in sizes:
            missing += 1
    if missing:
        raise ValueError(f"{missing} data file(s) missing or of the wrong size")


def check(root):
    data = os.path.join(root, "data")
    problems, counts = [], {"tables": 0, "databases": 0, "accounts": 0}
    names = set()

    def attempt(kind, rel, fn, *args):
        try:
            fn(*args)
            counts[kind] += 1
        except Exception as exc:                                # a panic in a library is a BaseException: the command then fails, which is right
            problems.append(f"{rel}: {str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__}")

    for rel, st in walk(data):
        path, name = os.path.join(data, rel), os.path.basename(rel)
        system = not rel.startswith(("warehouse/", "notebooks/", "dbt_project/", "sandbox-state/", "extra/")) or rel.startswith("warehouse/.metadata/")
        if stat.S_ISREG(st.st_mode):
            if system:
                names.add(name)
                if name.endswith(".db"):
                    attempt("databases", rel, _check_sqlite, path)
                if name == "auth.db" and st.st_size:
                    try:
                        counts["accounts"] = _accounts(path)
                    except sqlite3.Error:
                        pass                                    # named by the integrity check already, or counted as no account below
            elif rel.count("/") == 1 and name.endswith(".duckdb"):
                attempt("databases", rel, _check_duckdb, path)
        elif stat.S_ISDIR(st.st_mode) and name == "_delta_log" and rel.startswith("warehouse/") \
                and not rel.startswith(("warehouse/.metadata/", "warehouse/volumes/")) and os.listdir(path):
            attempt("tables", os.path.dirname(rel), _check_delta, os.path.dirname(path))
    for needed in ("warehouse", "notebooks"):
        if not os.path.isdir(os.path.join(data, needed)):
            problems.append(f"{needed}: missing")
    for needed in ("auth.db", "jwt_secret", "governance_salt"):
        if needed not in names:
            problems.append(f"{needed}: missing")
    if not counts["accounts"]:
        problems.append("auth.db: no accounts")
    return dict(counts, problems=problems)


def _list_files(root):
    """Every file of the backup with its size and SHA-256, every link with its target."""
    out = {}
    for rel, p in _below_first(root):
        if rel in ("manifest.json", "files.json"):
            continue
        if os.path.islink(p):
            out[rel] = ["link", os.readlink(p)]
        elif os.path.isfile(p):
            with open(p, "rb") as f:
                out[rel] = [os.path.getsize(p), hashlib.file_digest(f, "sha256").hexdigest()]
    return out


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def cmd_manifest():
    result = check(STAGING)
    files = _list_files(STAGING)
    with open(os.path.join(STAGING, "files.json"), "w", encoding="utf-8") as f:
        json.dump(files, f, sort_keys=True)
    parts = {}
    for rel, (size, _) in files.items():
        if rel.startswith("data/") and size != "link":
            part = rel.split("/")[1]
            parts[part] = parts.get(part, 0) + size
    for part in os.listdir(os.path.join(STAGING, "data")):
        parts.setdefault(part, 0)
    manifest = dict(result, created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), commit=os.getenv("DKW_COMMIT", ""),
                    label=os.getenv("DKW_LABEL", ""), parts=parts, files=len(files), files_sha256=_sha(os.path.join(STAGING, "files.json")))
    with open(os.path.join(STAGING, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
    return _print(result)


def _print(result):
    for p in result["problems"]:
        print(f"PROBLEM {p!r}")
    print(f"checked: {result['tables']} table(s), {result['databases']} database(s), {result['accounts']} account(s)")
    return 3 if result["problems"] else 0


def cmd_verify(root):
    with open(os.path.join(root, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    bad = []
    if _sha(os.path.join(root, "files.json")) != manifest["files_sha256"]:
        bad.append("files.json: not the one this backup was made with")
    with open(os.path.join(root, "files.json"), encoding="utf-8") as f:
        want = json.load(f)
    have = _list_files(root)
    for rel in sorted(set(want) | set(have)):
        if want.get(rel) != have.get(rel):
            bad.append(f"{rel}: " + ("missing" if rel not in have else "not in the backup" if rel not in want else "changed"))
    result = check(root)
    result["problems"] = bad[:50] + result["problems"]
    print(f"backup of {manifest['created']}, commit {manifest['commit'][:12] or 'unknown'}, label {manifest['label'] or 'none'}")
    return _print(result)


def main(argv):
    command = argv[0] if argv else ""
    if command == "size":
        return cmd_size()
    if command == "copy":
        return cmd_copy("--final" in argv)
    if command == "manifest":
        return cmd_manifest()
    if command == "check":
        return _print(check(argv[1]))
    if command == "verify":
        return cmd_verify(argv[1])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
