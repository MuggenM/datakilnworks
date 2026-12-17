#!/usr/bin/env python3
"""psql 13-17 and pgjdbc against the Postgres gateway (host test: /usr/bin/python3 scratch/test_pg_clients.py; needs Docker and network).

A container of the studio image serves a throwaway studio + gateway (scratch/_pg_serve.py); the official postgres:<version> images give
psql, eclipse-temurin:21-jdk runs pgjdbc 42.7.15 (downloaded from Maven Central, pinned by SHA-256). Checks: psql's \\l \\dn \\dt \\dv \\d
\\df and a query per version with the certificate pinned (verify-ca), a refused sslmode=disable, libpq 17 direct TLS; pgjdbc's
DatabaseMetaData, a fetch size of 50 over 3000 rows (portal suspension), server-prepared statements with binary parameters and results,
a write refused; bob in catalog sales sees exactly his granted table; no token in any output.
DOCKER_NETWORK: an existing network to use (on the dev machine a new one has no internet for DuckDB's extension download);
PGC_MOUNT_SOURCES=1: the working copy's web/ and pg_gateway/ instead of the image's (local iteration; CI tests the image as built)."""
import hashlib, json, os, subprocess, sys, tempfile, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
IMAGE = os.getenv("DKW_IMAGE", "localspark-lakehouse-notebook")
JAR = "postgresql-42.7.15.jar"
JAR_SHA256 = "9776fca62dfc84f312d5c1aff9791f6f3cf56d518a8eca4a3a8dca7a95ef8881"
SUFFIX = uuid.uuid4().hex[:6]
SRV = f"pgc_srv_{SUFFIX}"
OWN_NET = not os.getenv("DOCKER_NETWORK")
NET = os.getenv("DOCKER_NETWORK") or f"pgc_net_{SUFFIX}"
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:600]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def sh(args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)


JAVA = r"""
import java.sql.*;
public class Check {
  public static void main(String[] a) throws Exception {
    java.util.Properties p = new java.util.Properties();
    p.setProperty("user", a[1]); p.setProperty("password", a[2]); p.setProperty("sslmode", "require");
    p.setProperty("ApplicationName", "pgjdbc"); p.setProperty("prepareThreshold", "1");
    try (Connection c = DriverManager.getConnection(a[0], p)) {
      DatabaseMetaData m = c.getMetaData();
      out("VERSION", m.getDatabaseProductVersion());
      ResultSet r = m.getCatalogs(); while (r.next()) out("CATALOG", r.getString(1));
      r = m.getSchemas(); while (r.next()) out("SCHEMA", r.getString(1));
      r = m.getTables(null, "dbo", "%", new String[]{"TABLE", "VIEW"}); while (r.next()) out("TABLE", r.getString(3));
      r = m.getColumns(null, "dbo", "%", "%"); while (r.next()) out("COLUMN", r.getString(3) + "." + r.getString(4) + ":" + r.getString(6));
      drain("PK", m.getPrimaryKeys(null, "dbo", a[3])); drain("IMPORTED", m.getImportedKeys(null, "dbo", a[3]));
      drain("EXPORTED", m.getExportedKeys(null, "dbo", a[3])); drain("INDEX", m.getIndexInfo(null, "dbo", a[3], false, true));
      drain("TYPEINFO", m.getTypeInfo()); drain("PROCEDURES", m.getProcedures(null, "dbo", "%")); drain("FUNCTIONS", m.getFunctions(null, "dbo", "%"));
      if (a.length > 4) {
        c.setAutoCommit(false);
        try (PreparedStatement ps = c.prepareStatement(a[4])) {
          ps.setInt(1, 0); ps.setFetchSize(50); ResultSet q = ps.executeQuery(); long n = 0, sum = 0;
          while (q.next()) { n++; sum += q.getLong(1); } out("ROWS", n + ":" + sum);
        }
        try (PreparedStatement ps = c.prepareStatement("select id, label from dbo.big where id = ?")) {
          for (int i = 0; i < 3; i++) { ps.setInt(1, 7 + i); ResultSet q = ps.executeQuery(); q.next(); out("ONE", q.getInt(1) + ":" + q.getString(2)); }
        }
        try (PreparedStatement ps = c.prepareStatement("select ?::varchar, ?::bigint, ?::float8, ?::boolean, ?::numeric(10,3), ?::date")) {
          ps.setString(1, "it's"); ps.setLong(2, 1L << 40); ps.setDouble(3, 1.5); ps.setBoolean(4, true);
          ps.setBigDecimal(5, new java.math.BigDecimal("-12.340")); ps.setDate(6, java.sql.Date.valueOf("2024-02-29"));
          ResultSet q = ps.executeQuery(); q.next();
          out("TYPES", q.getString(1) + "|" + q.getLong(2) + "|" + q.getDouble(3) + "|" + q.getBoolean(4) + "|" + q.getBigDecimal(5) + "|" + q.getDate(6));
        }
        c.commit();
        try (Statement s = c.createStatement()) { s.executeUpdate("delete from dbo.big"); out("WRITE", "accepted"); }
        catch (SQLException e) { out("WRITE", "refused " + e.getSQLState()); c.rollback(); }
        try (Statement s = c.createStatement()) { ResultSet q = s.executeQuery("select count(*) from dbo.big"); q.next(); out("COUNT", q.getLong(1)); }
      }
    }
  }
  static void drain(String k, ResultSet r) throws Exception { int n = 0; while (r.next()) n++; r.close(); out("OK", k); }
  static void out(String k, Object v) { System.out.println(k + " " + v); }
}
"""


def main():
    if sh(["docker", "image", "inspect", IMAGE]).returncode:
        sys.exit(f"the image {IMAGE} is missing (docker compose build)")
    work = tempfile.mkdtemp(prefix="pgc_")
    os.chmod(work, 0o755)
    cache = os.path.join(tempfile.gettempdir(), "dkw-pgjdbc")
    os.makedirs(cache, exist_ok=True)
    jar = os.path.join(cache, JAR)
    if not os.path.exists(jar):
        r = sh(["curl", "-sSfL", "--retry", "5", "--retry-delay", "20", "-o", jar, f"https://repo1.maven.org/maven2/org/postgresql/postgresql/42.7.15/{JAR}"])
        if r.returncode:
            sys.exit(f"could not download pgjdbc: {r.stderr}")
    if hashlib.sha256(open(jar, "rb").read()).hexdigest() != JAR_SHA256:
        os.remove(jar)
        sys.exit("the pgjdbc jar does not have the pinned SHA-256")
    open(os.path.join(work, "Check.java"), "w").write(JAVA)
    if OWN_NET:
        sh(["docker", "network", "create", NET])
    mounts = ["-v", f"{REPO}/scratch:/workspace/scratch:ro"]
    if os.getenv("PGC_MOUNT_SOURCES"):
        mounts += ["-v", f"{REPO}/web:/workspace/web:ro", "-v", f"{REPO}/pg_gateway:/opt/pg_gateway:ro"]
    try:
        r = sh(["docker", "run", "-d", "--name", SRV, "--network", NET, "--dns-search", ".", *mounts, "-w", "/workspace",
                "--entrypoint", "python", IMAGE, "scratch/_pg_serve.py"])
        if r.returncode:
            sys.exit(f"could not start the server: {r.stderr}")
        info = None
        for _ in range(300):
            logs = sh(["docker", "logs", SRV]).stdout
            line = next((ln for ln in logs.splitlines() if ln.startswith('{"gateway_port"')), None)
            if line:
                info = json.loads(line)
                break
            if sh(["docker", "inspect", "-f", "{{.State.Running}}", SRV]).stdout.strip() != "true":
                break
            time.sleep(1)
        if not info:
            print(sh(["docker", "logs", "--tail", "60", SRV]).stdout[-4000:])
            sys.exit("the server did not start")
        port, tok = info["gateway_port"], info["tokens"]
        sh(["docker", "cp", f"{SRV}:{info['cert']}", os.path.join(work, "server.crt")])
        os.chmod(os.path.join(work, "server.crt"), 0o644)
        outputs = []

        def psql(version, user, conninfo, *commands, env_token=True):
            args = ["docker", "run", "--rm", "--network", NET, "--dns-search", ".", "-v", f"{work}:/w:ro"]
            if env_token:
                args += ["-e", f"PGPASSWORD={tok[user]}"]
            args += [f"postgres:{version}", "psql", f"host={SRV} port={port} user={user} {conninfo}", "-X", "-A", "-v", "ON_ERROR_STOP=1"]
            for c in commands:
                args += ["-c", c]
            r = sh(args, timeout=180)
            outputs.append(r.stdout + r.stderr)
            return r

        print("psql")
        for v in (13, 14, 15, 16, 17):
            r = psql(v, "alice", "dbname=warehouse sslmode=verify-ca sslrootcert=/w/server.crt", r"\l", r"\dn", r"\dt", r"\dv", r"\d dbo.people",
                     r"\df", "SELECT name FROM people ORDER BY id")
            out = r.stdout
            check(f"psql {v}: every command runs", r.returncode == 0, r.stderr[-800:])
            check(f"psql {v}: \\l lists warehouse only", "warehouse|alice|UTF8" in out and "sales|" not in out, out[:800])
            check(f"psql {v}: \\dt lists big and people", "dbo|big|table|alice" in out and "dbo|people|table|alice" in out, out[:1500])
            check(f"psql {v}: \\d dbo.people shows its columns", all(f"\n{c}|" in out for c in ("id", "name", "email", "region")), out[-1500:])
            check(f"psql {v}: the query (row filter applied)", out.rstrip().endswith("name\nAnn\nCas\n(2 rows)"), out[-200:])
        r = psql(17, "bob", "dbname=sales sslmode=require", r"\dt", r"\d", "SELECT id FROM orders ORDER BY id")
        check("psql as bob in sales: only orders", r.returncode == 0 and "dbo|orders|table|bob" in r.stdout and "secret_plan" not in r.stdout,
              r.stdout + r.stderr[-400:])
        r = psql(17, "bob", "dbname=sales sslmode=require", r"\d secret_plan")
        check("psql \\d of an unreadable table: not found, no columns", r.returncode != 0 and "hidden_col" not in r.stdout + r.stderr,
              r.stdout + r.stderr)
        r = psql(16, "alice", "dbname=warehouse sslmode=disable", "SELECT 1")
        check("psql sslmode=disable: refused before a password", r.returncode != 0 and "requires encryption" in r.stderr, r.stderr)
        r = psql(17, "alice", "dbname=warehouse sslmode=require sslnegotiation=direct", "SELECT 41 + 1")
        check("psql 17 direct TLS", r.returncode == 0 and "\n42\n" in r.stdout, r.stdout + r.stderr)
        r = psql(17, "alice", "dbname=warehouse sslmode=require", "SELECT 1", env_token=False)
        check("psql without a token: refused", r.returncode != 0, r.stdout + r.stderr)

        print("pgjdbc")
        def jdbc(user, db, table, query=None):
            args = ["docker", "run", "--rm", "--network", NET, "--dns-search", ".", "-v", f"{work}:/w:ro", "-v", f"{jar}:/jar/{JAR}:ro",
                    "eclipse-temurin:21-jdk", "java", "-cp", f"/jar/{JAR}", "/w/Check.java", f"jdbc:postgresql://{SRV}:{port}/{db}", user,
                    tok[user], table] + ([query] if query else [])
            r = sh(args, timeout=300)
            outputs.append(r.stdout + r.stderr)
            return r, [ln.split(" ", 1) for ln in r.stdout.splitlines() if " " in ln]

        r, lines = jdbc("alice", "warehouse", "people", "select id from dbo.big where id >= ? order by id")
        got = {}
        for k, v in lines:
            got.setdefault(k, []).append(v)
        check("pgjdbc: connects and runs every metadata call", r.returncode == 0 and len(got.get("OK", [])) == 7, r.stderr[-1500:] or got)
        check("pgjdbc: server version", got.get("VERSION") == ["16.0 (Data Kiln Works)"], got.get("VERSION"))
        check("pgjdbc: catalogs = what alice may read", got.get("CATALOG") == ["warehouse"], got.get("CATALOG"))
        check("pgjdbc: tables of warehouse, none of sales", {"big", "people"} <= set(got.get("TABLE", []))
              and not {"orders", "secret_plan"} & set(got.get("TABLE", [])), got.get("TABLE"))
        check("pgjdbc: columns with types", "people.id:int8" in got.get("COLUMN", []) and "people.email:varchar" in got.get("COLUMN", [])
              or "people.email:text" in got.get("COLUMN", []), got.get("COLUMN"))
        check("pgjdbc: fetch size 50 over 3000 rows (portal suspension)", got.get("ROWS") == ["3000:4498500"], got.get("ROWS"))
        check("pgjdbc: server-prepared statement, binary parameters", got.get("ONE") == ["7:row 7", "8:row 8", "9:row 9"], got.get("ONE"))
        check("pgjdbc: parameter and result types", got.get("TYPES") == ["it's|1099511627776|1.5|true|-12.340|2024-02-29"], got.get("TYPES"))
        check("pgjdbc: a write is refused, the table unchanged", (got.get("WRITE") or [""])[0].startswith("refused") and got.get("COUNT") == ["3000"],
              (got.get("WRITE"), got.get("COUNT")))
        r, lines = jdbc("bob", "sales", "orders")
        tables = [v for k, v in lines if k == "TABLE"]
        cols = [v for k, v in lines if k == "COLUMN"]
        check("pgjdbc as bob in sales: only orders, only its columns", r.returncode == 0 and tables == ["orders"]
              and all(c.startswith("orders.") for c in cols) and cols, (tables, cols, r.stderr[-800:]))
        check("no token in any client output", not any(t in o for t in tok.values() for o in outputs))
    finally:
        if FAIL:
            print("--- server log tail ---\n" + sh(["docker", "logs", "--tail", "80", SRV]).stdout[-6000:])
        sh(["docker", "rm", "-f", SRV])
        if OWN_NET:
            sh(["docker", "network", "rm", NET])
    print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL[:20])}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
