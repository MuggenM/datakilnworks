# MLflow from isolated notebook kernels (design, approved 2026-12-04)

## Why

Hand test J1 found that `mlflow` in a notebook logs nothing. Local kernels run as their own uid (`web/kernel_isolation.py`), so
`web/mlflow_shim._call_api` cannot open `.metadata/experiments.db` (by design), and its HTTP fallback to the studio has no session:
every `/api/2.0/mlflow/*` call got 401 and the shim returned `{}` silently. The routes themselves already apply the right rules
(run owner = caller, owner/admin change runs, admin/power user register models).

## Approaches

1. **Short-lived token for the kernel, MLflow routes only (chosen).** The kernel acts with exactly its owner's rights; isolation stays.
2. Give kernels access to `experiments.db` (rejected): every kernel could edit everyone's runs and models.
3. The studio logs on the kernel's behalf after each cell (rejected): complex, and the file-path problem stays.

## Design

- **Token** (`web/kernel_api_token.py`): JWT, audience `dkw-kernel-api` (signed with the sandbox gateway key; the audience keeps the
  two token kinds apart), subject = the kernel's owner, lifetime `KERNEL_API_TOKEN_TTL` (default 900 s). The studio writes it before
  every cell run (`LocalKernelSession.execute_code`) and before a Papermill notebook task (lifetime = the task's timeout) to
  `<kernel home>/.dkw_api_token`: opened from the root-owned home root through an `O_NOFOLLOW` directory fd that must belong to the
  kernel's uid, written to a fresh `O_EXCL|O_NOFOLLOW` temp file (0600, chowned to the uid) and renamed into place.
- **Where it counts**: only for paths under `/api/2.0/mlflow/`, as `Authorization: Bearer`. `auth.get_current_user` and the gate's
  `http_security.gate_session_user` accept it after the session check fails; the owner's account is resolved on every call (active,
  not deleted, not expired, role admin / power_user / user). Anything else with that token = 401.
- **Shim**: with `DKW_KERNEL_API_URL` set (the kernelspec passes it, `kernel_launch` lets it through), the shim never imports the
  studio's modules (no direct DB, no lineage writes: the studio's lineage scan picks models up), sends the token on every call, and
  raises `MlflowException` with the server's detail on any error status instead of returning `{}`.
- **Artifacts as bytes**: new `POST /api/2.0/mlflow/artifacts/upload?run_id=&path=` (raw body). Run owner or admin; size limit
  `MLFLOW_UPLOAD_MAX_MB` (default 200, the model runner's limit), checked from Content-Length and while streaming; each path part
  through `volumes.clean_component` (no `..`, hidden names, separators); folders opened/created from `WAREHOUSE_DIR` through
  `O_NOFOLLOW` directory fds into the run's folder in the artifact store; written to a hidden temp file and renamed (0644). The
  shim's `log_artifact` reads the file in the kernel (its own rights) and uploads it; a directory is uploaded file by file. The old
  path route stays closed.
- **Out of scope**: sandboxed kernels have no `mlflow` (open list). `NOTEBOOK_KERNEL_ISOLATION=off` keeps the in-process path.

## Tests

`scratch/test_kernel_mlflow.py` (root, throwaway warehouse, a real uvicorn studio on 127.0.0.1): an isolated kernel logs a run,
params, metrics and an sklearn model and registers it; the run is owned by the kernel's owner; the model file is in the store.
Refusals: no token, an expired token, a sandbox-audience token, the token on a non-MLflow route, a plain user registering a model
(error shown in the cell), `..` / hidden names in an upload path, an upload over the limit, another user's run, a planted link at
the token file's name (not followed). Then CI and the VPS update (separate approval).
