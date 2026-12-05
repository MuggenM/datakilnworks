"""
Which warehouse tables each user's sandboxed notebook kernels have read (design
docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md, "Tags on DataFrame writes").

Rows a sandboxed kernel reads arrive through /api/sandbox/sql (web/sandbox_gateway.py), already masked and filtered for
its user. A user no policy applies to can still read a tagged column and write it into an untagged table with a DataFrame
write; web/sandbox_writes.py therefore copies the tags of every table recorded here onto the written columns of the same
name. The set is per USER, not per notebook: the sandbox writes one token file per uid, so the studio cannot tell which of
a user's notebooks made a request (more tags copied, never fewer). It lives in SQLite because sandboxed kernels run in their
own container and outlive a studio restart. It is NOT cleared when kernels stop (a kernel may have saved what it read in its home
or a volume, another kernel or a job of the user may still hold it): an entry counts for SANDBOX_READS_DAYS (default 30) after
the last read.

    record(owner, tables)    remember `catalog.schema.table` names (lower case) for owner
    tables_for(owner)        sorted list
    clear(owner)
"""

import os
import sqlite3
import time
from typing import Iterable, List


def _db_path() -> str:
    warehouse = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
    return os.path.join(warehouse, ".metadata", "sandbox_reads.db")


def _conn() -> sqlite3.Connection:
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS sandbox_reads (owner TEXT NOT NULL, table_name TEXT NOT NULL, "
                 "read_at REAL NOT NULL, PRIMARY KEY (owner, table_name))")
    return conn


def init_sandbox_reads_db() -> None:
    _conn().close()


def _norm(name: str) -> str:
    return ".".join(p.strip().strip('"').lower() for p in str(name).split(".") if p.strip())


def record(owner: str, tables: Iterable[str]) -> None:
    names = sorted({_norm(t) for t in tables or [] if t and _norm(t).count(".") == 2})
    if not owner or not names:
        return
    now = time.time()
    conn = _conn()
    try:
        with conn:
            conn.executemany("INSERT INTO sandbox_reads (owner, table_name, read_at) VALUES (?, ?, ?) "
                             "ON CONFLICT(owner, table_name) DO UPDATE SET read_at = excluded.read_at",
                             [(owner, n, now) for n in names])
    finally:
        conn.close()


def keep_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("SANDBOX_READS_DAYS", "30"))) * 86400
    except ValueError:
        return 30 * 86400.0


def tables_for(owner: str) -> List[str]:
    conn = _conn()
    try:
        return [r[0] for r in conn.execute("SELECT table_name FROM sandbox_reads WHERE owner = ? AND read_at >= ? ORDER BY table_name",
                                           (owner, time.time() - keep_seconds()))]
    finally:
        conn.close()


def clear(owner: str) -> None:
    conn = _conn()
    try:
        with conn:
            conn.execute("DELETE FROM sandbox_reads WHERE owner = ?", (owner,))
    finally:
        conn.close()


def tables_in(sql: str, default_catalog: str = "warehouse") -> List[str]:
    """`catalog.schema.table` of every table `sql` names (CTEs excluded), qualified with `default_catalog`. Parsed here, not taken
    from the governance result only: governance skips its table walk on installs without tags, and tags added later must still
    be copied for what was read before."""
    import sqlglot
    from sqlglot import exp
    out = set()
    try:
        trees = [t for t in sqlglot.parse(sql, read="duckdb") if t is not None]
    except Exception:
        return []
    for tree in trees:
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier) or not table.db or (table.name.lower() in ctes and not table.db):
                continue
            out.add(_norm(f"{table.catalog or default_catalog}.{table.db}.{table.name}"))
    return sorted(out)
