#!/usr/bin/env python3
"""deploy/backup: a backup taken while the deployment writes is one moment, checked, encrypted; a restore of it works.
Host test (needs Docker, the studio image and bash; run with /usr/bin/python3). Everything is throwaway: the Compose project `dkwbkp`, whose
"studio" is a process that writes without a break: a counter into one database, then a row into a Delta table, then the counter into a second
database. A copy of ONE moment therefore has first >= rows >= second, at most one apart. A second table is replaced and vacuumed all the time: a
plain copy of it in use misses files. 40,000 small files lie between the databases and the tables in the order of copying, so that every pass
takes longer than a write: without them a copy was "one moment" by luck, also with the pause taken out of the script. Containers, volumes and folders are removed at the end."""
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKUP, RESTORE = (os.path.join(REPO, "deploy", "backup", n) for n in ("backup.sh", "restore.sh"))
PROJECT, IMAGE = "dkwbkp", "localspark-lakehouse-notebook"
# `docker compose build` (Compose 5) stamps the image with the project and service of the build, and every container made from it inherits
# them: the backup's helper then looked like a studio container and was paused with the services (the first run on the server). The test's
# services run from such an image.
LABELLED = "dkwbkp-labelled-image"
EXTRA = "dkwbkp-objstore"    # a container of no Compose project, like an S3 server with its own
AGE_URL = "https://github.com/FiloSottile/age/releases/download/v1.2.1/age-v1.2.1-linux-amd64.tar.gz"
AGE_SHA = "7df45a6cc87d4da11cc03a539a7470c15b1041ab2b396af088fe9990f7c79d50"
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
FAIL = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -> {str(detail)[-900:]}" if detail != "" and not ok else ""), flush=True)
    if not ok:
        FAIL.append(name)


def run(*cmd, env=None, timeout=600):
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


WRITER = '''
import sqlite3, pyarrow as pa
from deltalake import DeltaTable, write_deltalake
W = "/workspace/warehouse"
a = sqlite3.connect(W + "/.metadata/first.db", isolation_level=None); a.execute("PRAGMA journal_mode=WAL")
b = sqlite3.connect("/workspace/portal-state/second.db", isolation_level=None)
for c in (a, b):
    c.execute("CREATE TABLE IF NOT EXISTS n (v INTEGER)")
n = a.execute("SELECT coalesce(max(v), 0) FROM n").fetchone()[0]
while True:
    for _ in range(10):
        n += 1
        a.execute("INSERT INTO n VALUES (?)", (n,))
        write_deltalake(W + "/dbo/ticks", pa.table({"n": [n]}), mode="append")
        b.execute("INSERT INTO n VALUES (?)", (n,))
    write_deltalake(W + "/dbo/replaced", pa.table({"n": list(range(20000))}), mode="overwrite")
    DeltaTable(W + "/dbo/replaced").vacuum(retention_hours=0, enforce_retention_duration=False, dry_run=False)
    open("/tmp/ready", "w").close()
'''

READ = '''
import json, sqlite3, shutil, os, glob
from deltalake import DeltaTable
R = "/r/data"
def top(p):
    d = "/tmp/" + os.path.basename(p)
    for s in ("", "-wal", "-journal"):
        if os.path.exists(p + s): shutil.copy(p + s, d + s)
    return sqlite3.connect(d).execute("SELECT max(v), count(*) FROM n").fetchone()
t = DeltaTable(R + "/warehouse/dbo/ticks").to_pyarrow_table()["n"].to_pylist()
st = os.stat(R + "/notebooks/Users/alice/note.ipynb")
links = [os.stat(R + "/warehouse/volumes/v/" + n).st_ino for n in ("one.bin", "two.bin")]
print(json.dumps({"first": top(R + "/warehouse/.metadata/first.db"), "second": top(R + "/portal-state/second.db"),
  "rows": [max(t), len(t)], "replaced": DeltaTable(R + "/warehouse/dbo/replaced").to_pyarrow_table().num_rows,
  "owner": [st.st_uid, st.st_gid, oct(st.st_mode & 0o7777)], "hardlink": links[0] == links[1],
  "link": os.readlink(R + "/notebooks/Users/alice/link"), "odd": open(R + "/notebooks/Users/alice/a b \\u00e9\\n.txt").read(),
  "pins": os.path.exists(R + "/warehouse/.metadata/scan_pins"), "target": os.path.exists(R + "/dbt_project/target"),
  "env": open("/r/settings/.env").read(), "sandbox": os.path.exists(R + "/sandbox-state/home/20001/own.txt"),
  "pgtls": [open(R + "/pg-gateway-tls/server.crt").read(), oct(os.stat(R + "/pg-gateway-tls/server.key").st_mode & 0o777),
            os.stat(R + "/pg-gateway-tls/server.key").st_uid] if os.path.exists(R + "/pg-gateway-tls/server.key") else None,
  "extra": [[p[len(R):], open(p).read(), oct(os.stat(p).st_mode & 0o777), os.stat(p).st_uid] for p in glob.glob(R + "/extra/*/*/marker")],
  "manifest": json.load(open("/r/manifest.json"))}), flush=True)
os._exit(0)    # everything is read: Arrow's reader threads now and then abort Python while it shuts down ("terminate called ...")
'''

SAMPLES = '''
import os
A = "/n/Users/alice/"
open(A + "note.ipynb", "w").write("{}"); os.chown(A + "note.ipynb", 20001, 20000); os.chmod(A + "note.ipynb", 0o640)
open(A + "a b \\u00e9\\n.txt", "w").write("odd name"); os.symlink("/etc/passwd", A + "link")
open("/w/volumes/v/one.bin", "wb").write(b"x" * 1000); os.link("/w/volumes/v/one.bin", "/w/volumes/v/two.bin")
os.mkdir("/w/bulk")
for i in range(40000): open(f"/w/bulk/{i}", "w").write("x")
os.chown("/s", 29998, 29998); os.chmod("/s", 0o700)    # like root's folder for a normal user who restores: the host cannot look into it
os.makedirs("/w/.metadata/scan_pins/k"); open("/w/.metadata/scan_pins/k/f", "w").write("x")
'''


def compose_text(t):
    vols = f"""
      - {t}/warehouse:/workspace/warehouse
      - {t}/notebooks:/workspace/notebooks
      - {t}/dbt_project:/workspace/dbt_project
      - {REPO}/web:/workspace/web:ro
      - {REPO}/docs:/workspace/docs:ro
      - secrets:/workspace/secrets
      - compute:/workspace/compute-secrets
      - pstate:/workspace/portal-state
      - pdata:/workspace/portal-data"""
    return f"""
x-env: &env
  WAREHOUSE_DIR: /workspace/warehouse
  DKW_SECRETS_DIR: /workspace/secrets
  DKW_COMPUTE_SECRETS_DIR: /workspace/compute-secrets
  DKW_ACCOUNTS_DIR: /workspace/secrets/accounts
  DKW_PORTAL_STATE_DIR: /workspace/portal-state
  DKW_PORTAL_DATA_DIR: /workspace/portal-data
  INIT_ADMIN_USERNAME: admin
  INIT_ADMIN_PASSWORD_HASH: '{HASH.replace("$", "$$")}'
services:
  datakilnworks-init:
    image: {LABELLED}
    command: ["python", "-m", "web.init"]
    environment: *env
    volumes:{vols}
  datakilnworks-studio:
    image: {LABELLED}
    depends_on: {{datakilnworks-init: {{condition: service_completed_successfully}}}}
    command: ["python", "/writer.py"]
    stop_grace_period: 1s
    environment: *env
    volumes:{vols}
      - {t}/writer.py:/writer.py:ro
  datakilnworks-portal:
    image: {LABELLED}
    command: ["sleep", "infinity"]
    stop_grace_period: 1s
    volumes: ["pstate:/workspace/portal-state"]
  notebook-sandbox:
    image: {LABELLED}
    command: ["sh", "-c", "mkdir -p /sandbox/state/home/20001 && echo mine > /sandbox/state/home/20001/own.txt; sleep infinity"]
    stop_grace_period: 1s
    volumes: ["sandbox:/sandbox/state"]
  pg-gateway:
    image: {LABELLED}
    command: ["sh", "-c", "echo cert-marker-7731 > /var/lib/dkw-pg-tls/server.crt && echo k > /var/lib/dkw-pg-tls/server.key && chmod 600 /var/lib/dkw-pg-tls/server.key && chown -R 29996:29996 /var/lib/dkw-pg-tls; sleep infinity"]
    stop_grace_period: 1s
    volumes: ["pgtls:/var/lib/dkw-pg-tls"]
volumes:
  secrets:
  compute:
  pstate:
  pdata:
  sandbox:
  pgtls:
"""


def paused(name):
    return run("docker", "inspect", "-f", "{{.State.Paused}}", name).stdout.strip() == "true"


def states():
    out = run("docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT}", "--format",
              '{{.Label "com.docker.compose.service"}} {{.State}}').stdout
    return dict(x.split() for x in out.splitlines() if not x.startswith("datakilnworks-init"))


ALL_UP = {"datakilnworks-studio": "running", "datakilnworks-portal": "running", "notebook-sandbox": "running", "pg-gateway": "running"}


def get_age(t):
    """The `age` program, pinned by its SHA-256, in the test's own folder."""
    d = os.path.join(t, "age-download")
    os.makedirs(d)
    f = os.path.join(d, "age.tgz")
    with urllib.request.urlopen(AGE_URL, timeout=60) as r, open(f, "wb") as o:
        shutil.copyfileobj(r, o)
    with open(f, "rb") as got:
        if hashlib.sha256(got.read()).hexdigest() != AGE_SHA:
            raise SystemExit("[FAIL] the downloaded age is not the pinned one")
    subprocess.run(["tar", "-xzf", f, "-C", d], check=True)
    return os.path.join(d, "age")


def in_container(script, *mounts):
    args = [x for m in mounts for x in ("-v", m)]
    return subprocess.run(["docker", "run", "--rm", "-i", "--network", "none", *args, IMAGE, "python", "-"], input=script, capture_output=True, text=True)


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


def main(t):
    age_dir = get_age(t)
    env = dict(os.environ, PATH=age_dir + os.pathsep + os.environ["PATH"], DKW_IMAGE=LABELLED)
    r = subprocess.run(["docker", "build", "-q", "-t", LABELLED, "-"], capture_output=True, text=True,
                       input=f"FROM {IMAGE}\nLABEL com.docker.compose.project={PROJECT} com.docker.compose.service=datakilnworks-studio\n")
    check("an image labelled like Compose's own builds", r.returncode == 0, r.stderr)
    key, other = os.path.join(t, "key.txt"), os.path.join(t, "other.txt")
    for k in (key, other):
        subprocess.run([os.path.join(age_dir, "age-keygen"), "-o", k], check=True, capture_output=True)
    recipient = re.search(r"age1\w+", read(key)).group(0)
    p, out, work, reports = (os.path.join(t, x) for x in ("project", "out", "work", "reports"))
    for d in ("warehouse/.metadata", "warehouse/volumes/v", "notebooks/Users/alice", "dbt_project/target"):
        os.makedirs(os.path.join(p, d))
    os.makedirs(out)
    write(p + "/writer.py", WRITER)
    write(p + "/compose.yml", compose_text(p))
    write(p + "/.env", "MARKER=settings-marker-5521\n")
    write(p + "/dbt_project/target/x", "x")
    conf = os.path.join(t, "backup.conf")

    def configure(**extra):
        values = dict(dict(PROJECT_DIR=p, PROJECT=PROJECT, BACKUP_DIR=out, WORK_DIR=work, RECIPIENT=recipient, KEEP_DAYS="14",
                           EXTRA_CONTAINERS=EXTRA), **extra)
        write(conf, "".join(f"{k}='{v}'\n" for k, v in values.items())
              + f"dkw_backup_report() {{ printf '%s|%s\\n' \"$1\" \"$2\" >> '{reports}'; }}\n")
        os.chmod(conf, 0o600)

    def backup(*args, env=env):
        return run("bash", BACKUP, "--config", conf, *args, env=env)

    def files():
        return sorted(os.listdir(out))

    def last_report():
        return read(reports).splitlines()[-1] if os.path.exists(reports) else ""

    def clean():
        left = run("docker", "ps", "-aq", "--filter", f"label=dkw.backup={PROJECT}").stdout.split()
        return not left and not [x for x in (os.listdir(work) if os.path.isdir(work) else []) if x != "lock"]

    configure()
    compose = ["docker", "compose", "-p", PROJECT, "-f", p + "/compose.yml"]
    r = run(*compose, "up", "-d")
    check("the throwaway deployment starts", r.returncode == 0, r.stderr)
    r = in_container(SAMPLES, f"{p}/notebooks:/n", f"{p}/warehouse:/w", f"{PROJECT}_secrets:/s")
    check("sample files", r.returncode == 0, r.stderr)
    # A store outside the project (like an S3 server with its own Compose project), named in EXTRA_CONTAINERS.
    r = in_container("import os; open('/o/marker','w').write('object-marker-4410'); os.chown('/o/marker', 10001, 10001); os.chmod('/o/marker', 0o600)",
                     f"{EXTRA}-data:/o")
    r2 = run("docker", "run", "-d", "--name", EXTRA, "--network", "none", "-v", f"{EXTRA}-data:/data", "--entrypoint", "sleep", IMAGE, "infinity")
    check("a store outside the project", r.returncode == 0 and r2.returncode == 0, r.stderr + r2.stderr)
    for _ in range(60):
        if run(*compose, "exec", "-T", "datakilnworks-studio", "test", "-f", "/tmp/ready").returncode == 0:
            break
        time.sleep(1)
    else:
        check("the writer runs", False, run(*compose, "logs", "--tail", "30").stdout)
        return

    for bad, why in (("nosuch-store-91", "no container nosuch-store-91"), ("a;b", "not a container name")):
        configure(EXTRA_CONTAINERS=bad)
        r = backup()
        check(f"EXTRA_CONTAINERS={bad!r} is refused, nothing made", r.returncode != 0 and why in r.stdout + r.stderr and not files() and clean(),
              r.stdout + r.stderr)
    configure()

    print("a backup while everything writes")
    r = backup()
    made = files()
    check("it succeeds", r.returncode == 0, r.stdout + r.stderr)
    check("one file, named by date", len(made) == 1 and re.fullmatch(r"dkw-backup_\d{4}-\d\d-\d\d_\d{6}\.tar\.gz\.age", made[0]), made)
    if not made or r.returncode:
        return
    first = os.path.join(out, made[0])
    check("only its owner can read it", os.stat(first).st_mode & 0o077 == 0, oct(os.stat(first).st_mode))
    check("success is reported", last_report().startswith("ok|"), last_report())
    check("the services run again", states() == ALL_UP, states())
    m = re.search(r"paused for ([\d.]+) s", r.stdout)
    check("the pause is measured and short", bool(m) and float(m.group(1)) < 20, r.stdout)
    print("     " + (m.group(0) if m else ""))
    check("no container or staging folder stays", clean())
    with open(first, "rb") as f:
        blob = f.read()
    check("the file is encrypted", blob.startswith(b"age-encryption.org/v1") and b"settings-marker" not in blob)

    print("restoring")
    r = run("bash", RESTORE, first, other, t + "/wrong", env=env)
    check("another key cannot open it, nothing is left", r.returncode != 0 and not os.path.exists(t + "/wrong"), r.stdout + r.stderr)
    os.makedirs(t + "/full")
    write(t + "/full/mine", "x")
    r = run("bash", RESTORE, first, key, t + "/full", env=env)
    check("a folder that holds something is refused and kept", r.returncode != 0 and os.listdir(t + "/full") == ["mine"], r.stdout + r.stderr)
    with open(t + "/cut.age", "wb") as f:
        f.write(blob[:-5000])
    r = run("bash", RESTORE, t + "/cut.age", key, t + "/cut", env=env)
    check("a file that was cut off is refused, nothing is left", r.returncode != 0 and not os.path.exists(t + "/cut"), r.stdout + r.stderr)
    r = run("bash", RESTORE, first, key, t + "/restored", "--try", env=env)
    check("restore with --try succeeds", r.returncode == 0, r.stdout + r.stderr)
    check("the studio answered on the copy", "the studio starts on this backup: 1 account(s)" in r.stdout, r.stdout + r.stderr)
    left = run("docker", "ps", "-aq", "--filter", "label=dkw.restore-try").stdout.split()
    check("the trial studio and its copy are gone", not left and not glob.glob(t + "/restored*try*"), left)
    q = in_container(READ, f"{t}/restored:/r:ro")
    if q.returncode:
        check("the restored data can be read", False, q.stderr)
        return
    d = json.loads(q.stdout.strip().splitlines()[-1])
    a, rows, b = d["first"], d["rows"], d["second"]
    check("one moment: first >= rows >= second, at most one apart", a[0] >= rows[0] >= b[0] >= a[0] - 1, d)
    check("no write is missing in between", a[0] == a[1] and rows[0] == rows[1] and b[0] == b[1], d)
    check("the table that is always replaced is whole", d["replaced"] == 20000, d["replaced"])
    check("owner and rights are kept", d["owner"] == [20001, 20000, "0o640"], d["owner"])
    check("hard links, links and odd names are kept", d["hardlink"] and d["link"] == "/etc/passwd" and d["odd"] == "odd name", d)
    check("settings and sandbox homes are in", "settings-marker-5521" in d["env"] and d["sandbox"], d)
    check("the Postgres gateway's certificate and key are in, owner and rights kept", d["pgtls"] == ["cert-marker-7731\n", "0o600", 29996], d["pgtls"])
    check("scan pins and dbt's target are not", not d["pins"] and not d["target"], d)
    check("the store outside the project is in, owner and rights kept", d["extra"] == [[f"/extra/{EXTRA}/data/marker", "object-marker-4410", "0o600", 10001]],
          d["extra"])
    man = d["manifest"]
    check("the manifest counts tables, databases and accounts", man["tables"] == 2 and man["databases"] > 10 and man["accounts"] == 1 and not man["problems"], man)
    check("the manifest names the parts", set(man["parts"]) == {"warehouse", "notebooks", "dbt_project", "secrets", "compute-secrets", "portal-state",
                                                                "sandbox-state", "pg-gateway-tls", "extra"}, man["parts"])
    r = run("bash", RESTORE, "--verify", t + "/restored", env=env)
    check("--verify accepts the untouched folder (--try did not change it)", r.returncode == 0, r.stdout + r.stderr)
    in_container("open('/r/data/notebooks/Users/alice/note.ipynb','w').write('changed')", f"{t}/restored:/r")
    r = run("bash", RESTORE, "--verify", t + "/restored", env=env)
    check("a changed file is noticed", r.returncode != 0 and "note.ipynb" in r.stdout + r.stderr, r.stdout + r.stderr)

    print("killed in the middle")
    configure(PAUSE_LIMIT="8")
    slow = dict(env, DKW_BACKUP_TEST_HOLD="30")
    proc = subprocess.Popen(["bash", BACKUP, "--config", conf], env=slow, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(300):
        if set(v for k, v in states().items() if k != "pg-gateway") == {"paused"}:
            break
        time.sleep(0.2)
    # The gateway's only data is its certificate, written once at its first start: it is not paused, its clients keep their connections.
    check("the services are paused, the Postgres gateway is not", set(v for k, v in states().items() if k != "pg-gateway") == {"paused"}
          and states().get("pg-gateway") == "running", states())
    check("the store outside the project is paused with them", paused(EXTRA))
    os.killpg(proc.pid, 9)                                      # the test's own process group: the backup it just started
    proc.wait()
    end = time.time() + 25
    while states() != ALL_UP and time.time() < end:
        time.sleep(0.5)
    check("after a kill -9 they run again by themselves", states() == ALL_UP and not paused(EXTRA), states())
    check("no file came out of it", files() == made, files())
    r = backup(env=slow)
    check("a pause that took too long gives no backup", r.returncode != 0 and files() == made and last_report().startswith("fail|"), r.stdout + r.stderr)
    check("and the services run, nothing stays (also not of the killed run)", states() == ALL_UP and clean(), states())
    configure()
    with open(work + "/lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = backup()
        check("two runs at once: the second refuses", r.returncode != 0 and "already running" in r.stdout + r.stderr, r.stdout + r.stderr)

    print("old files")
    long_ago = time.time() - 40 * 86400
    for n in ("dkw-backup_2026-01-01_024500.tar.gz.age", "dkw-backup_2026-01-01_024500_before-abc1234.tar.gz.age", "vps-backup_2026-01-01.tar.gz"):
        write(f"{out}/{n}", "old")
        os.utime(f"{out}/{n}", (long_ago, long_ago))

    print("a damaged source")
    dmg = in_container("open('/w/.metadata/broken.db','wb').write(b'not a database' * 500)", f"{p}/warehouse:/w")
    r = backup()
    check("a damaged database is an error that names it", dmg.returncode == 0 and r.returncode != 0 and "broken.db" in r.stdout + r.stderr, r.stdout + r.stderr)
    check("it is reported without the file's name", last_report().startswith("fail|") and "broken.db" not in last_report(), last_report())
    bad = [x for x in files() if "FAILED-CHECK" in x]
    check("the copy is kept, but not under a good name", len(bad) == 1 and len(files()) == 5, files())
    check("old backups are not removed then", "dkw-backup_2026-01-01_024500.tar.gz.age" in files(), files())
    in_container("import os; os.remove('/w/.metadata/broken.db')", f"{p}/warehouse:/w")

    print("before an update: services stopped, with a label")
    run(*compose, "stop")
    run("docker", "stop", "-t", "1", EXTRA)                     # a running one would be paused: tested above
    in_container('''
import glob, os
f = sorted(glob.glob("/w/dbo/ticks/*.parquet"))[0]; os.rename(f, "/w/keep.bin"); open("/w/name", "w").write(f)''', f"{p}/warehouse:/w")
    r = backup("--label", "x")
    check("a table with a missing file is an error that names it", r.returncode != 0 and "dbo/ticks" in r.stdout + r.stderr, r.stdout + r.stderr)
    in_container('import os; os.rename("/w/keep.bin", open("/w/name").read()); os.remove("/w/name")', f"{p}/warehouse:/w")
    r = backup("--label", "../evil")
    check("a label with a path is refused", r.returncode != 0, r.stdout)
    r = backup("--label", "before-d6efed7")
    check("it succeeds without a pause", r.returncode == 0 and "paused for" not in r.stdout, r.stdout + r.stderr)
    check("stopped services stay stopped", set(states().values()) == {"exited"}, states())
    now = files()
    check("the label is in the name", any(x.endswith("_before-d6efed7.tar.gz.age") for x in now), now)
    check("now the old backup is gone", "dkw-backup_2026-01-01_024500.tar.gz.age" not in now, now)
    check("labelled files and other people's files stay",
          {"dkw-backup_2026-01-01_024500_before-abc1234.tar.gz.age", "vps-backup_2026-01-01.tar.gz"} <= set(now), now)

    print("settings that are refused")
    text = read(conf)
    write(conf, text.replace(recipient, re.search(r"AGE-SECRET-KEY-[\w-]+", read(key)).group(0)))
    r = backup()
    check("a private key on the server is refused and not printed", r.returncode != 0 and "AGE-SECRET-KEY-1" not in r.stdout + r.stderr, r.stdout + r.stderr)
    write(conf, text)
    os.chmod(conf, 0o666)
    r = backup()
    check("settings others may write are refused", r.returncode != 0 and "written by others" in r.stderr, r.stdout + r.stderr)


if __name__ == "__main__":
    if run("docker", "image", "inspect", IMAGE).returncode:
        print("[FAIL] needs Docker and the studio image")
        sys.exit(1)
    folder = tempfile.mkdtemp(prefix="dkwbkp-")
    try:
        main(folder)
    finally:
        run("docker", "compose", "-p", PROJECT, "-f", folder + "/project/compose.yml", "down", "-v", "-t", "1")
        run("docker", "rm", "-f", EXTRA)
        run("docker", "volume", "rm", EXTRA + "-data")
        for label in (f"dkw.backup={PROJECT}", "dkw.restore-try"):
            for c in run("docker", "ps", "-aq", "--filter", "label=" + label).stdout.split():
                run("docker", "rm", "-f", c)
        run("docker", "run", "--rm", "--network", "none", "-v", folder + ":/t", IMAGE, "find", "/t", "-mindepth", "1", "-delete")
        shutil.rmtree(folder, ignore_errors=True)
        run("docker", "image", "rm", LABELLED)
    print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
    sys.exit(1 if FAIL else 0)
