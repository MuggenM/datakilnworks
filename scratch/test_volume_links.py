#!/usr/bin/env python3
"""Temporary download links for volume files (docs/superpowers/specs/2026-12-31-volume-download-links-design.md).
Creating (rights, roles, a masked user refused, lifetime and per-user limits, the token shown once and stored only as a hash), using
WITHOUT a session (exact bytes, download headers, one text for every failure), every re-check at use (expiry, revoke, uses, the creator
deactivated / role changed / masked later / catalog access lost, the file replaced or changed, the volume gone), the miss limit per
address, listing and revoking (own, admin all), the audit (no token in it), VOLUME_LINKS=off. Throwaway warehouse, in-process API."""
import hashlib, json, os, sqlite3, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="vlinks_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata", "volumes"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9", RESULT_CACHE="off",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "VOLUME_LINKS", "VOLUME_LINK_ROLES",
          "VOLUME_LINK_MAX_HOURS", "VOLUME_LINK_MAX_USES", "VOLUME_LINK_MAX_PER_USER", "STUDIO_PUBLIC_URL"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from fastapi.testclient import TestClient
from web import auth
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def client(name=None, ip="203.0.113.7"):
    c = TestClient(app_module.app, client=(ip, 50000))
    if name:
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
DEAD = "This link does not work"
def token_of(link): return link.rsplit("/files/", 1)[1]
def path_of(link): return "/files/" + token_of(link)
def audit(action):
    from web.governance import store
    c = store.get_db()
    try: return [(o, json.loads(d or "{}")) for o, d in c.execute("SELECT object, detail FROM governance_audit WHERE action = ?", (action,)).fetchall()]
    finally: c.close()

try:
    for name, role in (("pat", "power_user"), ("una", "user"), ("pam", "power_user")):
        auth.create_user(name, "userpass1234", name.title(), role=role)
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    ADMIN, PAT, UNA, PAM, ANON = client("admin"), client("pat"), client("una"), client("pam"), client()
    r = ADMIN.post("/api/volumes", json={"catalog": "warehouse", "schema": "landing", "name": "drops"})
    check("setup: a volume", r.status_code == 200, r.text[:200])
    DATA = b"id,amount\n1,10\n2,20\n"
    r = ADMIN.post("/api/volumes/warehouse/landing/drops/upload", files={"file": ("orders 2026.csv", DATA)})
    check("setup: a file in it", r.status_code == 200, r.text[:200])
    URL = "/api/volumes/warehouse/landing/drops/links"

    print("1. creating a link")
    r = PAT.post(URL, json={"path": "orders 2026.csv", "hours": 2})
    d = r.json()
    check("a power user creates one", r.status_code == 200 and d.get("link", "").startswith("http") and "/files/" in d.get("link", ""), r.text[:300])
    link = d.get("link", "")
    check("...the link names no path, catalog or file", all(x not in link for x in ("landing", "drops", "orders", "warehouse")), link)
    check("...it expires in about 2 hours", abs(time.mktime(time.strptime(d["expires_at"], "%Y-%m-%dT%H:%M:%SZ")) - time.mktime(time.gmtime()) - 7200) < 120, d.get("expires_at"))
    db = sqlite3.connect(os.path.join(WH, ".metadata", "volume_links.db"))
    stored = [r[0] for r in db.execute("SELECT token_sha256 FROM links")]
    check("only the token's SHA-256 is stored", stored == [hashlib.sha256(token_of(link).encode()).hexdigest()] and token_of(link) not in json.dumps(stored), stored)
    check("refused: more hours than the maximum (24)", PAT.post(URL, json={"path": "orders 2026.csv", "hours": 25}).status_code == 400)
    check("refused: less than an hour", PAT.post(URL, json={"path": "orders 2026.csv", "hours": 0}).status_code == 400)
    check("refused: a file that does not exist (404)", PAT.post(URL, json={"path": "nope.csv", "hours": 1}).status_code == 404)
    check("refused: a folder or a path out of the volume (400/404)", PAT.post(URL, json={"path": "../x", "hours": 1}).status_code in (400, 404))
    r = UNA.post(URL, json={"path": "orders 2026.csv", "hours": 1})
    check("a plain user may not by default (403)", r.status_code == 403, (r.status_code, r.text[:200]))
    check("no session = 401", ANON.post(URL, json={"path": "orders 2026.csv", "hours": 1}).status_code == 401)

    print("2. using it without a session")
    r = ANON.get(path_of(link))
    check("anyone with the link gets the exact bytes", r.status_code == 200 and r.content == DATA, (r.status_code, r.content[:80]))
    h = r.headers
    check("...as a download, never a page", h.get("content-type", "").startswith("application/octet-stream") and "attachment" in h.get("content-disposition", "")
          and "orders 2026.csv" in h.get("content-disposition", "").replace("%20", " ") and h.get("x-content-type-options") == "nosniff"
          and "no-store" in h.get("cache-control", "") and h.get("referrer-policy") == "no-referrer", dict(h))
    use = audit("VOLUME_LINK_USE")
    check("the use is audited (link id, address, bytes), never the token", len(use) == 1 and use[0][1].get("bytes") == len(DATA)
          and use[0][1].get("client") and token_of(link) not in json.dumps(use), use)
    cre = audit("VOLUME_LINK_CREATE")
    check("creating was audited too, without the token", len(cre) == 1 and token_of(link) not in json.dumps(cre) and "orders 2026.csv" in json.dumps(cre), cre)

    print("3. every use checks again")
    LAST = {}
    def fresh(who=None, hours=1, path="orders 2026.csv"):
        r = (who or PAT).post(URL, json={"path": path, "hours": hours})
        LAST["id"] = r.json().get("id") if r.status_code == 200 else None
        return r.json().get("link", "") if r.status_code == 200 else ""
    def dead(lk, what):
        r = ANON.get(path_of(lk))
        check(what, r.status_code == 404 and DEAD in r.text and "orders" not in r.text, (r.status_code, r.text[:200]))
    dead(link.replace(token_of(link), "x" * 43), "a wrong token: the one text")
    lk = fresh()
    from web import volume_links
    with sqlite3.connect(os.path.join(WH, ".metadata", "volume_links.db")) as c:
        c.execute("UPDATE links SET expires_at = '2020-01-01T00:00:00Z' WHERE token_sha256 = ?", (hashlib.sha256(token_of(lk).encode()).hexdigest(),))
    dead(lk, "an expired link")
    lk = fresh(); lid = LAST["id"]
    r = PAT.post(f"/api/volume-links/{lid}/revoke")
    check("the creator revokes a link", r.status_code == 200, r.text[:200])
    dead(lk, "a revoked link")
    os.environ["VOLUME_LINK_MAX_USES"] = "2"
    lk = fresh()
    ok = [ANON.get(path_of(lk)).status_code for _ in range(2)]
    check("uses up to the limit work", ok == [200, 200], ok)
    dead(lk, "...one more is refused")
    os.environ.pop("VOLUME_LINK_MAX_USES")
    lk = fresh()
    r = ADMIN.post("/api/volumes/warehouse/landing/drops/upload", files={"file": ("orders 2026.csv", b"id,amount\n9,99\n")}, data={"overwrite": "true"})
    check("setup: the file is replaced", r.status_code == 200, r.text[:200])
    dead(lk, "a replaced file is not served")
    rid = LAST["id"]
    dead(lk, "...asked again")
    mine = {x["id"]: x for x in PAT.get("/api/volume-links").json()["links"]}
    check("refused downloads do not count as uses", mine[rid]["uses"] == 0, mine[rid])
    check("...and the list says the file changed", mine[rid]["state"] == "file changed or gone", mine[rid]["state"])
    lk = fresh()
    fp = os.path.join(WH, "volumes", "warehouse", "landing", "drops", "orders 2026.csv")
    if not os.path.exists(fp):
        import glob; fp = (glob.glob(os.path.join(WH, "**", "orders 2026.csv"), recursive=True) or [fp])[0]
    with open(fp, "ab") as f: f.write(b"3,30\n")
    dead(lk, "a changed file is not served")
    lk = fresh()
    auth.update_user(auth.get_user_by_username("pat")["id"], role="user")
    dead(lk, "the creator's role is no longer allowed")
    auth.update_user(auth.get_user_by_username("pat")["id"], role="power_user")
    check("...and the same link works again once it is (it was never revoked)", ANON.get(path_of(lk)).status_code == 200)
    auth.update_user(auth.get_user_by_username("pat")["id"], is_active=False)
    dead(lk, "the creator is deactivated")
    auth.update_user(auth.get_user_by_username("pat")["id"], is_active=True)
    PAT = client("pat")

    print("4. masks and catalog access")
    r = ADMIN.post("/api/catalogs", json={"name": "Lab", "id": "lab"})
    ADMIN.post("/api/catalogs/lab/permissions", json={"username": "pam", "permission": "READ"})
    r = ADMIN.post("/api/volumes", json={"catalog": "lab", "schema": "dbo", "name": "box"})
    check("setup: a volume in a private catalog pam may read", r.status_code == 200, r.text[:200])
    ADMIN.post("/api/volumes/lab/dbo/box/upload", files={"file": ("x.txt", b"secret box")})
    r = PAM.post("/api/volumes/lab/dbo/box/links", json={"path": "x.txt", "hours": 1})
    check("pam makes a link to it", r.status_code == 200, r.text[:200])
    lk2 = r.json().get("link", "")
    check("...it works", ANON.get(path_of(lk2)).content == b"secret box")
    r = ADMIN.delete("/api/catalogs/lab/permissions/pam")
    check("setup: pam loses READ on the catalog", r.status_code == 200, r.text[:200])
    dead(lk2, "the creator lost access to the catalog")
    check("una (no access) gets 404 for creating there", UNA.post("/api/volumes/lab/dbo/box/links", json={"path": "x.txt", "hours": 1}).status_code in (403, 404))
    lk = fresh()
    d = app_module.app  # noqa
    sqlr = ADMIN.post("/api/sql/execute", json={"query": "CREATE TABLE warehouse.dbo.people AS SELECT * FROM (VALUES ('a@x', 1)) v(email, id)"})
    from web.governance import tags as gov_tags, policies
    gov_tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", column_name="email", tag_key="pii", tag_value="email", actor="admin")
    pol = policies.create_policy({"name": "Mask PII", "tag_key": "pii", "mask_type": "redact", "except_roles": ["admin"]}, "admin")
    check("setup: a masking policy that applies to pat", pol is not None)
    dead(lk, "the creator is now under a masking policy")
    r = PAT.post(URL, json={"path": "orders 2026.csv", "hours": 1})
    check("...and cannot create links any more (403)", r.status_code == 403 and "mask" in r.text.lower(), (r.status_code, r.text[:200]))
    check("an admin (exempt) still can", ADMIN.post(URL, json={"path": "orders 2026.csv", "hours": 1}).status_code == 200)

    print("5. limits, lists, off switch")
    ADMIN.post("/api/volumes/warehouse/landing/drops/upload", files={"file": ("gone.csv", b"a\n1\n")})
    r = ADMIN.post(URL, json={"path": "gone.csv", "hours": 1}); gone_id = r.json().get("id")
    r = ADMIN.delete("/api/volumes/warehouse/landing/drops/files", params={"path": "gone.csv"})
    check("setup: a linked file is deleted", r.status_code == 200, r.text[:200])
    st = {x["id"]: x["state"] for x in ADMIN.get("/api/volume-links").json()["links"]}
    check("the list says its file is gone", st.get(gone_id) == "file changed or gone", st.get(gone_id))
    check("a link whose file is still there stays live", "live" in st.values(), sorted(set(st.values())))
    os.environ["VOLUME_LINK_MAX_PER_USER"] = "2"
    codes = [ADMIN.post(URL, json={"path": "orders 2026.csv", "hours": 1}).status_code for _ in range(2)]
    check("the live links per user are capped (the third is 429 or 409)", codes[-1] in (409, 429), codes)
    os.environ.pop("VOLUME_LINK_MAX_PER_USER")
    own = PAT.get("/api/volume-links").json()["links"]
    check("pat lists only pat's links, with state, uses, expiry and file, never a token",
          own and all(x["creator"] == "pat" for x in own) and all({"id", "state", "uses", "expires_at", "path"} <= set(x) for x in own)
          and not any("token" in k for x in own for k in x), own[:2])
    alll = ADMIN.get("/api/volume-links?all=1").json()["links"]
    check("an admin lists everyone's", {"pat", "pam", "admin"} <= {x["creator"] for x in alll}, {x["creator"] for x in alll})
    check("pat's ?all=1 is still only pat's", {x["creator"] for x in PAT.get("/api/volume-links?all=1").json()["links"]} == {"pat"})
    other = [x for x in alll if x["creator"] == "pam"][0]["id"]
    check("pat cannot revoke pam's link (404)", PAT.post(f"/api/volume-links/{other}/revoke").status_code == 404)
    check("an admin can", ADMIN.post(f"/api/volume-links/{other}/revoke").status_code == 200)
    check("revokes are audited", len(audit("VOLUME_LINK_REVOKE")) == 2, audit("VOLUME_LINK_REVOKE"))
    lk = ADMIN.post(URL, json={"path": "orders 2026.csv", "hours": 1}).json().get("link", "")
    os.environ["VOLUME_LINKS"] = "off"
    dead(lk, "VOLUME_LINKS=off: every link stops working")
    check("...and none can be created (403)", ADMIN.post(URL, json={"path": "orders 2026.csv", "hours": 1}).status_code == 403)
    os.environ.pop("VOLUME_LINKS")
    check("...back on, the link works again", ANON.get(path_of(lk)).status_code == 200)
    os.environ["STUDIO_PUBLIC_URL"] = "https://dkw.example.org"
    check("links use STUDIO_PUBLIC_URL when set", ADMIN.post(URL, json={"path": "orders 2026.csv", "hours": 1}).json().get("link", "").startswith("https://dkw.example.org/files/"))
    os.environ.pop("STUDIO_PUBLIC_URL")

    print("6. guessing")
    GUESS = client(ip="198.51.100.9")
    codes = [GUESS.get("/files/" + "g%040d" % i).status_code for i in range(31)]
    check("30 wrong tokens from one address are 404, then 429", codes[:30] == [404] * 30 and codes[30] == 429, codes[-3:])
    check("...a real link from that address is refused meanwhile too (429)", GUESS.get(path_of(lk)).status_code == 429)
    check("...another address is not affected", ANON.get(path_of(lk)).status_code == 200)
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
