"""Screens show times as local ISO (2026-11-30 18:18:43), never in a locale's format (hand tests N5/N6).

Scans the studio page and the portal script for date formatting that depends on the browser's locale
(toLocaleDateString / toLocaleTimeString, or toLocaleString on a Date or a *_at value) and for calls of the
date helpers that do not exist. Numbers may still use toLocaleString (thousands separators).
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = ["web/templates/index.html", "web/static/portal/portal.js"]

PATTERNS = [
    (re.compile(r"\.toLocaleDateString\("), "toLocaleDateString"),
    (re.compile(r"\.toLocaleTimeString\("), "toLocaleTimeString"),
    (re.compile(r"new Date\([^;\"]*?\)\.toLocaleString\("), "Date.toLocaleString"),
    (re.compile(r"Intl\.DateTimeFormat"), "Intl.DateTimeFormat"),
    (re.compile(r"\bformatDate\("), "formatDate (no such method)"),
]

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("[PASS] " if ok else "[FAIL] ") + name + (f" | {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


for rel in FILES:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        lines = fh.read().split("\n")
    for rx, label in PATTERNS:
        hits = [f"{rel}:{i + 1}" for i, line in enumerate(lines) if rx.search(line)]
        check(f"{rel}: no {label}", not hits, ", ".join(hits))

# The helpers the screens use exist.
with open(os.path.join(ROOT, "web/templates/index.html"), encoding="utf-8") as fh:
    page = fh.read()
for helper in ("function dkwIsoLocal(", "isoTime(t)", "isoDay(t)", "isoWhen(v)"):
    check(f"index.html defines {helper}", helper in page)

print(f"\n{'FAILED' if failures else 'OK'}: {failures} failure(s)")
sys.exit(1 if failures else 0)
