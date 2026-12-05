"""
dbutils.fs in LOCAL notebook kernels (admins: config/00_databricks_shim.py) must understand Databricks volume paths
`/Volumes/<catalog>/<schema>/<volume>/<path>` (also `dbfs:/Volumes/...`), like the sandbox shim does. They used to be joined onto
WAREHOUSE_DIR as `Volumes/...`, a folder that does not exist: `rm` silently did nothing and `ls` returned [].

The shim connects to the warehouse when it is loaded, so this test takes only the DBUtilsFS class (and module-level helpers it
names) from the shim's source. Runs anywhere: python scratch/test_local_dbutils_volumes.py
"""

import ast
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SHIM = os.path.join(HERE, "..", "config", "00_databricks_shim.py")

failures = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -> {detail}" if not ok and detail != "" else ""))
    if not ok:
        failures.append(name)


def load_fs(warehouse):
    tree = ast.parse(open(SHIM, encoding="utf-8").read())
    wanted = [n for n in tree.body if (isinstance(n, ast.ClassDef) and n.name == "DBUtilsFS")
              or (isinstance(n, (ast.FunctionDef, ast.Assign)) and False)]
    ns = {"os": os, "shutil": shutil, "WAREHOUSE_DIR": warehouse}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), SHIM, "exec"), ns)
    return ns["DBUtilsFS"]


def main():
    wh = tempfile.mkdtemp(prefix="dbutilsvol_")
    try:
        vol = os.path.join(wh, "volumes", "warehouse", "raw", "iot_stream")
        os.makedirs(os.path.join(vol, "sub"))
        with open(os.path.join(vol, "a.csv"), "w") as f:
            f.write("x\n1\n")
        with open(os.path.join(vol, "sub", "b.csv"), "w") as f:
            f.write("y\n")
        os.makedirs(os.path.join(wh, "dbo", "t1"))
        fs = load_fs(wh)

        print("1. /Volumes paths")
        names = sorted(i["name"] for i in fs.ls("/Volumes/warehouse/raw/iot_stream"))
        check("ls of a volume lists its files", names == ["a.csv", "sub"], names)
        names = sorted(i["name"] for i in fs.ls("dbfs:/Volumes/warehouse/raw/iot_stream/"))
        check("dbfs:/Volumes works too", names == ["a.csv", "sub"], names)
        paths = sorted(i["path"] for i in fs.ls("/Volumes/warehouse/raw/iot_stream"))
        check("listed paths are /Volumes paths", paths == ["/Volumes/warehouse/raw/iot_stream/a.csv",
                                                          "/Volumes/warehouse/raw/iot_stream/sub"], paths)
        check("head reads a volume file", fs.head("/Volumes/warehouse/raw/iot_stream/a.csv") == "x\n1\n")
        fs.mkdirs("/Volumes/warehouse/raw/iot_stream/new/deeper")
        check("mkdirs makes the folder inside the volume", os.path.isdir(os.path.join(vol, "new", "deeper")))
        check("rm of a volume file returns True", fs.rm("/Volumes/warehouse/raw/iot_stream/a.csv") is True)
        check("... and the file is gone", not os.path.exists(os.path.join(vol, "a.csv")))
        check("rm of a folder with recurse", fs.rm("/Volumes/warehouse/raw/iot_stream/sub", recurse=True) is True
              and not os.path.exists(os.path.join(vol, "sub")))
        check("rm of a missing file returns False", fs.rm("/Volumes/warehouse/raw/iot_stream/nope.csv") is False)

        print("2. refusals")
        for bad in ("/Volumes/warehouse/raw", "/Volumes/warehouse/raw/iot_stream/../../../../dbo",
                    "/Volumes/warehouse/../x/iot_stream/f"):
            try:
                fs.ls(bad)
                check(f"refused: {bad}", False, "no error")
            except ValueError:
                check(f"refused: {bad}", True)
        try:
            fs.rm("/Volumes/warehouse/raw/iot_stream/new")
            check("rm of a folder without recurse is an error", False, "no error")
        except (IsADirectoryError, OSError):
            check("rm of a folder without recurse is an error", True)

        print("3. old paths unchanged")
        check("a warehouse-relative path still works", [i["name"] for i in fs.ls("dbo")] == ["t1"])
        check("the dbo fallback still works", fs.ls("t1") == [])
    finally:
        shutil.rmtree(wh, ignore_errors=True)
    if failures:
        print(f"{len(failures)} check(s) FAILED: {failures}")
        sys.exit(1)
    print("All checks passed.")


if __name__ == "__main__":
    main()
