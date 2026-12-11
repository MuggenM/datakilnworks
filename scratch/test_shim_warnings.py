"""
Both notebook startup files (local kernels: config/00_dkw_shim.py; sandboxed kernels: sandbox/shim.py) silence pandas'
"only supports SQLAlchemy connectable" UserWarning: SQLFrame's toPandas() hands pandas the DuckDB connection, so every
display() of a DataFrame printed it (hand test after N13). Every other warning must still show.

Runs a REAL IPython kernel per shim, executes the shim's source in it, then a DataFrame display and an unrelated warning.
"""
import os
import sys
import tempfile

import jupyter_client

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL = next(p for p in (os.path.join(HERE, "..", "config", "00_dkw_shim.py"),
                         "/root/.ipython/profile_default/startup/00_dkw_shim.py") if os.path.exists(p))
SANDBOX = next((p for p in (os.path.join(HERE, "..", "sandbox", "shim.py"), "/opt/sandbox/shim.py") if os.path.exists(p)), None)

failures = []


def check(name, ok, detail=""):
    print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else f" | {str(detail)[:600]}"))
    if not ok:
        failures.append(name)


def run(kc, code):
    kc.execute(code)
    out = []
    while True:
        m = kc.get_iopub_msg(timeout=180)
        c, t = m["content"], m["msg_type"]
        if t == "stream":
            out.append(c["text"])
        elif t == "error":
            out.append("ERROR " + c["ename"] + ": " + c["evalue"])
        elif t == "status" and c["execution_state"] == "idle" and m["parent_header"].get("msg_id"):
            break
    return "".join(out)


def kernel_with(shim, label, env):
    km, kc = jupyter_client.manager.start_new_kernel(kernel_name="python3", env={**os.environ, **env})
    try:
        boot = run(kc, f"exec(compile(open({shim!r}).read(), {shim!r}, 'exec'))")
        check(f"{label}: the shim loads", "ERROR" not in boot, boot)
        out = run(kc, "df = spark.createDataFrame([(1, 'a'), (2, 'b')], ['n', 's'])\n"
                      "pdf = df.toPandas()\n"
                      "display(df)\n"
                      "print('rows', len(pdf))")
        check(f"{label}: a DataFrame converts and displays", "rows 2" in out and "ERROR" not in out, out)
        check(f"{label}: no pandas SQLAlchemy warning", "SQLAlchemy connectable" not in out, out)
        other = run(kc, "import warnings\nwarnings.warn('dkw other warning', UserWarning)")
        check(f"{label}: other warnings still show", "dkw other warning" in other, other)
    finally:
        km.shutdown_kernel(now=True)


wh = tempfile.mkdtemp(prefix="shimwarn_")
kernel_with(LOCAL, "local shim", {"WAREHOUSE_DIR": wh})
if SANDBOX:
    kernel_with(SANDBOX, "sandbox shim", {"DKW_GATEWAY_URL": "http://127.0.0.1:9", "DKW_TOKEN_FILE": os.path.join(wh, "token")})
else:
    check("sandbox shim found", False, "neither sandbox/shim.py nor /opt/sandbox/shim.py")

print("ALL PASSED" if not failures else f"{len(failures)} FAILED")
sys.exit(1 if failures else 0)
