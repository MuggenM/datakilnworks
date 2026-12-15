#!/usr/bin/env python3
"""The supplier portal reads only a published folder (web/portal_publish.py, design
docs/superpowers/specs/2026-12-14-portal-published-folder-design.md). A throwaway studio full of marker values (users, hashes, source
queries, other dashboards, tags, policies) publishes; a REAL portal process (uvicorn, uid 29998, only the published folder, the copies
and its own store) answers suppliers from it.
  * no marker is in any byte of the folder; the portal's user can read the folder and nothing else of the studio's, and writes neither;
  * a supplier gets the same rows, masks and row filters as from a portal that reads the whole warehouse;
  * changes arrive; a copy whose rules version does not match is 503; a deactivated supplier is out;
  * the address allowlist, network policies, revoked passkey models and account expiry refuse as before;
  * a failed publication keeps the old files, and an old, missing or unreadable publication closes the portal (sign-out still works);
  * the portal's store: shared with the portal's group on upgrade, a planted link is never followed.
Root in a throwaway container:    ci/run_test.sh portal_publish"""
import hashlib, json, os, re, shutil, sqlite3, stat, subprocess, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="ppub_"); os.chmod(TMP, 0o755)
WH = os.path.join(TMP, "warehouse"); os.makedirs(WH)
SEC, CMP, PST, PUB = (os.path.join(TMP, d) for d in ("secrets", "compute-secrets", "portal-state", "portal-data"))
ACC = os.path.join(SEC, "accounts")
HASH = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "COOKIE_SECURE", "SESSION_IDLE_MINUTES", "DKW_STUDIO_DATA_READONLY",
          "WEBAUTHN_RP_ID", "WEBAUTHN_ORIGINS", "PORTAL", "PORTAL_DATA_MAX_AGE"):
    os.environ.pop(v, None)
os.environ.update({"WAREHOUSE_DIR": WH, "INIT_ADMIN_USERNAME": "admin", "INIT_ADMIN_PASSWORD_HASH": HASH, "LOGIN_THROTTLE": "off",
                   "GOVERNANCE_REQUIRE_AUTH": "true", "DKW_SECRETS_DIR": SEC, "DKW_COMPUTE_SECRETS_DIR": CMP, "DKW_ACCOUNTS_DIR": ACC,
                   "DKW_PORTAL_STATE_DIR": PST, "DKW_PORTAL_DATA_DIR": PUB, "CONTROLLER_URL": "http://127.0.0.1:9",
                   "WH_STARTER_ENDPOINT": "http://127.0.0.1:9", "WH_ANALYTICS_ENDPOINT": "http://127.0.0.1:9", "WH_ETL_ENDPOINT": "http://127.0.0.1:9"})
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
FAIL = []
PORT = 8124
BASE = f"http://localhost:{PORT}"
PUID = 29998
proc = None


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:500]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


def rows(db, sql, args=()):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def published(name):
    return os.path.join(PUB, ".metadata", name)


def files_of(root):
    for d, dirs, fs in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".portal"]
        for f in fs:
            yield os.path.join(d, f)


def as_portal(code, *args):
    """Runs Python as the portal's user (no capabilities left after the switch)."""
    return subprocess.run([sys.executable, "-I", "-c", code, *args], capture_output=True, text=True, user=PUID, group=PUID, extra_groups=[], cwd="/")


try:
    if os.geteuid() != 0:
        check("the test runs as root (ci/run_test.sh portal_publish)", False); raise SystemExit
    os.umask(0o002)
    import duckrun
    import pyarrow as pa
    import requests
    from deltalake import write_deltalake
    from fastapi.testclient import TestClient
    from _soft_passkey import Authenticator
    from web import app as app_module, auth, dashboard_apps, fido_mds, groups, ip_allowlist, kernel_isolation, portal_admin, portal_build, portal_state, portal_store, webauthn_auth
    from web import portal_apps
    from web.dashboards import load_dashboards_store, save_dashboards_store
    from web.governance import policies, row_filters, store, tags
    from web.portal import portal, PORTAL_COOKIE
    try:
        from web import portal_publish
    except ImportError as exc:
        check("web/portal_publish.py exists", False, exc); raise SystemExit

    # ---------------------------------------------------------------- a studio with secrets in every corner ("zqmark...")
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    admin = auth.get_user_by_username("admin")
    staff = auth.create_user("zqmarkstaff", "zqmarkpassword1", "Zqmark Staff Member", role="power_user")
    private = groups.create_group("zqmarkgroup", "zqmark private group", "admin")
    groups.add_members(private["id"], [staff["id"]], "admin")
    acme = portal_admin.create_audience("supplier_acme", "ACME", "admin")
    beta = portal_admin.create_audience("supplier_beta", "Beta", "admin")
    inv_jan = portal_admin.invite(acme["id"], "jan.acme", "Jan", "admin")
    jan, eva = inv_jan["user"], portal_admin.invite(acme["id"], "eva.acme", "Eva", "admin")["user"]
    bob = portal_admin.invite(beta["id"], "bob.beta", "Bob", "admin")["user"]
    write_deltalake(os.path.join(WH, "dbo", "zqmarksource"), pa.table({
        "id": [1, 2, 3, 4], "region": ["EU", "EU", "US", "US"], "owner": ["jan.acme", "eva.acme", "jan.acme", "eva.acme"],
        "email": ["a@x.org", "b@x.org", "c@x.org", "d@x.org"], "amount": [10.0, 20.0, 30.0, 40.0]}))
    for g in (acme, beta):
        groups.grant("schema", "warehouse.dbo", f"group:{g['id']}", "SELECT", "admin")
    groups.grant("table", "warehouse.dbo.zqmarksource", f"group:{private['id']}", "SELECT", "admin")
    tags.create_definition("scope", "zqmark scope description", None, "zqmarkstaff")
    tags.create_definition("zqmarktag", "zqmark unrelated tag", None, "zqmarkstaff")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="zqmarksource", column_name="email", tag_key="pii", tag_value="email", actor="zqmarkstaff")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="zqmarksource", column_name="amount", tag_key="zqmarktag", tag_value="zqmarkvalue", actor="zqmarkstaff")
    policies.create_policy({"name": "zqmark mask policy", "description": "zqmark reason", "tag_key": "pii", "tag_value": "email", "mask_type": "redact",
                            "except_roles": ["admin"], "except_users": ["zqmarkstaff"], "except_groups": [private["id"]]}, "zqmarkstaff")
    policies.create_policy({"name": "zqmark other policy", "tag_key": "zqmarktag", "mask_type": "null"}, "zqmarkstaff")
    tags.set_tag(catalog="portal", schema_name="supplier_acme", table_name="orders", tag_key="scope", tag_value="own", actor="zqmarkstaff")
    row_filters.create_row_policy({"name": "zqmark rows policy", "description": "zqmark", "tag_key": "scope", "tag_value": "own", "filter_column": "owner",
                                   "filter_mode": "owner", "except_users": ["zqmarkstaff", "eva.acme"]}, "zqmarkstaff")
    row_filters.set_attribute_values("user", "zqmarkstaff", "region", ["zqmarkregion"], "zqmarkstaff")
    row_filters.set_attribute_values("group", acme["id"], "region", ["EU"], "zqmarkstaff")

    def make(name, gid, sql, cols, publish_it=True, **extra):
        ds = portal_store.create_dataset({"name": name, "audience_group_id": gid, "source_sql": sql, "columns": cols, **extra}, {"id": staff["id"], "username": "zqmarkstaff", "role": "power_user"})
        return build(ds["id"]) if publish_it else ds

    def build(did):
        conn = duckrun.connect(WH, read_only=False)
        r = portal_build.compute(portal_store.get_dataset(did), conn)
        assert r.error is None, r.error
        with sqlite3.connect(portal_store.db_path()) as c:
            c.execute("UPDATE portal_datasets SET state = 'approved', approved_hash = ?, approved_profile = ?, submitted_by = 'zqmarkstaff', decided_by = 'zqmarkapprover', "
                      "gdpr_ref = 'zqmarkgdpr' WHERE id = ?", (r.profile_hash, json.dumps(r.profile), did))
        out = portal_build.run_task(did, conn)
        assert out["status"] == "ok", out
        return portal_store.get_dataset(did)

    SRC = "SELECT id, region, owner, email FROM warehouse.dbo.zqmarksource WHERE id <> 987654"
    orders = make("orders", acme["id"], SRC, ["id", "region", "owner", "email"], downloadable=True)
    b_orders = make("orders", beta["id"], SRC, ["id", "region", "owner", "email"])
    make("zqmarkdraft", acme["id"], "SELECT id FROM warehouse.dbo.zqmarksource", ["id"], publish_it=False)

    def app(name, widgets, audiences, pages=None):
        d = dashboard_apps.materialize({"pages": pages or [{"id": "p1", "title": "Page"}], "widgets": widgets}, name, "About " + name, "zqmarkstaff")
        for i, w in enumerate(d["widgets"]):
            w["id"] = f"w{i}"
        if audiences:
            d["portal"] = {"audiences": audiences}
        dashboard_apps._save_new(d, "admin")
        return d["id"]
    SHOWN = app("Shown app", [{"type": "table", "title": "Lines", "page": "p1", "query": "SELECT id, region, owner, email FROM ds.orders ORDER BY id"},
                              {"type": "text", "title": "About", "page": "p1", "markdown": "**hello**", "query": "SELECT 'zqmarktextquery'"}], [acme["id"], beta["id"]])
    WAITING = app("zqmark waiting app", [{"type": "table", "title": "t", "page": "p1", "query": "SELECT id FROM ds.zqmarkdraft"}], [acme["id"]])
    INTERNAL = app("zqmark internal app", [{"type": "table", "title": "t", "page": "p1", "query": "SELECT * FROM warehouse.dbo.zqmarksource"}], [])
    ip_allowlist.init_db(); fido_mds.init_db()
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET totp_secret = 'zqmarktotp', last_login_at = 'zqmarklogin', mfa_exempt_reason = 'zqmarkreason' WHERE role = 'external'")
        c.execute("INSERT OR REPLACE INTO ip_allowlist (id, mode, rules, trusted_proxies, updated_by) VALUES (1, 'off', ?, '[]', 'zqmarkstaff')",
                  (json.dumps([{"cidr": "127.0.0.0/8", "note": "zqmark note"}]),))
        c.execute("INSERT INTO fido_mds_entries (aaguid, description, status, revoked, updated_at) VALUES ('11111111-1111-1111-1111-111111111111', 'zqmark model', 'REVOKED', 1, 1)")
        c.execute("INSERT INTO fido_mds_entries (aaguid, description, status, revoked, updated_at) VALUES ('22222222-2222-2222-2222-222222222222', 'zqmark fine model', 'FIDO_CERTIFIED', 0, 1)")
        c.execute("INSERT INTO network_policies (principal_type, principal_id, rules, updated_by) VALUES ('role', 'admin', ?, 'zqmarkstaff')", (json.dumps([{"cidr": "198.51.100.0/24", "note": "zqmark"}]),))

    # an upgrade: the store as an older version left it (root, 0600), and a link somebody planted in it
    portal_state.conn().close(); portal_state.signing_key()
    for f in ("portal_auth.db", "portal_jwt_secret"):
        os.chown(os.path.join(PST, f), 0, 0); os.chmod(os.path.join(PST, f), 0o600)
    os.chown(PST, 0, 0); os.chmod(PST, 0o700)
    victim = os.path.join(TMP, "victim"); open(victim, "w").write("untouched"); os.chmod(victim, 0o600)
    os.makedirs(os.path.join(PST, "shared"), exist_ok=True)
    os.symlink(victim, os.path.join(PST, "shared", "governance_salt.tmp")); os.symlink(victim, os.path.join(PST, "planted"))

    print("publishing")
    portal_state.migrate()
    res = portal_publish.publish()
    names = sorted(os.path.relpath(f, PUB) for f in files_of(PUB))
    check("the folder holds exactly the published files", names == sorted([".publish.lock", ".metadata/auth.db", ".metadata/catalogs.json", ".metadata/dashboards.json", ".metadata/governance.db", ".metadata/portal.db", "published.json"]), names)

    def leaks():
        secrets = [b"zqmark", b"987654", HASH.split("$")[2].encode(), HASH.split("$")[3].encode(), b"pbkdf2", admin["id"].encode(), staff["id"].encode(), private["id"].encode(),
                   b"198.51.100.0", b"22222222-2222", inv_jan["enroll_url"].split("enroll=")[1].encode()]
        out = [(os.path.relpath(f, PUB), s) for f in files_of(PUB) for s in secrets if s.lower() in open(f, "rb").read().lower()]
        for f in ("auth.db", "portal.db", "governance.db"):               # the word admin is in the table definitions (a default), never in a row
            for (t,) in rows(published(f), "SELECT name FROM sqlite_master WHERE type = 'table'"):
                out += [(f, t, x) for x in rows(published(f), f'SELECT * FROM "{t}"') if "admin" in repr(x).lower()]
        return out
    check("no studio user, hash, source query, draft, other app, tag, policy name, note or link token is in any byte of it", not leaks(), leaks())
    check("...but the suppliers, audiences and the released app are", {r[0] for r in rows(published("auth.db"), "SELECT username FROM users")} == {"jan.acme", "eva.acme", "bob.beta"}
          and [d["id"] for d in json.load(open(published("dashboards.json")))["dashboards"]] == [SHOWN])
    modes = {os.path.relpath(p, PUB): (stat.S_IMODE(os.lstat(p).st_mode), os.lstat(p).st_uid, os.lstat(p).st_gid) for p in [PUB, os.path.join(PUB, ".metadata")] + [f for f in files_of(PUB) if not f.endswith(".publish.lock")]}
    check("the folder belongs to root, readable by the portal's group only", all(m in (0o750, 0o640) and u == 0 and g == PUID for m, u, g in modes.values()), modes)
    st = os.stat(os.path.join(WH, ".portal"))
    check("...and so do the copies (also after the permission pass)", (stat.S_IMODE(st.st_mode), st.st_gid) == (0o750, PUID)
          and (kernel_isolation.harden_permissions(WH), os.stat(os.path.join(WH, ".portal")))[1].st_mode & 0o777 == 0o750 and os.stat(os.path.join(WH, ".portal")).st_gid == PUID, oct(st.st_mode))

    print("the portal's user")
    paths = {"secrets": os.path.join(SEC, "jwt_secret"), "accounts": os.path.join(ACC, "auth.db"), "metadata": os.path.join(WH, ".metadata", "governance.db"),
             "compute": os.path.join(CMP, "governance_salt")}
    code = ("import os, sys\nfor p in sys.argv[1:]:\n  for m in ('rb', 'ab'):\n    try:\n      open(p, m).close(); print('OPEN', m, p)\n    except OSError as e:\n      print('no', m, p)")
    out = as_portal(code, *paths.values()).stdout
    check("it opens no key, not auth.db, nothing in .metadata", "OPEN" not in out and out.count("no ") == 8, out)
    out = as_portal(code, published("auth.db"), os.path.join(PUB, "published.json")).stdout
    check("it reads the published files and writes none", out.count("OPEN rb") == 2 and "OPEN ab" not in out, out)
    check("a notebook kernel (other uid, data group) reads neither the folder nor the copies", "OK" not in subprocess.run(
        [sys.executable, "-I", "-c", "import os,sys\nfor p in sys.argv[1:]:\n  try:\n    os.listdir(p); print('OK')\n  except OSError: pass", PUB, os.path.join(WH, ".portal")],
        capture_output=True, text=True, user=20005, group=kernel_isolation.DATA_GID, extra_groups=[kernel_isolation.DATA_GID], cwd="/").stdout)
    os.makedirs(os.path.join(WH, ".metadata"), exist_ok=True)
    with open(kernel_isolation.UID_MAP, "w") as f:
        json.dump({"x": PUID - 1}, f)
    got = [kernel_isolation.uid_for(f"user{i}") for i in range(3)]
    check("no notebook user ever gets the portal's uid (nor dbt's)", PUID not in got and 29999 not in got and len(set(got)) == 3, got)
    check("the store is shared with the portal's group, as root's", (os.stat(PST).st_uid, os.stat(PST).st_gid) == (0, PUID) and os.stat(os.path.join(PST, "portal_auth.db")).st_gid == PUID, oct(os.stat(PST).st_mode))
    check("...a planted link was not followed", open(victim).read() == "untouched" and os.stat(victim).st_gid == 0 and stat.S_IMODE(os.stat(victim).st_mode) == 0o600, oct(os.stat(victim).st_mode))
    check("...the salt arrived as a plain file", not os.path.islink(os.path.join(PST, "shared", "governance_salt"))
          and open(os.path.join(PST, "shared", "governance_salt")).read() == open(os.path.join(CMP, "governance_salt")).read().strip())

    # ---------------------------------------------------------------- the real portal process
    def sync_copies():
        """In compose the copies are a read-only mount at <published>/.portal; here they are copied there."""
        dst = os.path.join(PUB, ".portal")
        for x in os.listdir(dst):
            shutil.rmtree(os.path.join(dst, x))
        shutil.copytree(os.path.join(WH, ".portal"), dst, dirs_exist_ok=True)
    HOME = os.path.join(TMP, "home"); os.makedirs(HOME, exist_ok=True); os.chown(HOME, PUID, PUID)
    sync_copies()
    LOG = open(os.path.join(TMP, "portal.log"), "w")
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1", "HOME": HOME, "WAREHOUSE_DIR": PUB, "DKW_PORTAL_STATE_DIR": PST,
           "DKW_COMPUTE_SECRETS_DIR": os.path.join(PST, "shared"), "DKW_STUDIO_DATA_READONLY": "true", "GOVERNANCE_REQUIRE_AUTH": "true", "WEBAUTHN_RP_ID": "localhost",
           "WEBAUTHN_ORIGINS": BASE, "PORTAL_PUBLIC_URL": BASE, "PORTAL_QUERIES_PER_MINUTE": "1000", "PORTAL_SIGNIN_PER_MINUTE": "1000"}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "web.portal:portal", "--host", "127.0.0.1", "--port", str(PORT), "--no-proxy-headers"],
                            env=env, cwd=ROOT, user=PUID, group=PUID, extra_groups=[], stdout=LOG, stderr=subprocess.STDOUT)
    up = False
    for _ in range(120):
        try:
            up = requests.get(BASE + "/", timeout=2).status_code == 200
            break
        except requests.RequestException:
            time.sleep(0.5)
    check("the portal starts as its own user on the published folder", up and proc.poll() is None, open(LOG.name).read()[-1500:])
    H = {"Origin": BASE}

    def enroll(url, aaguid=None):
        s, pk, tok = requests.Session(), Authenticator(), url.split("enroll=")[1]
        o = s.post(BASE + "/portal/api/auth/enroll/options", json={"token": tok}, headers=H)
        if o.status_code != 200:
            return s, pk, o
        o = o.json()
        return s, pk, s.post(BASE + "/portal/api/auth/enroll/verify", headers=H, json={"token": tok, "challenge_id": o["challenge_id"], "name": "k",
                                                                                      "credential": pk.create(o, origin=BASE, rp="localhost", aaguid=aaguid)})

    def signin(pk):
        s = requests.Session()
        o = s.post(BASE + "/portal/api/auth/passkey/options", headers=H)
        if o.status_code != 200:
            return s, o
        o = o.json()
        return s, s.post(BASE + "/portal/api/auth/passkey/login", headers=H, json={"challenge_id": o["challenge_id"], "credential": pk.get(o, origin=BASE, rp="localhost")})
    Q = f"/portal/api/apps/{SHOWN}/widgets/w0/query"
    query = lambda s: s.post(BASE + Q, json={}, headers=H)

    print("a supplier on the published folder")
    J, jpk, r = enroll(inv_jan["enroll_url"])
    check("jan enrols through the link", r.status_code == 200, (r.status_code, r.text[:300]))
    me = J.get(BASE + "/portal/api/me").json()
    check("me names the organisation", me.get("organisation") == "ACME" and me.get("user", {}).get("username") == "jan.acme", me)
    r = J.get(BASE + "/portal/api/apps")
    check("exactly the visible app is listed", r.status_code == 200 and [a["id"] for a in r.json()["apps"]] == [SHOWN], r.text[:300])
    r = J.get(BASE + f"/portal/api/apps/{SHOWN}")
    check("it opens, with its text and download right", r.status_code == 200 and [w.get("markdown") for w in r.json()["app"]["widgets"]] == [None, "**hello**"]
          and r.json()["app"]["widgets"][0].get("downloadable") is True, r.text[:400])
    for a in (WAITING, INTERNAL):
        check(f"the other app is 404 ({'waiting' if a == WAITING else 'internal'})", J.get(BASE + f"/portal/api/apps/{a}").status_code == 404)

    def whole(u):
        """The same request on a portal that reads the whole warehouse (the old way, in this process)."""
        c = TestClient(portal); c.cookies.set(PORTAL_COOKIE, auth.create_access_token(auth.get_user_by_id(u["id"])))
        return c.post(Q, json={})

    def same(s, u, what):
        a, b = query(s), whole(u)
        ok = a.status_code == b.status_code == 200 and a.json()["rows"] == b.json()["rows"] and a.json()["columns"] == b.json()["columns"]
        check(f"{what}: the same rows, masks and row filter as before", ok, (a.status_code, a.text[:300], b.status_code, b.text[:300]))
        return a.json().get("rows") if ok else []
    got = same(J, jan, "jan")
    check("...only jan's rows (owner filter), the e-mail masked", [x["id"] for x in got] == [1, 3] and all("@x.org" not in str(x["email"]) for x in got), got)
    E, _, r = enroll(BASE + "/?enroll=" + webauthn_auth.issue_enrollment(eva["id"], "admin")["token"])
    check("(a new link is not known before the next publication)", r.status_code == 400, r.status_code)
    link = BASE + "/?enroll=" + webauthn_auth.issue_enrollment(eva["id"], "admin")["token"]
    portal_publish.publish()
    E, epk, r = enroll(link)
    check("a new link works after it", r.status_code == 200, (r.status_code, r.text[:200]))
    got = same(E, eva, "eva (exempt supplier)")
    check("...an exempted supplier sees every row of the copy", [x["id"] for x in got] == [1, 2, 3, 4], got)
    blink = BASE + "/?enroll=" + webauthn_auth.issue_enrollment(bob["id"], "admin")["token"]
    portal_publish.publish()
    B, bpk, r = enroll(blink)
    same(B, bob, "bob of the other audience")
    r = J.get(BASE + f"/portal/api/apps/{SHOWN}/widgets/w0/export?format=csv")
    check("a download works", r.status_code == 200 and r.text.startswith("id,region,owner,email"), (r.status_code, r.text[:200]))
    check("the audit events reach the studio", portal_state.ingest() >= 3 and any(x["event"] == "export" for x in portal_store.audit_rows()))

    print("changes arrive, and a mismatch is never served")
    snap = {f: (os.stat(f).st_ino, open(f, "rb").read()) for f in files_of(PUB) if not f.endswith(("published.json", ".publish.lock"))}
    n0 = json.load(open(os.path.join(PUB, "published.json")))
    portal_publish.publish()
    n1 = json.load(open(os.path.join(PUB, "published.json")))
    check("without a change only the time and number move", all(os.stat(f).st_ino == i and open(f, "rb").read() == b for f, (i, b) in snap.items())
          and n1["number"] == n0["number"] + 1 and n1["at"] >= n0["at"], (n0, n1))
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="zqmarksource", column_name="region", tag_key="sensitivity", tag_value="internal", actor="admin")
    check("a rule change the portal has not heard of leaves the last publication in use", query(J).status_code == 200)
    portal_publish.publish()
    r = query(J)
    check("after the publication the stale copy is 503 (being updated)", r.status_code == 503 and "being updated" in r.text, (r.status_code, r.text[:200]))
    build(orders["id"]); build(b_orders["id"]); portal_publish.publish(); sync_copies()
    check("...and served again after its rebuild", query(J).status_code == 200, query(J).text[:200])
    with sqlite3.connect(published("governance.db")) as c:
        c.execute("UPDATE governance_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'version'")
    check("a copy decided under another rules version than the published rules is 503", query(J).status_code == 503)
    os.remove(published("governance.db")); portal_publish.publish()
    check("(a missing file is written again)", query(J).status_code == 200, query(J).text[:200])
    shutil.move(os.path.join(PUB, ".portal", "supplier_acme", "orders"), os.path.join(TMP, "away"))
    check("a copy whose files are gone is 503, not an error", query(J).status_code == 503, query(J).status_code)
    shutil.move(os.path.join(TMP, "away"), os.path.join(PUB, ".portal", "supplier_acme", "orders"))
    groups.revoke("schema", "warehouse.dbo", f"group:{beta['id']}", "admin"); portal_publish.publish()
    check("a revoked source grant makes the audience's copy unavailable", query(B).status_code == 503 and query(J).status_code == 200, (query(B).status_code, query(J).status_code))

    print("the gates")
    with auth.get_db_connection() as c:
        c.execute("UPDATE ip_allowlist SET mode = 'enforce', rules = ? WHERE id = 1", (json.dumps([{"cidr": "203.0.113.0/24", "note": ""}]),))
        c.execute("INSERT INTO network_policies (principal_type, principal_id, rules) VALUES ('user', ?, ?)", (jan["id"], json.dumps([{"cidr": "203.0.113.0/24", "note": "zqmark"}])))
    portal_publish.publish()
    check("the published allowlist and the suppliers' network policy are in the folder", rows(published("auth.db"), "SELECT mode FROM ip_allowlist") == [("enforce",)]
          and [r[0] for r in rows(published("auth.db"), "SELECT principal_id FROM network_policies")] == [jan["id"]])
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from fastapi.testclient import TestClient; import web.portal as p\n"
            "for a in ('203.0.113.9', '198.51.100.9'):\n  c = TestClient(p.portal, client=(a, 4000)); c.cookies.set(p.PORTAL_COOKIE, sys.argv[2]); r = c.get('/portal/api/apps'); print(r.status_code, 'blocked' in r.text)")

    def from_addresses():
        p = subprocess.run([sys.executable, "-c", code, ROOT, J.cookies.get(PORTAL_COOKIE)], capture_output=True, text=True, env=env, user=PUID, group=PUID, extra_groups=[], cwd=ROOT)
        return p.stdout.split("\n")[:2], p.stderr[-600:]
    got = from_addresses()
    check("the address allowlist refuses an address outside it, and lets one inside in", [x.split()[0] for x in got[0]] == ["200", "403"], got)
    with auth.get_db_connection() as c:
        c.execute("UPDATE ip_allowlist SET mode = 'off' WHERE id = 1")
    portal_publish.publish()
    got = from_addresses()
    check("the suppliers' network policy does too", [x.split()[0] for x in got[0]] == ["200", "403"], got)
    with auth.get_db_connection() as c:
        c.execute("DELETE FROM network_policies")
    tom = portal_admin.invite(acme["id"], "tom.acme", "Tom", "admin")
    portal_publish.publish()
    _, _, r = enroll(tom["enroll_url"], aaguid="11111111-1111-1111-1111-111111111111")
    check("a revoked passkey model cannot be registered", r.status_code == 400 and "revoked" in r.text.lower(), (r.status_code, r.text[:300]))
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET expires_at = ? WHERE id = ?", (int(time.time()) - 5, eva["id"]))
    portal_publish.publish()
    check("an expired account's open session is out", E.get(BASE + "/portal/api/me").status_code == 401 and signin(epk)[1].status_code == 401)
    auth.update_user(bob["id"], is_active=False)
    check("a deactivated supplier is out at once, before any publication", B.get(BASE + "/portal/api/me").status_code == 401)
    S, r = signin(bpk)
    portal_publish.publish()
    check("...a session made in the moment before it ends with the next one", S.get(BASE + "/portal/api/me").status_code == 401, r.status_code)
    check("...and no new sign-in after it", signin(bpk)[1].status_code == 401)

    print("out-of-date data closes the portal")
    real = portal_publish._write_sqlite
    before = {f: open(f, "rb").read() for f in files_of(PUB) if not f.endswith(".publish.lock")}
    auth.update_user(jan["id"], display_name="Jan Changed")

    def broken(*a, **k):
        raise OSError("disk full")
    portal_publish._write_sqlite = broken
    try:
        portal_publish.publish(); raised = False
    except Exception:
        raised = True
    portal_publish._write_sqlite = real
    after = {f: open(f, "rb").read() for f in files_of(PUB) if not f.endswith(".publish.lock")}
    check("a failed publication changes no file, not even the time, and leaves no temporary one", raised and after == before, sorted(set(before) ^ set(after)))
    PJ = os.path.join(PUB, "published.json"); good = open(PJ).read()

    def closed(what):
        a = [J.get(BASE + "/portal/api/me"), J.get(BASE + "/portal/api/apps"), query(J), requests.post(BASE + "/portal/api/auth/passkey/options", headers=H)]
        check(f"{what}: every call is 503 with a clear text", all(x.status_code == 503 and "being updated" in x.text for x in a), [(x.status_code, x.text[:80]) for x in a])

    def put(text):
        with open(PJ, "w") as f:
            f.write(text)
    put(json.dumps({**json.loads(good), "at": time.time() - 100}))
    check("100 seconds old is still served", J.get(BASE + "/portal/api/me").status_code == 200)
    put(json.dumps({**json.loads(good), "at": time.time() - 121})); closed("older than the limit")
    check("...the page itself still loads", requests.get(BASE + "/").status_code == 200)
    put(json.dumps({**json.loads(good), "at": time.time() + 600})); closed("a time in the future")
    put("{not json"); closed("unreadable")
    os.remove(PJ); closed("missing")
    tok = J.cookies.get(PORTAL_COOKIE)
    r = J.post(BASE + "/portal/api/auth/logout", headers=H)
    check("sign-out works while it is closed", r.status_code == 200, (r.status_code, r.text[:200]))
    portal_publish.publish()
    check("the next publication opens it again, and that session is over", requests.get(BASE + "/portal/api/me", cookies={PORTAL_COOKIE: tok}).status_code == 401)
    J, r = signin(jpk)
    check("...jan signs in again", r.status_code == 200 and J.get(BASE + "/portal/api/me").json()["user"]["display_name"] == "Jan Changed", r.text[:200])

    print("the publisher in the background")
    portal_publish.start()
    time.sleep(1)
    auth.update_user(jan["id"], display_name="Jan Again")
    t0 = time.time(); seen = None
    while time.time() - t0 < 10:
        if J.get(BASE + "/portal/api/me").json().get("user", {}).get("display_name") == "Jan Again":
            seen = time.time() - t0; break
        time.sleep(0.1)
    check("a change arrives within 3 seconds without anybody asking", seen is not None and seen < 3, seen)
    a0 = json.load(open(PJ)); time.sleep(7); a1 = json.load(open(PJ))
    check("...and the time is renewed every few seconds", a1["at"] > a0["at"], (a0, a1))
    check("...but a quiet studio does not publish all the time (publishing is no change itself)", a1["number"] - a0["number"] <= 2, a1["number"] - a0["number"])
    t0 = time.perf_counter(); portal_publish.publish(); took = time.perf_counter() - t0
    print(f"  (one publication without a change: {took * 1000:.0f} ms)")
    check("still no marker in any byte", not leaks(), leaks())
    log = open(LOG.name).read()
    # A module's logger.error without a handler is printed bare ("Failed to ..."), not with "ERROR": on the server it was
    # "Failed to save storage_mounts.json" and "Failed to initialize history database" (read-only folder).
    bare = [ln for ln in log.splitlines() if re.match(r"(?i)(failed|could not|cannot|unable)\b", ln.strip())]
    check("the portal's log has no error", "Traceback" not in log and "readonly" not in log.lower() and "read-only" not in log.lower()
          and "ERROR" not in log and not bare, bare or log[-2500:])
except SystemExit:
    pass
except Exception:
    import traceback
    traceback.print_exc(); FAIL.append("the script crashed")
    try:
        print(open(os.path.join(TMP, "portal.log")).read()[-2500:])
    except OSError:
        pass
finally:
    if proc:
        proc.kill()

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
