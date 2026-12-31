#!/usr/bin/env python3
"""Stop idle model endpoints in the page (Playwright, /usr/bin/python3): a model's endpoint card says whether its model is loaded
(Stopped when idle before the first call, Running after it), the *Stop when idle after* choice is saved, a test call that had to start
the model shows its cold start, *Pause Endpoint* makes calls refused (the playground shows why) and *Start Endpoint* undoes it, a plain
user sees the state without the controls; zero page errors. Starts its own throwaway studio `ieui` on 8164 with a model runner inside it
(locally with DOCKER_NETWORK=datakilnworks_default).
    python scratch/verify_idle_endpoints_ui.py"""
import os, subprocess, sys
from playwright.sync_api import sync_playwright
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _ui_studio
import _ui_slow
SOCK, TOKEN = "/tmp/mr/runner.sock", "ieui-runner-token"
SETUP = """
import joblib, numpy as np, os, pandas as pd
from sklearn.linear_model import LogisticRegression
from web import auth, serving
auth.create_user("una", "userpass1234", "Una", role="user")
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit()
serving.init_serving_db()
v = serving.create_model_version("churn_clf", stage="Production")
d = f"/workspace/warehouse/mlflow/models/churn_clf/v{v['version']}"; os.makedirs(d, exist_ok=True)
X = pd.DataFrame({"a": [0.0, 1.0, 2.0, 10.0, 11.0, 12.0], "b": [1.0, 0.0, 1.0, 0.0, 1.0, 0.0]})
joblib.dump(LogisticRegression().fit(X, np.array([0, 0, 0, 1, 1, 1])), f"{d}/model.pkl")
api("POST", "/api/models/churn_clf/serving", {})
"""
BASE, STUDIO = _ui_studio.self_started("ieui", 8164, SETUP, env={"MODEL_RUNNER_SOCKET": SOCK, "MODEL_RUNNER_TOKEN": TOKEN})
if STUDIO:
    STUDIO.sh("mkdir -p /tmp/mr && chmod 711 /tmp/mr")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))          # this checkout's runner (an older image has an older one)
    subprocess.run(["docker", "cp", os.path.join(root, "model_runner") + "/.", f"{STUDIO.name}:/opt/model_runner/"], check=True)
    subprocess.run(["docker", "exec", "-d", "-e", f"MODEL_RUNNER_TOKEN={TOKEN}", "-e", "MODEL_RUNNER_WORK_DIR=/tmp/mr/work",
                    "-e", f"MODEL_RUNNER_SOCKET={SOCK}", "-w", "/tmp", STUDIO.name, "sh", "-c",
                    f"python -m uvicorn runner:app --uds {SOCK} --app-dir /opt/model_runner --log-level warning > /tmp/mr/runner.log 2>&1"], check=True)
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
J = "Alpine.$data(document.body)"


def sign_in(page, user, password):
    page.context.clear_cookies()
    page.context.request.post(f"{BASE}/api/auth/login", data={"username": user, "password": password})
    _ui_slow.open_studio(page, BASE)
    page.evaluate(f"{J}.showSettingsModal = false")
    page.wait_for_function(f"() => Alpine.$data(document.body).currentUser?.username === '{user}'", timeout=30000)


def open_model(page):
    page.evaluate(f"""async () => {{ const d = {J}; d.currentView = 'experiments'; d.mlSubTab = 'models';
        await d.fetchRegisteredModels(); d.selectedRegisteredModel = d.registeredModelsList.find(m => m.name === 'churn_clf'); }}""")
    page.wait_for_selector("[data-testid=ep-status]:visible", timeout=20000)


def refresh(page):
    page.evaluate(f"async () => {{ await {J}.fetchRegisteredModels(); }}")
    page.wait_for_timeout(300)


def status(page):
    return page.locator("[data-testid=ep-status]").inner_text().strip()


def score(page):
    page.evaluate(f"""async () => {{ const d = {J}; d.openScorePlayground(d.selectedRegisteredModel);
        d.scoreInputPayload = JSON.stringify({{dataframe_records: [{{a: 11.0, b: 1.0}}]}}); await d.executeModelScore(); }}""")
    return page.evaluate(f"() => ({{ result: {J}.scoreResult, error: {J}.scoreError }})")


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 1500, "height": 1000})
    errs = []; page.on("pageerror", lambda e: errs.append(str(e)))
    page.wait_for_timeout(1500)          # the runner starts in the background

    print("an admin")
    sign_in(page, "admin", "adminpassword123")
    open_model(page)
    check("before the first call: STOPPED WHEN IDLE", status(page) == "STOPPED WHEN IDLE", status(page))
    check("...the detail says the next call starts it", "next call starts it" in page.locator("[data-testid=ep-detail]").inner_text())
    check("no cold start yet", page.locator("[data-testid=ep-cold]").inner_text().strip() == "—")
    check("the made-up 'Avg Latency ~1.4 ms' is gone", "1.4 ms" not in page.locator("[data-testid=ep-status]").locator("xpath=ancestor::div[contains(@class,'rounded-xl')][1]").inner_text())

    page.locator("[data-testid=ep-idle]").select_option("5")
    page.wait_for_function(f"() => {J}.selectedRegisteredModel?.serving_endpoint?.idle_stop_minutes === 5", timeout=10000)
    check("Stop when idle after 5 min is saved", page.evaluate(f"{J}.selectedRegisteredModel.serving_endpoint.idle_stop_minutes") == 5)
    check("...and shown in the detail", "5 min without a call" in page.locator("[data-testid=ep-detail]").inner_text(),
          page.locator("[data-testid=ep-detail]").inner_text())

    res = score(page)
    check("a test call that started the model shows its cold start", res["result"] and res["result"].get("cold_start_s") is not None
          and page.locator("[data-testid=score-cold]").is_visible(), res)
    page.keyboard.press("Escape")
    refresh(page)
    check("after the call: RUNNING", status(page) == "RUNNING", status(page))
    check("...last call shown", "last call" in page.locator("[data-testid=ep-detail]").inner_text(), page.locator("[data-testid=ep-detail]").inner_text())
    check("...and the last cold start", page.locator("[data-testid=ep-cold]").inner_text().strip().endswith(" s"), page.locator("[data-testid=ep-cold]").inner_text())
    res = score(page)
    check("a second call shows no cold start", res["result"] and res["result"].get("cold_start_s") is None and not page.locator("[data-testid=score-cold]").is_visible(), res)
    page.keyboard.press("Escape")

    page.locator("[data-testid=ep-toggle]").click()
    page.wait_for_function(f"() => {J}.selectedRegisteredModel?.serving_endpoint?.state === 'STOPPED'", timeout=10000)
    check("Pause Endpoint: PAUSED", status(page) == "PAUSED", status(page))
    check("...the detail says every call is refused", "every call is refused" in page.locator("[data-testid=ep-detail]").inner_text())
    res = score(page)
    check("a call to a paused endpoint is refused and the playground says why", res["result"] is None and "paused" in (res["error"] or ""), res)
    page.keyboard.press("Escape")
    page.locator("[data-testid=ep-toggle]").click()
    page.wait_for_function(f"() => {J}.selectedRegisteredModel?.serving_endpoint?.state === 'READY'", timeout=10000)
    res = score(page)
    check("Start Endpoint: calls answer again", res["result"] is not None, res)
    page.keyboard.press("Escape")
    check("the idle choice survived pausing and starting", page.evaluate(f"{J}.selectedRegisteredModel.serving_endpoint.idle_stop_minutes") == 5)

    print("a plain user")
    sign_in(page, "una", "userpass1234")
    open_model(page)
    check("sees the state", status(page) in ("RUNNING", "STOPPED WHEN IDLE"), status(page))
    check("...but not the idle choice or the pause button", not page.locator("[data-testid=ep-idle]").is_visible()
          and not page.locator("[data-testid=ep-toggle]").is_visible())
    check("no page errors", not errs, errs[:3])
    b.close()

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
if FAIL and STUDIO:
    print(STUDIO.sh("tail -20 /tmp/mr/runner.log").stdout)
sys.exit(1 if FAIL else 0)
