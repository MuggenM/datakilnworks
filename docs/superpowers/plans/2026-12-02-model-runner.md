# Model Runner Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Users' own pickled models (scikit-learn, XGBoost, LightGBM) give real predictions. They are loaded only in a
`model-runner` container with no network, no warehouse and no keys, with one process and uid per model file.

**Architecture:** There is a new top-level folder `model_runner/` (like `sandbox/`). `runner.py` is a FastAPI app on a Unix
socket that checks a token and manages a pool of `worker.py` processes, each under its own uid with resource limits and a pipe
protocol. The studio and compute nodes reach it through `web/model_runner_client.py`, which replaces the in-studio
`joblib.load` in `web/serving.py`.

**Tech Stack:** Python 3.11, FastAPI/uvicorn (`--uds`), joblib, scikit-learn, xgboost-cpu, lightgbm, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-02-model-runner-design.md`

## Global Constraints

- Model files are opened only in a runner worker: never in the studio, on a compute node or in a Ray actor. `MODEL_PICKLE_LOADING` is removed, and if it is set, a log line says it is ignored.
- A failure is always `PredictionError` (API 422, SQL error) and never a fallback value. The texts are "the model runner is not available" and "the model failed: <reason>"; details go only to the studio log.
- Runner limits (env, defaults): `MODEL_RUNNER_LOAD_TIMEOUT` 60 s, `MODEL_RUNNER_PREDICT_TIMEOUT` 30 s, `MODEL_RUNNER_IDLE_SECONDS` 600, `MODEL_RUNNER_MAX_WORKERS` 8, worker uids 30001–30064, container memory 4G and pids 512.
- Answers contain only lists of str/int/float/bool of the right length, at most 8 MB per answer.
- `MODEL_RUNNER=on|off`: compose default `on`, Helm `off` (not rendered).
- Libraries: `scikit-learn`, `xgboost-cpu` (the `xgboost` module without the ~200 MB CUDA dependency), `lightgbm`, pinned in `requirements-lock.txt`, Python 3.11 wheels.

## Review Focus

- A model whose `predict` returns NumPy objects, a pandas Series or a 2-D array → plain values, or a clear "the model failed" (Task 2 test `odd_outputs`).
- The same model file registered under two names → one worker (keyed by SHA-256), and a changed file → a new worker (Task 3 test `same_bytes_one_worker`, `changed_file_new_worker`).
- The runner restarts while the studio keeps a cached "has model" → the studio resends on `409 need_model` (Task 4 test `runner_forgets`).
- Ten concurrent predictions on one model → served in turn, none mixed up (Task 3 test `concurrent_same_model`).
- A huge model file (over 500 MB) → refused before sending, with a clear message (Task 4 test `too_big`; `MODEL_RUNNER_MAX_MODEL_MB` default 500).

---

### Task 1: Model libraries in the image

**Files:**
- Modify: `requirements.txt`, `requirements-lock.txt` (regenerated from a `--no-cache` build's `pip freeze`), `.github/dependabot.yml` (only if a new cap appears)
- Modify: `scratch/test_sql_native_inference.py`, `ci/plan.json` (remove its scikit-learn pip extra)

- [ ] **Step 1:** Add `scikit-learn`, `xgboost-cpu` and `lightgbm` to `requirements.txt`. Check with `pip install --dry-run --ignore-installed -r requirements.txt` in `python:3.11-slim` (`--network datakilnworks_default`). Expected: it resolves with the existing pins.
- [ ] **Step 2:** `docker compose build --no-cache datakilnworks-studio`, then regenerate the lock from `pip freeze` (keep the header). Expected: `python -c "import sklearn, xgboost, lightgbm"` in the image prints nothing.
- [ ] **Step 3:** Remove the pip extra from the `sql_native_inference` plan entry. Run `CI_MOUNT_SOURCES=1 ci/run_test.sh sql_native_inference`. Expected: PASS (it still sets `MODEL_PICKLE_LOADING`, which Task 4 changes).
- [ ] **Step 4:** Commit `build(deps): scikit-learn, xgboost-cpu and lightgbm in the image`.

### Task 2: The worker process (`model_runner/worker.py`)

**Files:**
- Create: `model_runner/worker.py`, `scratch/test_model_runner.py` (section "worker")

**Interfaces:**
- Produces: `python -I /opt/model_runner/worker.py <model path>`. It is started already as its uid, with cwd set to its private dir and an empty env. Its stdin/stdout use a frame of a 4-byte big-endian length plus UTF-8 JSON. On start it writes `{"ok": true, "features": [str] | null}` or `{"ok": false, "error": "<ExcType>: <msg ≤ 300 chars>"}`. Then, per request `{"records": [dict], "columns": [str]}`, it answers `{"ok": true, "predictions": [...], "probabilities": [[float]] | null}` or `{"ok": false, "error": ...}`.
- The worker builds the DataFrame exactly as `serving._score_with_trained_model` does today (column order, numeric coercion, retrying with `.values`), and turns every value into a plain Python value. Feature names come from `feature_names_in_`, else `get_booster().feature_names`.

- [ ] **Step 1: Write the failing tests** in `scratch/test_model_runner.py` (runs as root in the image, with a throwaway dir). Use helpers `frame_send` / `frame_recv`, and `spawn(path, uid)`, which uses `subprocess.Popen(..., user=uid, group=uid, extra_groups=[], env={}, cwd=<0700 dir>)` with `preexec_fn` setting `RLIMIT_AS` 2 GiB, `RLIMIT_CPU` 120 s and `RLIMIT_NOFILE` 64. Checks:
  - `sklearn_predicts`: a `LogisticRegression` dumped with joblib returns its predictions and probabilities, equal to the in-process `predict` / `predict_proba`. `features` lists the column names.
  - `xgb_and_lgbm_predict`: the same for `XGBClassifier` and `LGBMClassifier`.
  - `harmful_cannot_read`: pickles whose `__reduce__` tries to open `/workspace/warehouse/.metadata/jwt_secret`, a file 0600 owned by root, `/proc/1/environ` and another worker's 0700 dir. Each starts and returns `PermissionError` text through a predict that reports what it read. Expected: nothing is read.
  - `odd_outputs`: `predict` returning NumPy scalars → plain values. A 2-D array of shape (n, 1) → flattened. An object, NaN or inf → `{"ok": false}`.
  - `bad_file`: a non-pickle file and a truncated pickle → `{"ok": false}` on start, and the process exits.
- [ ] **Step 2:** Run `CI_MOUNT_SOURCES=1 ci/run_test.sh model_runner`. Expected: FAIL (no `model_runner/worker.py`).
- [ ] **Step 3:** Implement `model_runner/worker.py` (its own tiny frame helpers; it imports nothing from `web/`).
- [ ] **Step 4:** Run the tests again. Expected: the "worker" section passes.
- [ ] **Step 5:** Commit `feat(models): a worker process that loads one model file`.

### Task 3: The runner server (`model_runner/runner.py`)

**Files:**
- Create: `model_runner/runner.py`. Modify: `scratch/test_model_runner.py` (section "runner"), `ci/plan.json` (add `model_runner`)

**Interfaces:**
- Consumes: the Task 2 worker command and protocol.
- Produces: `uvicorn runner:app --uds $MODEL_RUNNER_SOCKET --app-dir /opt/model_runner` (default socket `/run/model-runner/runner.sock`, chmod 0666 after bind; the token protects it). Every request needs `Authorization: Bearer <token>`, and the token is compared with `hmac.compare_digest`. The token comes from `MODEL_RUNNER_TOKEN`, else from the file `MODEL_RUNNER_TOKEN_FILE` (default `/run/model-runner-token/token`; created O_EXCL 0600 if missing, as `sandbox/worker._load_worker_token` does). It is then removed from the environment.
  - `POST /predict` with JSON `{"sha256": hex64, "model_b64"?: str, "records": [dict], "columns": [str]}` gives 200 `{"predictions", "probabilities", "features"}`; 409 `{"error": "need_model"}`; 422 `{"error": "the model failed: <reason>"}`; 401 for no or a wrong token; 413 when the body is over `MODEL_RUNNER_MAX_MODEL_MB` × 1.4.
  - `GET /health` gives `{"ok": true, "workers": n}` (with the token).
- Behaviour: `model_b64` is decoded, its SHA-256 must equal `sha256` (else 422), and it is written 0400 to `/tmp/models/<sha>.pkl` owned by the worker's uid. One worker per sha, with uid = 30001 + (slot index), and slots are reused after a worker stops. A per-worker lock serialises requests. The load and predict timeouts kill the worker (SIGKILL, process group). Idle eviction and `MAX_WORKERS` evict the least recently used idle worker; when none is idle, the answer is 422 "the model runner is busy". The answer is validated against the Global Constraints.

- [ ] **Step 1: Write the failing tests.** Start the runner with uvicorn on a socket in the throwaway dir, and use an `httpx` client with `transport=httpx.HTTPTransport(uds=...)`. Checks:
  - `token_required`: no token gives 401, and a wrong one gives 401.
  - `need_model_then_predict`: the first call without bytes gives 409, the call with bytes gives 200, and a third without bytes gives 200.
  - `sha_mismatch`: bytes that don't match the sha give 422.
  - `same_bytes_one_worker`, `changed_file_new_worker`: `/health` worker counts.
  - `timeouts`: a model whose load sleeps 600 s gives 422 "the model failed: it took longer than 60 s to load" (test env `MODEL_RUNNER_LOAD_TIMEOUT=3`). A predict sleeping 600 s is killed the same way. After either, the sklearn model still predicts.
  - `memory_and_fork`: a model that allocates 8 GB, and one that forks 2000 times, each give 422, and the runner still answers.
  - `concurrent_same_model`: 10 threads with different records each get their own predictions.
  - `different_models_different_uids`: two harmful models report their `os.getuid()`, and the uids differ.
  - `evicts_idle`: with `MODEL_RUNNER_MAX_WORKERS=2`, a third model evicts the oldest idle worker.
- [ ] **Step 2:** Run it. Expected: FAIL (no `runner.py`).
- [ ] **Step 3:** Implement `model_runner/runner.py`.
- [ ] **Step 4:** Run it. Expected: the "worker" and "runner" sections pass.
- [ ] **Step 5:** Commit `feat(models): the model runner serves predictions from worker processes`.

### Task 4: Studio and compute nodes use the runner

**Files:**
- Create: `web/model_runner_client.py`. Modify: `web/serving.py:836-1040` (remove `_LOADED_MODEL_CACHE` and `_load_model_artifact`, and change `_score_with_trained_model` and `_find_model_artifact_path`), `scratch/test_honest_predictions.py`, `scratch/test_sql_native_inference.py`, `scratch/test_model_runner.py` (section "client")

**Interfaces:**
- Consumes: Task 3 HTTP API.
- Produces: `model_runner_client.predict(opened: volumes.OpenedFile, records: list[dict], columns: list[str] | None) -> dict` with `{"predictions": list, "probabilities": list | None, "features": list[str] | None}`. It raises `serving.PredictionError`. It reads the bytes from the opened fd (no path is opened again), works out the SHA-256, first sends without the bytes, and sends again on 409. It refuses a file over `MODEL_RUNNER_MAX_MODEL_MB` with "the model file is larger than N MB". Off (`MODEL_RUNNER=off`) or no socket gives "the model runner is not available". Timeout: httpx 90 s.
- `serving._find_model_artifact_path` becomes `_open_model_artifact(version_info, model_name) -> OpenedFile | None`. It uses `experiments.open_artifact` for `runs:/` and run ids, and `volumes.open_warehouse_dir` plus `open_regular_file` for `mlflow/models/<name>/v<n>/`, so no link is followed. Direct `source` paths outside `mlflow/` are still refused.
- `_score_with_trained_model(opened, records, selected_version)`: the feature names come first from the signature (studio side). When the signature has none, the client is called with `columns=None`, and the worker uses the model's own names. `_require_inputs` is then checked against the returned `features` before the result is used. The rest (probability, tier and alert rules) is unchanged.

- [ ] **Step 1: Write the failing tests.**
  - In `test_model_runner.py` "client": with a runner started as in Task 3 (`MODEL_RUNNER_SOCKET`), `serving.score_model` with a registered sklearn model gives its real prediction. `runner_forgets`: after the runner is restarted, the next call still works. `too_big`: with `MODEL_RUNNER_MAX_MODEL_MB=1` and a 2 MB model → PredictionError "larger than 1 MB". A link `model.pkl` → `/etc/passwd` in the artifact folder gives "no model file was found". `runner_off`: `MODEL_RUNNER=off` gives "the model runner is not available", including in SQL `predict()`.
  - In `test_honest_predictions.py`: replace the `MODEL_PICKLE_LOADING` checks. The API answers 422 with "the model runner is not available" when no runner is configured. With a runner, the trained model predicts. With `MODEL_PICKLE_LOADING=on` and no runner, it still answers "not available".
- [ ] **Step 2:** Run `model_runner` and `honest_predictions`. Expected: FAIL.
- [ ] **Step 3:** Implement the client and the `serving.py` changes. Log `MODEL_PICKLE_LOADING is ignored: models run in the model runner` once at import if the variable is set. `test_sql_native_inference.py` starts a runner the same way (shared helper `scratch/_model_runner.py`: `start_runner(tmpdir) -> (socket, token, stop)`).
- [ ] **Step 4:** Run `model_runner`, `honest_predictions`, `sql_native_inference` and `governance_coverage` (host). Expected: all PASS, with no new execution site (the runner runs no SQL).
- [ ] **Step 5:** Commit `feat(models): predictions use the model runner; the studio no longer loads model files`.

### Task 5: Compose, init, compute nodes, Helm, docs

**Files:**
- Modify: `docker-compose.yml` (service `model-runner`; volumes `model-runner-sock` and `model-runner-token`, mounted in the studio and compute nodes read-only for the token; `MODEL_RUNNER` env; remove `MODEL_PICKLE_LOADING`), `Dockerfile` (COPY `model_runner/` to `/opt/model_runner`), `deploy/helm/datakilnworks/templates/*` (`MODEL_RUNNER=off` in studio env), `docs/index.html` (models section and env table), `README.md:328`, `CLAUDE.md` ("Predictions are the model's own" bullet and Compose services table), `ALLOWLIST.md` only if coverage asks
- Create: `scratch/test_model_runner_compose.py` (host, static: `docker compose config --format json`), `ci/plan.json` entry (`host: true`)

**Interfaces:** service `model-runner`: image `localspark-lakehouse-notebook`, `network_mode: none`, `read_only: true`, tmpfs `/tmp` (size 2g), `cap_drop: [ALL]`, `cap_add: [SETUID, SETGID, CHOWN, FOWNER, KILL]`, `security_opt: [no-new-privileges:true]`, `deploy.resources.limits` memory 4G and pids 512, volumes `model-runner-sock:/run/model-runner` and `model-runner-token:/run/model-runner-token`, plus `./model_runner:/opt/model_runner:ro`. No other volume. The studio and compute nodes get `model-runner-sock:/run/model-runner` and `model-runner-token:/run/model-runner-token:ro`. The token file is made by the runner (0640, group 0). The studio and compute nodes run as root, so they can read it, and kernels can't (uid ≥ 20001).

- [ ] **Step 1: Write the failing compose test**: `network_mode` is `none`, there is no volume source containing `warehouse`, `notebooks`, `secrets` or `docker.sock`, there are no `ports`, it is `read_only`, and `cap_add` is exactly the list above. The studio and three compute nodes mount the socket volume. `MODEL_PICKLE_LOADING` appears nowhere.
- [ ] **Step 2:** Run `/usr/bin/python3 scratch/test_model_runner_compose.py`. Expected: FAIL.
- [ ] **Step 3:** Make the compose, Dockerfile and Helm changes, and update the docs (manual: how to register a model trained with the three libraries, what the runner prevents, the limits and their env variables).
- [ ] **Step 4:** Run the compose test, `helm template` (CI static job command), and locally `docker compose up -d model-runner datakilnworks-studio`. Check a prediction through `/api/models/<name>/score` with a model trained in a notebook. Check `docker exec model-runner python -c "import socket; socket.create_connection(('1.1.1.1',80),3)"`, which is expected to give an OSError (network unreachable).
- [ ] **Step 5:** Commit `feat(models): model-runner service; docs`. Push `development` and wait for CI (`wait_ci.sh`).
- [ ] **Step 6:** Add ledger entry J1 to `MANUAL_TESTS.md` (train, register and predict from a notebook in the browser; a harmful model gives an error), with its steps.
