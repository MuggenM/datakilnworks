# Stop idle model endpoints

Roadmap item 3.9 (`proposals/feature-roadmap-2027-01.md`). Owner decision 2026-12-31: as proposed below, and **a paused endpoint
refuses calls**.

## Why

A model endpoint should use no memory while nobody calls it and come back by itself on the next call, like a warehouse. The model
runner already does this for every model alike (`MODEL_RUNNER_IDLE_SECONDS`, 600 s: a worker without a call is stopped, the next call
starts it again), but nobody can see it, it cannot be set per endpoint, and a caller is not told that the call had to start the model.
On top, *Pause Endpoint* only changed a label: a paused endpoint still answered every call (`serving.score_model` never read the state).

## What changes

- **Paused refuses calls.** `score_model` (every path: `/api/models/{name}/score`, `predict()` and the other SQL functions, notebooks)
  raises `PredictionError` "the endpoint for <model> is paused" when the model's endpoint has state `STOPPED`. A model without an
  endpoint row is served as today.
- **Stop when idle, per endpoint**: column `idle_stop_minutes` on `serving_endpoints` (NULL = the runner's default; 0 = off: stopped
  only when the runner needs the room; else 1..1440). Set with the existing `POST /api/models/{name}/serving` (admin / power user),
  validated. The client sends it with each `/predict` as `idle_seconds`; the runner keeps it on the worker (the latest call's value) and
  its idle loop uses it instead of `IDLE_SECONDS`. Least-recently-used eviction when the pool is full is unchanged.
- **Cold start reported**: the runner's `/predict` answer carries `cold_start_s` when the call started the worker (load time). The
  client passes it on; `score_model` returns `cold_start_s` (or null) and stores `last_cold_start_s` / `last_cold_start_at` on the endpoint.
- **State shown**: the runner gets `GET /status` (token; per loaded model: SHA-256, seconds since its last call, idle limit; no paths, no
  uids). The model's GET adds `serving_endpoint.runtime` = `running` (its file's SHA is loaded; `last_call_s`), `stopped` (not loaded:
  the next call starts it), or `unknown` (runner unreachable), computed in a worker thread with a short timeout. Demo formulas have no
  worker: `runtime` = `formula`.
- **Page** (model detail, endpoint card): the dot and text show Running (last call N min ago) / Stopped when idle (next call starts it;
  last cold start N s) / Paused (calls refused); a "Stop when idle after" select: Off, 5, 10 (default), 30, 60 minutes.
- **Docs**: manual, README, CLAUDE.md, FEATURE_COMPARISON row "Stops serving when idle" (✅ with what it does), roadmap 3.9 done.

## Approaches considered

1. Per-endpoint limit sent with each call, kept by the runner (chosen): the runner stays the only place that stops workers, nothing new
   runs in the studio.
2. A studio loop that tells the runner to stop a model: a second place deciding about workers, and a stop could race a call.
3. Keep the one global setting and only show the state: does not give a per-endpoint choice, which the roadmap item asks for.

## Left to the builder

Exact wording, where the select sits on the card, how the endpoint's file SHA is computed (the client's cached `_sha_of`).

## Tests

`scratch/test_model_runner.py` (idle limit per worker, `cold_start_s`, `/status`), `scratch/test_honest_predictions.py` or a new
`scratch/test_idle_endpoints.py` (paused refuses on every path, setting validated, runtime states), a browser test for the card.
