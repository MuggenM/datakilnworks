#!/usr/bin/env python3
"""
Lists notebooks of non-admins (and Shared ones) whose code reads or writes table files directly: since notebooks of everyone but
admins run in the notebook sandbox (GOVERNANCE_NOTEBOOK_EXECUTION=admin_local), such code fails there and must use spark.table /
spark.sql / df.write.saveAsTable / /Volumes/... instead.

Usage: python scratch/find_direct_file_notebooks.py <notebooks dir> [admin name ...]
       (default admin names: admin). Prints one line per finding: owner, notebook, cell, what matched. Always exits 0.
"""

import json
import os
import re
import sys

PATTERNS = [
    ("warehouse path", re.compile(r"/workspace/warehouse|WAREHOUSE_DIR")),
    ("duckrun", re.compile(r"\bduckrun\b")),
    ("deltalake", re.compile(r"\bdeltalake\b|\bwrite_deltalake\b|\bDeltaTable\b")),
    ("dbutils.fs outside /Volumes", re.compile(r"dbutils\.fs\.\w+\(\s*['\"](?!(?:dbfs:)?/Volumes/|file:)")),
    ("file read of a table folder", re.compile(r"read_(?:parquet|csv|json)\s*\(\s*['\"](?!/Volumes/)[^'\"]*_delta_log|delta_scan\s*\(")),
]


def cells_of(path):
    try:
        with open(path, encoding="utf-8") as f:
            nb = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for i, cell in enumerate(nb.get("cells") or [], start=1):
        if cell.get("cell_type") == "code":
            src = cell.get("source") or ""
            out.append((i, "".join(src) if isinstance(src, list) else str(src)))
    return out


def main():
    if len(sys.argv) < 2:
        print(__doc__.strip())
        return
    root = sys.argv[1]
    admins = set(sys.argv[2:]) or {"admin"}
    found = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        rel_dir = os.path.relpath(dirpath, root)
        parts = rel_dir.split(os.sep)
        if parts[0] == "Users" and len(parts) > 1:
            owner = parts[1]
        elif parts[0] == "Shared":
            owner = "(Shared)"
        else:
            continue
        if owner in admins:
            continue
        for name in sorted(filenames):
            if not name.endswith((".ipynb", ".py")):
                continue
            path = os.path.join(dirpath, name)
            cells = cells_of(path) if name.endswith(".ipynb") else [(1, open(path, encoding="utf-8", errors="replace").read())]
            for idx, src in cells:
                src = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))   # comments do not run
                for what, rx in PATTERNS:
                    if rx.search(src):
                        found += 1
                        print(f"{owner}\t{os.path.relpath(path, root)}\tcell {idx}\t{what}")
    print(f"{found} finding(s).")


if __name__ == "__main__":
    main()
