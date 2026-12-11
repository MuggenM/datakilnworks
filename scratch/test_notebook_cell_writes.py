"""
A cell run must not undo what was saved while it ran (web/notebook_runner.execute_single_cell).

The run used to read the whole notebook, execute (seconds or minutes) and write the whole notebook back: text saved in
another cell, a cell added or deleted meanwhile were lost on disk. Shift+Enter now moves to the next cell at once (Jupyter
behaviour), so this happens whenever someone types on while a cell runs. The run now writes only its own cell, found again
by its id in the notebook as it is when the run ends.

Throwaway notebooks dir and warehouse, NOTEBOOK_KERNEL_ISOLATION=off (a plain local kernel).
"""
import os
import sys
import tempfile
import threading
import time

ROOT = tempfile.mkdtemp(prefix="nbwrites_")
os.environ["NOTEBOOKS_DIR"] = os.path.join(ROOT, "notebooks")
os.environ["WAREHOUSE_DIR"] = os.path.join(ROOT, "warehouse")
os.environ["NOTEBOOK_KERNEL_ISOLATION"] = "off"
os.makedirs(os.path.join(os.environ["NOTEBOOKS_DIR"], "Users", "admin"))
os.makedirs(os.environ["WAREHOUSE_DIR"])
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import nbformat  # noqa: E402
from nbformat.v4 import new_code_cell, new_notebook  # noqa: E402

from web import notebook_runner as nr  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else f" | {str(detail)[:500]}"))
    if not ok:
        failures.append(name)


REL = "Users/admin/writes.ipynb"
FULL = os.path.join(os.environ["NOTEBOOKS_DIR"], REL)


def fresh(cells):
    nb = new_notebook(cells=[new_code_cell(s) for s in cells])
    with open(FULL, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)


def read():
    return nbformat.read(FULL, as_version=4)


def text_of(c):
    return "".join(o.get("text", "") for o in c.get("outputs", []))


def run_in_background(index, source=None):
    box = {}
    t = threading.Thread(target=lambda: box.update(r=nr.execute_single_cell(REL, index, source, owner="admin")))
    t.start()
    return t, box


try:
    # warm the kernel so the timing below is about the cell, not the kernel start
    fresh(["print('warm')"])
    nr.execute_single_cell(REL, 1, None, owner="admin")

    print("1. a save in another cell while a cell runs")
    fresh(["import time; time.sleep(4); print('slow done')", "b = 1", "c = 1"])
    t, box = run_in_background(1)
    time.sleep(1.5)
    nr.save_cell_source(REL, 2, "b = 'typed while cell 1 ran'")
    t.join(60)
    nb = read()
    check("the run finished", box.get("r", {}).get("success") is True, box)
    check("cell 1 has its output", "slow done" in text_of(nb.cells[0]), nb.cells[0])
    check("the text saved in cell 2 meanwhile is kept", nb.cells[1].source == "b = 'typed while cell 1 ran'", nb.cells[1].source)

    print("2. a cell added below and one added above while a cell runs")
    fresh(["import time; time.sleep(4); print('slow 2')", "x = 2"])
    t, box = run_in_background(1)
    time.sleep(1.5)
    nr.add_new_cell(REL, 1, "code")          # below cell 1
    nr.add_new_cell(REL, 0, "markdown")      # above everything: cell 1 is now the second cell
    t.join(60)
    nb = read()
    check("all four cells are there", len(nb.cells) == 4, [c.cell_type for c in nb.cells])
    check("the cell added above stays first", nb.cells[0].cell_type == "markdown", nb.cells[0])
    check("the output lands on the cell that ran (now second)", "slow 2" in text_of(nb.cells[1]), nb.cells[1])
    check("the cell added below is empty and has no output", nb.cells[2].source == "" and not nb.cells[2].get("outputs"), nb.cells[2])
    check("the last cell is untouched", nb.cells[3].source == "x = 2" and not nb.cells[3].get("outputs"), nb.cells[3])

    print("3. the cell that ran is deleted meanwhile")
    fresh(["import time; time.sleep(4); print('gone')", "y = 3"])
    t, box = run_in_background(1)
    time.sleep(1.5)
    nr.delete_cell(REL, 1)
    t.join(60)
    nb = read()
    check("the deletion is kept", len(nb.cells) == 1 and nb.cells[0].source == "y = 3", [c.source for c in nb.cells])
    check("no output was written into another cell", not nb.cells[0].get("outputs"), nb.cells[0])

    print("4. a plain run still saves the edited text and output")
    fresh(["print(1)"])
    r = nr.execute_single_cell(REL, 1, "print('edited')", owner="admin")
    nb = read()
    check("source and output saved", nb.cells[0].source == "print('edited')" and "edited" in text_of(nb.cells[0]), nb.cells[0])
    check("the answer carries the output", "edited" in str(r.get("cell", {}).get("outputs")), r)
finally:
    print("ALL PASSED" if not failures else f"{len(failures)} FAILED")
    sys.stdout.flush()
    os._exit(1 if failures else 0)
