"""
dbutils.fs in LOCAL notebook kernels (admins: config/00_dkw_shim.py) must understand volume paths
`/Volumes/<catalog>/<schema>/<volume>/<path>` (also `dbfs:/Volumes/...`), like the sandbox shim does. They used to be joined onto
WAREHOUSE_DIR as `Volumes/...`, a folder that does not exist: `rm` silently did nothing and `ls` returned [].

The shim connects to the warehouse when it is loaded, so this test takes only the DBUtilsFS class (and module-level helpers it
names) from the shim's source. Runs anywhere: python scratch/test_local_dbutils_volumes.py

Section 6 starts a REAL IPython kernel with the installed startup shim (the image; CI) and checks spark.read on /Volumes, file
reads in general and a DataFrame's schema: duckrun's connection sits in schema `dbo`, DuckDB keeps temp views in `temp.main`, and
SQLFrame found a DataFrame's columns through its temp view filtered by the current schema, so every schema was empty and
spark.read looped until RecursionError (the shim's _LocalCatalog). Skipped where there is no installed shim or jupyter_client.
"""

import ast
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED_SHIM = "/root/.ipython/profile_default/startup/00_dkw_shim.py"     # in the image (CI has no config/ folder)
SHIM = next((p for p in (os.path.join(HERE, "..", "config", "00_dkw_shim.py"), INSTALLED_SHIM) if os.path.exists(p)))

failures = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -> {detail}" if not ok and detail != "" else ""))
    if not ok:
        failures.append(name)


def load_fs(warehouse):
    tree = ast.parse(open(SHIM, encoding="utf-8").read())
    wanted = [n for n in tree.body if (isinstance(n, ast.ClassDef) and n.name == "DBUtilsFS")
              or (isinstance(n, ast.FunctionDef) and n.name == "_spark_path")]
    ns = {"os": os, "shutil": shutil, "WAREHOUSE_DIR": warehouse}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), SHIM, "exec"), ns)
    return ns["DBUtilsFS"], ns.get("_spark_path")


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
        fs, spark_path = load_fs(wh)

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
        for bad in ("/Volumes", "/Volumes/", "dbfs:/Volumes", "/Volumes/warehouse/raw", "/Volumes/warehouse/raw/iot_stream/../../../../dbo",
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

        print("3. put / cp / mv")
        check("put writes a new volume file", fs.put("/Volumes/warehouse/raw/iot_stream/p/new.csv", "a\n1\n") is True
              and open(os.path.join(vol, "p", "new.csv")).read() == "a\n1\n")
        try:
            fs.put("/Volumes/warehouse/raw/iot_stream/p/new.csv", "other")
            check("put refuses to replace without overwrite", False, "no error")
        except FileExistsError:
            check("put refuses to replace without overwrite", open(os.path.join(vol, "p", "new.csv")).read() == "a\n1\n")
        check("put with overwrite=True replaces", fs.put("/Volumes/warehouse/raw/iot_stream/p/new.csv", "b\n2\n", overwrite=True)
              and open(os.path.join(vol, "p", "new.csv")).read() == "b\n2\n")
        check("cp copies a file", fs.cp("/Volumes/warehouse/raw/iot_stream/p/new.csv", "/Volumes/warehouse/raw/iot_stream/q/c.csv")
              and open(os.path.join(vol, "q", "c.csv")).read() == "b\n2\n" and os.path.exists(os.path.join(vol, "p", "new.csv")))
        local = os.path.join(wh, "..", os.path.basename(wh) + "_local")
        os.makedirs(local, exist_ok=True)
        try:
            check("cp from a volume to file:/", fs.cp("/Volumes/warehouse/raw/iot_stream/q/c.csv", "file:" + os.path.join(local, "c.csv"))
                  and open(os.path.join(local, "c.csv")).read() == "b\n2\n")
            check("cp from file:// into a volume", fs.cp("file://" + os.path.join(local, "c.csv"), "/Volumes/warehouse/raw/iot_stream/q/d.csv")
                  and os.path.exists(os.path.join(vol, "q", "d.csv")))
            check("ls of file:/ shows file: paths", [i["path"] for i in fs.ls("file:" + local)] == ["file:" + os.path.join(local, "c.csv")],
                  fs.ls("file:" + local))
        finally:
            shutil.rmtree(local, ignore_errors=True)
        try:
            fs.cp("/Volumes/warehouse/raw/iot_stream/q", "/Volumes/warehouse/raw/iot_stream/q2")
            check("cp of a folder without recurse is an error", False, "no error")
        except (IsADirectoryError, OSError):
            check("cp of a folder without recurse is an error", True)
        check("cp of a folder with recurse", fs.cp("/Volumes/warehouse/raw/iot_stream/q", "/Volumes/warehouse/raw/iot_stream/q2", recurse=True)
              and sorted(os.listdir(os.path.join(vol, "q2"))) == ["c.csv", "d.csv"])
        check("mv moves a file", fs.mv("/Volumes/warehouse/raw/iot_stream/q/c.csv", "/Volumes/warehouse/raw/iot_stream/m/c.csv")
              and os.path.exists(os.path.join(vol, "m", "c.csv")) and not os.path.exists(os.path.join(vol, "q", "c.csv")))
        check("mv of a folder with recurse", fs.mv("/Volumes/warehouse/raw/iot_stream/q2", "/Volumes/warehouse/raw/iot_stream/q3", recurse=True)
              and os.path.isdir(os.path.join(vol, "q3")) and not os.path.exists(os.path.join(vol, "q2")))
        try:
            fs.cp("/Volumes/warehouse/raw/iot_stream/missing.csv", "/Volumes/warehouse/raw/iot_stream/x.csv")
            check("cp of a missing file is an error", False, "no error")
        except FileNotFoundError:
            check("cp of a missing file is an error", True)

        print("4. spark.read paths")
        check("the shim has _spark_path", spark_path is not None)
        if spark_path:
            check("a /Volumes path becomes the volume's folder", spark_path("/Volumes/warehouse/raw/iot_stream/a.csv") == os.path.join(vol, "a.csv"))
            check("dbfs:/Volumes too", spark_path("dbfs:/Volumes/warehouse/raw/iot_stream/*.csv") == os.path.join(vol, "*.csv"))
            check("a list of paths", spark_path(["/Volumes/warehouse/raw/iot_stream/a.csv", "/tmp/x.csv"]) == [os.path.join(vol, "a.csv"), "/tmp/x.csv"])
            check("other paths are unchanged", spark_path("/tmp/x.parquet") == "/tmp/x.parquet" and spark_path(None) is None)

        print("5. old paths unchanged")
        check("a warehouse-relative path still works", [i["name"] for i in fs.ls("dbo")] == ["t1"])
        check("the dbo fallback still works", fs.ls("t1") == [])
    finally:
        shutil.rmtree(wh, ignore_errors=True)
    kernel_checks()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {failures}")
        sys.exit(1)
    print("All checks passed.")


def kernel_checks():
    print("6. a real kernel with the installed shim")
    try:
        import jupyter_client
    except ImportError:
        print("  [SKIP] no jupyter_client")
        return
    if not os.path.exists(INSTALLED_SHIM):
        print("  [SKIP] no installed shim (run inside the studio image)")
        return
    wh = tempfile.mkdtemp(prefix="dbutilskernel_")
    vol = os.path.join(wh, "volumes", "warehouse", "raw", "iot_stream")
    os.makedirs(vol)
    with open(os.path.join(vol, "k.csv"), "w") as f:
        f.write("x,y\n1,a\n2,b\n")
    km, kc = jupyter_client.manager.start_new_kernel(kernel_name="python3", env={**os.environ, "WAREHOUSE_DIR": wh})

    def run(code):
        out, mid = [], kc.execute(code)
        while True:
            m = kc.get_iopub_msg(timeout=300)
            if m["parent_header"].get("msg_id") != mid:
                continue
            t = m["msg_type"]
            if t == "stream":
                out.append(m["content"]["text"])
            elif t == "error":
                out.append("ERROR " + m["content"]["ename"] + ": " + m["content"]["evalue"][:300])
            elif t == "status" and m["content"]["execution_state"] == "idle":
                return "".join(out).strip()
    try:
        r = run("print(spark.sql('select 1 as a').schema.simpleString())")
        check("a DataFrame has its schema", r == "struct<a:int>", r)
        r = run("print(spark.read.csv('/Volumes/warehouse/raw/iot_stream/k.csv', header=True).count())")
        check("spark.read.csv of a /Volumes file", r == "2", r)
        r = run("print(spark.read.format('csv').option('header', True).load('dbfs:/Volumes/warehouse/raw/iot_stream/*.csv').count())")
        check("spark.read.load with dbfs:/Volumes and a wildcard", r == "2", r)
        r = run(f"print(spark.read.csv('{os.path.join(vol, 'k.csv')}', header=True).collect()[1]['y'])")
        check("spark.read.csv of a plain file path", r == "b", r)
        r = run("dbutils.fs.put('/Volumes/warehouse/raw/iot_stream/p.csv', 'h\\n5\\n'); "
                "dbutils.fs.mv('/Volumes/warehouse/raw/iot_stream/p.csv', '/Volumes/warehouse/raw/iot_stream/old/p.csv'); "
                "print(spark.read.csv('/Volumes/warehouse/raw/iot_stream/old/p.csv', header=True).collect()[0]['h'])")
        check("put + mv + read in a kernel", r == "5", r)
        r = run("kiln.fs.put('/Volumes/warehouse/raw/iot_stream/q.csv', 'h\\n6\\n'); "
                "print(kiln is dbutils, spark.read.csv('/Volumes/warehouse/raw/iot_stream/q.csv', header=True).collect()[0]['h'])")
        check("kiln is the documented name, dbutils the same object", r == "True 6", r)
        # Writes: df.write to /Volumes paths lands in the volume's folder (a missing sub folder is made), reads back.
        r = run("spark.createDataFrame([(1, 'a'), (2, 'b')], ['n', 's']).write.csv('/Volumes/warehouse/raw/iot_stream/out/w.csv', header=True); "
                "print(spark.read.csv('/Volumes/warehouse/raw/iot_stream/out/w.csv', header=True).count())")
        check("df.write.csv to a /Volumes path", r == "2" and os.path.isfile(os.path.join(vol, "out", "w.csv")), r)
        r = run("spark.createDataFrame([(1, 'a')], ['n', 's']).write.csv('/Volumes/warehouse/raw/iot_stream/out/w.csv')")
        check("df.write.csv refuses an existing file without a mode", r.startswith("ERROR"), r)
        r = run("spark.createDataFrame([(7, 'z')], ['n', 's']).write.mode('overwrite').csv('/Volumes/warehouse/raw/iot_stream/out/w.csv', header=True); "
                "print(spark.read.csv('/Volumes/warehouse/raw/iot_stream/out/w.csv', header=True).collect()[0]['n'])")
        check("df.write.mode('overwrite').csv replaces it", r == "7", r)
        r = run("spark.createDataFrame([(3,)], ['n']).write.parquet('dbfs:/Volumes/warehouse/raw/iot_stream/pq/w.parquet'); "
                "print(spark.read.parquet('/Volumes/warehouse/raw/iot_stream/pq/w.parquet').collect()[0]['n'])")
        check("df.write.parquet to a dbfs:/Volumes path", r == "3" and os.path.isfile(os.path.join(vol, "pq", "w.parquet")), r)
        r = run("spark.createDataFrame([(4,)], ['n']).write.format('json').save('/Volumes/warehouse/raw/iot_stream/j/w.json'); "
                "print(spark.read.json('/Volumes/warehouse/raw/iot_stream/j/w.json').collect()[0]['n'])")
        check("df.write.format('json').save to a /Volumes path", r == "4", r)
        r = run("spark.createDataFrame([(1,)], ['n']).write.csv('/Volumes/warehouse/raw/../../x.csv')")
        check("df.write to a /Volumes path with '..' is refused", "not allowed" in r, r)
        plain = os.path.join(wh, "plain_w.csv")
        r = run(f"spark.createDataFrame([(5,)], ['n']).write.csv('{plain}', header=True); print('ok')")
        check("df.write.csv to a plain path still works", r == "ok" and os.path.isfile(plain), r)
    finally:
        km.shutdown_kernel(now=True)
        shutil.rmtree(wh, ignore_errors=True)


if __name__ == "__main__":
    main()
