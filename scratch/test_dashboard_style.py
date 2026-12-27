#!/usr/bin/env python3
"""Dashboard colours (design docs/superpowers/specs/2026-12-26-dashboard-colours-design.md): validation, presets, the organisation
default and a dashboard's own colours, who may change them, and what the supplier portal gets published.
    CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh dashboard_style
Throwaway warehouse, in-process API."""
import json, os, sys, tempfile

TMP = tempfile.mkdtemp(prefix="dstyle_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "DKW_PORTAL_DATA_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

TODAY = ['#6366f1', '#38bdf8', '#34d399', '#f472b6', '#fbbf24', '#a78bfa', '#fb923c', '#2dd4bf', '#f87171', '#4ade80',
         '#818cf8', '#60a5fa', '#a3e635', '#e879f9', '#f59e0b']


def refused(value):
    from web import dashboard_style as ds
    try:
        ds.clean_style(value)
        return False
    except ValueError:
        return True


def main():
    from web import dashboard_style as ds
    print("1. validation")
    check("valid: lower-cased", ds.clean_style({"accent": "#ABCDEF", "palette": ["#112233"]})[0] == {"accent": "#abcdef", "palette": ["#112233"]},
          ds.clean_style({"accent": "#ABCDEF", "palette": ["#112233"]}))
    check("a preset", ds.clean_style({"preset": "ocean"})[0] == {"preset": "ocean"})
    check("a colour with a trailing newline is refused", refused({"accent": "#abcdef\n", "palette": ["#112233"]})
          and refused({"accent": "#abcdef", "palette": ["#112233\n"]}))
    check("...and the published colours never carry one", ds.published_colours({"accent": "#abcdef\n", "palette": ["#112233\n"]}) is None,
          ds.published_colours({"accent": "#abcdef\n", "palette": ["#112233\n"]}))
    check("None = the fallback", ds.clean_style(None)[0] is None and ds.clean_style({})[0] is None)
    bad = [{"preset": ["ocean"]}, {"preset": {}}, {"accent": "#abc", "palette": ["#112233"]}, {"accent": "red", "palette": ["#112233"]}, {"accent": "#12345g", "palette": ["#112233"]},
           {"accent": "#ffffff; background:url(x)", "palette": ["#112233"]}, {"accent": 5, "palette": ["#112233"]},
           {"accent": "#112233", "palette": ["#112233"] * 9}, {"accent": "#112233", "palette": []}, {"preset": "nope"},
           {"preset": "ocean", "accent": "#000000"}, {"x": 1}, "ocean", {"accent": "#112233"}, {"accent": "#112233", "palette": "#112233"}]
    check("refused: every bad value", all(refused(b) for b in bad), [b for b in bad if not refused(b)])
    check("warnings: yellow on white, navy on dark", len(ds.clean_style({"accent": "#ffff00", "palette": ["#0f172a"]})[1]) == 2,
          ds.clean_style({"accent": "#ffff00", "palette": ["#0f172a"]})[1])
    check("presets exist", set(ds.PRESETS) == {"default", "ocean", "earth", "high_contrast"}, set(ds.PRESETS))
    check("default: today's colours", ds.resolve({}) == {"accent": "#6366f1", "palette": TODAY, "source": "default"}, ds.resolve({}))

    print("2. organisation and dashboard")
    from fastapi.testclient import TestClient
    from web import auth
    import web.app as app_module
    for u, role in (("ed", "user"), ("vi", "user")):
        auth.create_user(u, "userpass1234", u, role=role)
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    cl = TestClient(app_module.app)
    H = lambda u: {"Authorization": "Bearer " + auth.create_access_token(auth.get_user_by_username(u))}
    r = cl.post("/api/dashboards", json={"name": "Colours test", "description": ""}, headers=H("ed"))
    check("(a dashboard is made)", r.status_code == 200, r.text[:200])
    did = (r.json().get("dashboard") or r.json()).get("id")
    from web.dashboard_permissions import grant_permission
    grant_permission(did, user="vi", level="viewer", granted_by="ed")
    colors = lambda u="ed": cl.get(f"/api/dashboards/{did}", headers=H(u)).json().get("colors")
    check("a new dashboard has today's colours", colors() == {"accent": "#6366f1", "palette": TODAY, "source": "default"}, colors())
    r = cl.put("/api/dashboard-style", json={"style": {"preset": "earth"}}, headers=H("admin"))
    earth = ds.PRESETS["earth"]
    check("the organisation style applies", r.status_code == 200 and colors()["accent"] == earth["accent"] and colors()["source"] == "organisation",
          (r.text[:200], colors()))
    r = cl.put(f"/api/dashboards/{did}/style", json={"style": {"preset": "ocean"}}, headers=H("ed"))
    check("the dashboard's own style wins", r.status_code == 200 and colors()["accent"] == ds.PRESETS["ocean"]["accent"] and colors()["source"] == "dashboard",
          (r.text[:200], colors()))
    cl.put("/api/dashboard-style", json={"style": {"preset": "high_contrast"}}, headers=H("admin"))
    check("...and stays when the organisation style changes", colors()["source"] == "dashboard" and colors()["accent"] == ds.PRESETS["ocean"]["accent"], colors())
    cl.put(f"/api/dashboards/{did}/style", json={"style": None}, headers=H("ed"))
    check("removing it returns to the organisation style", colors()["source"] == "organisation" and colors()["accent"] == ds.PRESETS["high_contrast"]["accent"],
          colors())
    r = cl.put(f"/api/dashboards/{did}/style", json={"style": {"accent": "#ffff00", "palette": ["#112233"]}}, headers=H("ed"))
    check("a hard-to-read colour is saved with a warning", r.status_code == 200 and r.json().get("warnings"), r.text[:300])
    check("a bad value is 400", cl.put(f"/api/dashboards/{did}/style", json={"style": {"accent": "red", "palette": ["#112233"]}}, headers=H("ed")).status_code == 400)
    check("rights: a viewer cannot change it", cl.put(f"/api/dashboards/{did}/style", json={"style": None}, headers=H("vi")).status_code == 403)
    check("...a plain user cannot change the organisation style", cl.put("/api/dashboard-style", json={"style": None}, headers=H("ed")).status_code == 403)
    check("...a viewer gets the colours", colors("vi") and colors("vi")["accent"] == "#ffff00", colors("vi"))
    from unittest import mock
    from web import brand_customization
    with mock.patch.object(brand_customization, "save_config", lambda config: False):
        r = cl.put("/api/dashboard-style", json={"style": {"preset": "earth"}}, headers=H("admin"))
    check("a failed save of the organisation colours says so (no bare 500)", r.status_code == 500
          and "could not be saved" in (r.json().get("detail") or ""), (r.status_code, r.text[:200]))
    g = cl.get("/api/dashboard-style", headers=H("vi"))
    check("any signed-in user reads the organisation style and the presets", g.status_code == 200 and "presets" in g.json(), g.text[:200])

    print("3. what the portal gets")
    from web import portal_apps, portal_publish
    sig = portal_publish._signature()
    ds.set_org_style({"preset": "ocean"})
    check("a change of the organisation style is a change for the publisher", portal_publish._signature() != sig)
    from web.dashboards import load_dashboards_store, save_dashboards_store
    store = load_dashboards_store()
    for d in store:
        if d["id"] == did:
            d["portal"] = {"audiences": ["g1"]}
    save_dashboards_store(store)
    portal_apps._visible = lambda d, g: True
    portal_apps.validate_portal_app = lambda d: None
    apps = [a for a in portal_publish._apps() if a["id"] == did]
    check("a published app with the Default's 15 colours is read back as published (the portal never reads the studio's setting)",
          ds.published_colours({"accent": "#6366f1", "palette": TODAY}) == {"accent": "#6366f1", "palette": TODAY})
    check("the published app carries its resolved colours", apps and apps[0].get("style") == {"accent": "#ffff00", "palette": ["#112233"]},
          apps and apps[0].get("style"))

    # review fixes: a clone keeps the dashboard's own colours; the portal never resolves the studio's setting
    from web import dashboard_apps
    copy_ = dashboard_apps.materialize({"widgets": [], "style": {"preset": "ocean"}}, "Copy", "", "admin")
    check("a clone keeps the dashboard's own colours", copy_.get("style") == {"preset": "ocean"}, copy_.get("style"))
    os.environ["DKW_STUDIO_DATA_READONLY"] = "1"
    try:
        import web.brand_customization as bc
        real = bc.load_config
        bc.load_config = lambda: (_ for _ in ()).throw(OSError("read-only file system"))
        try:
            pub = portal_apps._public_app({"id": "x", "widgets": []})
            check("the portal falls back to the Default for an app published without colours, never reading the studio's setting",
                  pub["style"] == {"accent": "#6366f1", "palette": TODAY}, pub.get("style"))
        except Exception as e:
            check("the portal falls back to the Default for an app published without colours, never reading the studio's setting", False, repr(e))
        finally:
            bc.load_config = real
    finally:
        os.environ.pop("DKW_STUDIO_DATA_READONLY", None)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("the test ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
