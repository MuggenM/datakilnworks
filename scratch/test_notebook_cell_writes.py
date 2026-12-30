"""
A cell run must not undo what was saved while it ran (web/notebook_runner.execute_single_cell).

The run used to read the whole notebook, execute (seconds or minutes) and write the whole notebook back: text saved in
another cell, a cell added or deleted meanwhile were lost on disk. Shift+Enter now moves to the next cell at once (Jupyter
behaviour), so this happens whenever someone types on while a cell runs. The run now writes only its own cell, found again
by its id in the notebook as it is when the run ends.

Throwaway notebooks dir and warehouse, NOTEBOOK_KERNEL_ISOLATION=off (a plain local kernel).
"""
import json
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

    print("5. cell ids and the AI-written mark (the notebook assistant)")
    import json as _json
    with open(FULL, "w", encoding="utf-8") as f:     # an old notebook (format 4.4): cells without ids
        _json.dump({"nbformat": 4, "nbformat_minor": 4, "metadata": {}, "cells": [
            {"cell_type": "code", "source": "a = 1", "metadata": {}, "outputs": [], "execution_count": None},
            {"cell_type": "markdown", "source": "# m", "metadata": {}}]}, f)
    nr.ensure_cell_ids(REL)
    first = [c.get("id") for c in read().cells]
    nr.save_cell_source(REL, 1, "a = 2")
    second = [c.get("id") for c in read().cells]
    check("ui_cells_have_ids: an old notebook's cells get unique ids", all(first) and len(set(first)) == 2, first)
    check("ui_cells_have_ids: ...stable across a save", first == second, (first, second))
    check("ui_cells_have_ids: ...and the page's cell data carries them", nr._parse_cell_for_ui(read().cells[0], 1).get("id") == first[0])
    fresh(["x = 1"])
    nr.save_cell_source(REL, 1, "print('ai')", ai={"provider": "local", "model": "m"})
    check("ai_mark_set_and_kept: a save with ai marks the cell", nr._parse_cell_for_ui(read().cells[0], 1).get("ai") == {"provider": "local", "model": "m"},
          read().cells[0].get("metadata"))
    check("ai_mark_set_and_kept: ...stored in metadata.dkw, never the request", read().cells[0].metadata.get("dkw") == {"ai_written": True, "provider": "local", "model": "m"},
          read().cells[0].metadata)
    nr.save_cell_source(REL, 1, "print('edited')")
    check("ai_mark_cleared_by_save_without_it", nr._parse_cell_for_ui(read().cells[0], 1).get("ai") is None and "dkw" not in read().cells[0].metadata,
          read().cells[0].metadata)
    nr.save_cell_source(REL, 1, "print('ai again')", ai={"provider": "local", "model": "m"})
    r = nr.execute_single_cell(REL, 1, None, owner="admin")
    check("ai_mark_cleared_by_run: a run clears the mark", nr._parse_cell_for_ui(read().cells[0], 1).get("ai") is None and r.get("cell", {}).get("ai") is None,
          (read().cells[0].metadata, r.get("cell")))
    nr.save_cell_source(REL, 1, "print('ai run all')", ai={"provider": "local", "model": "m"})
    r = nr.execute_all_cells(REL, owner="admin")
    check("ai_mark_cleared_by_run_all: Run All clears the mark (final review I1)", nr._parse_cell_for_ui(read().cells[0], 1).get("ai") is None
          and all(c.get("ai") is None for c in r.get("cells", [])), (read().cells[0].metadata, r.get("cells")))
    nr.save_cell_source(REL, 1, "print('ai crash')", ai={"provider": "local", "model": "m"})
    real_session = nr._session_and_move
    def _boom(*a, **k):
        raise RuntimeError("the kernel could not start")
    nr._session_and_move = _boom
    try:
        nr.execute_single_cell(REL, 1, None, owner="admin")
    except RuntimeError:
        pass
    nr._session_and_move = real_session
    check("follow-up 8: a run that fails to start still clears the mark (the user ran it)", nr._parse_cell_for_ui(read().cells[0], 1).get("ai") is None,
          read().cells[0].metadata)
    print("a NEW notebook gets stored cell ids (N76 run on the VPS: Ask AI stayed hidden in a new notebook)")
    from web import workspace as ws
    ws.create_workspace_item("Users/admin", "fresh.ipynb", "notebook")
    fresh = os.path.join(os.environ["NOTEBOOKS_DIR"], "Users/admin/fresh.ipynb")
    raw = json.load(open(fresh))
    check("a new notebook is written with an id on every cell (format 4.5 requires one)", raw["cells"] and all(c.get("id") for c in raw["cells"]),
          [c.get("id") for c in raw["cells"]])
    bare = os.path.join(os.environ["NOTEBOOKS_DIR"], "Users/admin/bare.ipynb")
    raw["cells"] = [{k: v for k, v in c.items() if k != "id"} for c in raw["cells"]]
    json.dump(raw, open(bare, "w"))                # format 4.5 WITHOUT ids (an older studio, another tool): nbformat invents them in memory
    nr.ensure_cell_ids("Users/admin/bare.ipynb")
    stored = [c.get("id") for c in json.load(open(bare))["cells"]]
    shown = [c.get("id") for c in ws.get_file_details("Users/admin/bare.ipynb").get("cells", [])]
    check("...and a 4.5 file without ids gets them stored, the same ones the page is sent", all(stored) and stored == shown, (stored, shown))
    nr.ensure_cell_ids("Users/admin/bare.ipynb")
    check("...which stay the same the next time", [c.get("id") for c in json.load(open(bare))["cells"]] == stored)
except BaseException:                     # an exception used to end in os._exit(0) below: the test "passed" after a crash
    import traceback
    traceback.print_exc()
    failures.append("the test raised")
finally:
    print("ALL PASSED" if not failures else f"{len(failures)} FAILED")
    sys.stdout.flush()
    os._exit(1 if failures else 0)
