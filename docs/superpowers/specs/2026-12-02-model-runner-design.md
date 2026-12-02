# Design: running your own models in a locked-down container

Status: draft, waiting for approval. Approach A was chosen on 2026-12-02.

## Why

Predictions with a trained model (`predict()`, `ai_predict()` and the other SQL functions, plus `POST /api/models/{name}/score`)
need its model file (`model.pkl` / `model.joblib`). Opening such a file **runs any code hidden in it**. Today that would happen inside
the studio, which holds every key and can read all data. Anyone with a notebook can write model files, so
`MODEL_PICKLE_LOADING` is off and your own models only give an error. The goal is to make them work without that risk.

## Goals

- A model that you trained and registered gives real predictions, in SQL and through the serving API.
- A harmful model file can do nothing outside its own process. It can't read the warehouse, keys, other models or other
  models' inputs. It can't reach the studio, the compute nodes or the internet, and it can't change what is stored.
- A model that hangs, uses too much memory or crashes fails only its own request, with a clear error.

## Not included

- Installing a model's own `requirements.txt`. The container has no internet, so it only offers the libraries built into it.
- GPU models, and model formats other than pickle / joblib (ONNX, Torch archives).
- Kubernetes. The Helm chart has no notebook sandbox either. There the feature stays off and the error says so.

## Must never happen

- A model file being opened anywhere else: in the studio, on a compute node or in a Ray actor.
- A prediction that falls back to a guessed value when the model runner fails. That stays an error (the existing rule in
  `serving.score_model`).

## Approaches considered

- **A. A separate model container (chosen).** It is a new service with no network at all, no warehouse and no keys. Each model
  runs in its own process under its own user.
- B. The existing notebook sandbox. Other users' kernels run in that same container, so a harmful model could reach them.
- C. A restricted process inside the studio container. It would still see part of the studio's files and the network.

## How it works

### The container (`model-runner`)

- It uses the same image as the studio, so the Python and library versions match what notebooks use. Started with
  `python -m uvicorn runner:app --uds /run/model-runner/runner.sock --app-dir /opt/model_runner` (new folder `model_runner/`,
  mounted read-only like `sandbox/`).
- **`network_mode: none`.** It has no network interface apart from loopback. The studio and the compute nodes talk to it
  through a Unix socket on a shared named volume (`model-runner-sock`), mounted at `/run/model-runner`.
- `read_only: true`, tmpfs `/tmp`, `cap_drop: ALL` plus only `SETUID` and `SETGID` (to switch to a model's own user),
  `no-new-privileges`, and a memory and process limit for the whole container (4 GB, 512 processes; these can be configured).
- No mount of the warehouse, notebooks, `dkw-secrets` or `dkw-compute-secrets`. Its only secret is its own token, `runner_token`
  (0600, root). The init container creates it in a volume that only the runner, the studio and the compute nodes mount.

### Inside the runner

- The main process (root) only accepts requests that carry the token. It knows two operations:
  - `POST /predict` `{sha256, model_bytes?, records, want_proba}` returns `{predictions, probabilities?}` with plain JSON values
    only. `model_bytes` is sent only when the runner says it doesn't have that file yet (`409 need_model`).
  - `GET /health`.
- **One worker process per model file** (keyed by the file's SHA-256). Each runs under its own uid from a fixed range
  (30001–30064), with a private 0700 folder in `/tmp`. It is started with `python -I`, an empty environment, resource limits
  (address space, CPU seconds, open files) and no extra groups. It loads the model and then answers predictions over a pipe.
  A different model never shares a process or a uid.
- Time limits: loading 60 s, predicting 30 s per request (both can be configured). When a limit is reached, the worker is
  killed and the request fails. Idle workers stop after 10 minutes, and at most 8 run at once (the oldest idle one stops first).
- The runner checks what a worker sends back before it is passed on: lists of the right length, with str / int / float / bool
  values only, and a size limit. The studio checks it again (`_plain` in `serving.py`).

### The studio and compute nodes

- `serving._load_model_artifact` and the call to the model in `_score_with_trained_model` are replaced by a client
  (`web/model_runner_client.py`). The client reads the model file itself through `experiments.open_artifact` / `O_NOFOLLOW`
  (no link is followed). It works out its SHA-256 and sends the file only when the runner asks for it. Everything else in
  `score_model` stays the same: finding the inputs, the rules for probability and tier, and the demo formulas.
- Feature names (`feature_names_in_`, the booster's names) are read inside the worker and returned with the first answer, because
  the studio can no longer look into the object.
- The compute nodes mount the socket and token volume too, so `predict()` in SQL works on them. Ray actors run inside the
  studio container and use the same client.
- `MODEL_RUNNER=on|off` (compose default `on`, Helm `off`). **`MODEL_PICKLE_LOADING` (loading inside the studio) is removed.**
  The setting is ignored and a line in the log says so. That way only one place ever opens a model file. (Claude's call: say
  if you want to keep the old switch.)
- Errors: runner missing or not answering = "the model runner is not available". Timeout, out of memory or crash = "the model
  failed: (reason)". All are `PredictionError`, so the API gives 422 and SQL gives an error. Details go to the studio log, never
  model output.

### Who may predict

No change: the existing rules for the model registry and serving apply. The input rows come from SQL that has already been
checked, so the runner only ever sees what the caller may see.

## Libraries in the image (open, see the question)

A model can only be loaded with the library it was trained with, in a matching version. The image doesn't contain
scikit-learn, XGBoost or LightGBM today. The proposal is to add a fixed set to `requirements.txt` and the lock file, so that
notebooks and the runner have the **same** versions.

## Tests

- `scratch/test_model_runner.py` (in CI). It uses a real runner container and a studio, with throwaway models: a normal
  scikit-learn model that predicts, and harmful model files that try to read `/workspace/warehouse`, the keys, `/proc/1/environ`
  and another model's folder, open a network connection, fork bombs, use too much memory, hang, write to `/`, or return huge or
  odd values. Each must fail without effect, and the next normal prediction must still work.
- The existing `test_honest_predictions.py` is adjusted (the runner takes the place of `MODEL_PICKLE_LOADING`).
- `test_governance_coverage.py` and `ALLOWLIST.md` stay unchanged (the runner runs no SQL).

## Left to the builder

The exact uid range, the limit values and how the init container creates the token. Also the wire format of the pipe
between the runner and a worker (length-prefixed JSON).
