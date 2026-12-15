#!/usr/bin/env python3
"""Records what real Postgres clients send, for the Postgres gateway's catalogue (web/pg_catalog.py) and its tests. Host script, run by
hand when a client version is added (needs Docker and internet for the images):

    /usr/bin/python3 scratch/pg_record_clients.py [jar dir]

A throwaway Postgres 16 with statement logging (csvlog) gets a database `warehouse`, schema `dbo`, a table and a view; then psql 13 to 17
run \\l, \\dn, \\dt, \\dv, \\d dbo.people and \\df, psycopg 3 and pg8000 run a plain and a parameter query, and pgjdbc 42.7.15 (pinned by
SHA-256) runs the DatabaseMetaData calls DBeaver and other JDBC tools use plus a prepared query with a fetch size. Every logged statement
is written to scratch/fixtures/pg_clients.json as {client, sql}. Containers and the network are removed at the end."""
import csv, glob, hashlib, io, json, os, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "fixtures", "pg_clients.json")
JAR = "postgresql-42.7.15.jar"
JAR_SHA256 = "9776fca62dfc84f312d5c1aff9791f6f3cf56d518a8eca4a3a8dca7a95ef8881"
NET = os.getenv("DOCKER_NETWORK", "datakilnworks_default")      # needs internet for pip; the server is never published
SRV = "pgrec_srv"
PW = "recpw"

JAVA = r"""
import java.sql.*;
public class Meta {
  public static void main(String[] a) throws Exception {
    java.util.Properties p = new java.util.Properties();
    p.setProperty("user", "postgres"); p.setProperty("password", a[1]); p.setProperty("ApplicationName", "pgjdbc");
    try (Connection c = DriverManager.getConnection(a[0], p)) {
      DatabaseMetaData m = c.getMetaData();
      m.getDatabaseProductVersion();
      drain(m.getCatalogs()); drain(m.getSchemas()); drain(m.getSchemas("warehouse", "%"));
      drain(m.getTableTypes());
      drain(m.getTables("warehouse", null, "%", new String[]{"TABLE", "VIEW"}));
      drain(m.getTables(null, "dbo", "%", null));
      drain(m.getColumns(null, "dbo", "people", "%"));
      drain(m.getPrimaryKeys(null, "dbo", "people"));
      drain(m.getImportedKeys(null, "dbo", "people"));
      drain(m.getExportedKeys(null, "dbo", "people"));
      drain(m.getIndexInfo(null, "dbo", "people", false, true));
      drain(m.getTypeInfo());
      drain(m.getProcedures(null, "dbo", "%"));
      drain(m.getFunctions(null, "dbo", "%"));
      c.setAutoCommit(false);
      try (PreparedStatement ps = c.prepareStatement("select id, name from dbo.people where id > ?")) {
        ps.setInt(1, 0); ps.setFetchSize(50); drain(ps.executeQuery());
      }
      c.commit();
      try (Statement s = c.createStatement()) { drain(s.executeQuery("select current_schema(), session_user, version()")); }
    }
  }
  static void drain(ResultSet r) throws Exception { while (r.next()) { } r.close(); }
}
"""

PY = r"""
import psycopg, pg8000.native, sys
url = sys.argv[1]
with psycopg.connect(url, application_name="psycopg") as c:
    c.execute("select 1").fetchall()
    c.execute("select id, name from dbo.people where id = %s", (1,)).fetchall()
    c.execute("select id from dbo.people where id = %s", (1,), prepare=True).fetchall()
con = pg8000.native.Connection("postgres", host="pgrec_srv", password=sys.argv[2], database="warehouse", application_name="pg8000")
con.run("select id, name from dbo.people where id = :i", i=1)
con.close()
"""


def sh(args, check=True, **kw):
    r = subprocess.run(args, capture_output=True, text=True, **kw)
    if check and r.returncode:
        sys.exit(f"failed: {' '.join(args)}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r


def main():
    jar_dir = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="pgrec_jar_")
    jar = os.path.join(jar_dir, JAR)
    if not os.path.exists(jar):
        sh(["curl", "-sSfo", jar, f"https://repo1.maven.org/maven2/org/postgresql/postgresql/42.7.15/{JAR}"])
    if hashlib.sha256(open(jar, "rb").read()).hexdigest() != JAR_SHA256:
        sys.exit("the pgjdbc jar does not have the pinned SHA-256")
    work = tempfile.mkdtemp(prefix="pgrec_")
    open(os.path.join(work, "Meta.java"), "w").write(JAVA)
    open(os.path.join(work, "py_clients.py"), "w").write(PY)
    os.chmod(work, 0o755)
    sh(["docker", "rm", "-f", SRV], check=False)
    try:
        sh(["docker", "run", "-d", "--name", SRV, "--network", NET, "--dns-search", ".", "-e", f"POSTGRES_PASSWORD={PW}",
            "-e", "POSTGRES_DB=warehouse", "postgres:16", "-c", "log_statement=all", "-c", "logging_collector=on",
            "-c", "log_destination=csvlog", "-c", "log_directory=/tmp/pglog", "-c", "log_filename=pg.log"])
        for _ in range(60):
            if sh(["docker", "exec", SRV, "pg_isready", "-U", "postgres", "-d", "warehouse"], check=False).returncode == 0:
                break
            time.sleep(1)
        time.sleep(2)
        sh(["docker", "exec", "-e", f"PGPASSWORD={PW}", SRV, "psql", "-U", "postgres", "-d", "warehouse", "-v", "ON_ERROR_STOP=1",
            "-c", "CREATE SCHEMA dbo; CREATE TABLE dbo.people (id int, name text, born date, amount numeric(10,2)); "
                  "CREATE VIEW dbo.recent AS SELECT id FROM dbo.people; ALTER DATABASE warehouse SET search_path = dbo, public;"])
        url = f"postgresql://postgres:{PW}@{SRV}/warehouse"
        for v in (13, 14, 15, 16, 17):
            for cmd in (r"\l", r"\dn", r"\dt", r"\dv", r"\d dbo.people", r"\df"):
                sh(["docker", "run", "--rm", "--network", NET, "--dns-search", ".", "-e", f"PGAPPNAME=psql{v}", f"postgres:{v}",
                    "psql", url, "-c", cmd])
        sh(["docker", "run", "--rm", "--network", NET, "--dns-search", ".", "-v", f"{work}:/w:ro", "python:3.11-slim", "sh", "-c",
            f"pip install -q 'psycopg[binary]==3.2.*' 'pg8000==1.31.*' >/dev/null 2>&1 && python -I /w/py_clients.py {url} {PW}"])
        sh(["docker", "run", "--rm", "--network", NET, "--dns-search", ".", "-v", f"{work}:/w:ro", "-v", f"{jar}:/jar/{JAR}:ro",
            "eclipse-temurin:21-jdk", "java", "-cp", f"/jar/{JAR}", "/w/Meta.java", f"jdbc:postgresql://{SRV}/warehouse", PW])
        time.sleep(1)
        log = sh(["docker", "exec", SRV, "sh", "-c", "cat /tmp/pglog/pg.csv"]).stdout
    finally:
        sh(["docker", "rm", "-f", SRV], check=False)
    rows, seen = [], set()
    for rec in csv.reader(io.StringIO(log)):
        if len(rec) < 23:
            continue
        app, msg = rec[22], rec[13]
        if not app or app in ("psql",) or not (msg.startswith("statement: ") or msg.startswith("execute ")):
            continue
        sql = msg.split(": ", 1)[1]
        params = next((f for f in rec[14:16] if f.lower().startswith("parameters:")), "")
        key = (app, sql, params)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"client": app, "sql": sql, **({"params": params} if params else {})})
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(rows, f, indent=1)
    by = {}
    for r in rows:
        by[r["client"]] = by.get(r["client"], 0) + 1
    print(f"wrote {len(rows)} statements to {OUT}: {by}")


if __name__ == "__main__":
    main()
