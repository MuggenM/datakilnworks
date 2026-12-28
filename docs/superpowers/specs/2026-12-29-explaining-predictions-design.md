# Explaining predictions — design

Roadmap item 11 (`proposals/feature-roadmap-2026-12.md`, 3.11). Approved by the user 2026-12-28 ("yes, run with it").

## Intent and why

Someone who scores rows with `predict()` wants to see *why* one row scored as it did: which inputs pushed this prediction up or down,
and by how much (why is this machine flagged at risk, why did this customer get a high churn score). Today `ai_explain(model, features)`
exists but explains nothing: it passes on a `recommendation` text from the model's answer, or errors when there is none
(`web/ai_sql.py::_value`; `FEATURE_COMPARISON.md` marks it ❌ for that reason). This makes it real.

## Goals

- `ai_explain(model, features)` returns, for each row, the model's prediction, a starting value, what the numbers measure, and every
  input with its value and its contribution (SHAP values), largest effect first.
- Wherever `predict()` works it works: the SQL editor, notebooks (local and sandboxed kernels, `web/kernel_model_functions.py`), with the
  same rights, limits and errors (`ai_sql.apply` -> `serving.score_model`).
- Exact explanations for tree models: xgboost, lightgbm and scikit-learn trees (decision trees, random forests, extra trees, gradient
  boosting, histogram gradient boosting), regression and classification.

## Non-goals

- Other model types (linear models, neural networks, scikit-learn pipelines, custom pyfunc classes): they need a sample of the training
  data as a reference, which the model registry does not store. They get a clear error now; supporting them is later work.
- A screen for it. It is a SQL function like the other model functions.
- Explaining the demo formulas: they have no model file.
- Global explanations (feature importance over a whole table): a user can aggregate the per-row answers in SQL.

## Anti-goals (a failure even if it runs)

- Numbers that look like an explanation but are not one: contributions whose sum does not give the model's own output in the unit the
  answer names. Then the call fails, never shows them (same rule as predictions: the model's own answer or an error).
- The model file opened, or SHAP run, in the studio process (a model file runs its own code: only the model runner opens one).
- A placeholder answer ("No action required.", an empty list) where an explanation is not possible.

## Constraints

- Everything model-related stays in the model runner's worker (`model_runner/worker.py`): its own uid, `python -I`, rlimits (2 GB), no
  secrets, the runner's answer validation (`model_runner/runner.py::_validated`). SHAP runs there, in the same request as the prediction.
- Python 3.14 image. `shap` 0.54.1 installs next to the pinned packages (checked 2026-12-28 with a dry run: it adds `slicer`, `cloudpickle`,
  `tqdm`; no numba). It goes into `requirements.txt` + `requirements-lock.txt` (regenerated from a `--no-cache` build's `pip freeze`, per
  CLAUDE.md), so the image must be rebuilt. Dependabot gets no new ignore entry unless a cap appears.
- The runner's time limit per request (`PREDICT_TIMEOUT`) applies to the explanation too. SQL sends up to 2,048 rows per call.

## Approaches

1. **SHAP's TreeExplainer in the worker, tree models only (chosen).** Exact and fast, needs only the model file, one library for all
   three tree families. Cost: a new dependency and an image rebuild; other model types are refused.
2. **Each library's own contributions** (xgboost `pred_contribs`, lightgbm `pred_contrib`), no new dependency. Cost: no scikit-learn
   trees at all, and three code paths for units and classes.
3. **Model-agnostic SHAP (KernelExplainer) for every model.** Needs a reference sample of the training data that nobody stores, is slow
   and approximate. Ruled out by the anti-goal about numbers that are not an explanation.

## How it works (decided)

- **What the user calls:** `SELECT ai_explain('handtest_model_xgb', {'a': 1, 'b': 2})`. The answer is JSON text, like `ai_predict`:

  ```json
  {"model_name": "handtest_model_xgb", "model_version": "2", "stage": "None",
   "prediction": 1,
   "explains": {"measure": "log-odds", "class": "1"},
   "base_value": -0.41,
   "contributions": [{"input": "b", "value": 2, "contribution": 0.93},
                     {"input": "a", "value": 1, "contribution": -0.12}]}
  ```

  `measure` is one of `prediction` (regression), `probability`, `log-odds`, `raw score`: whatever unit the model's trees add up in.
  `class` is set for a classifier: the positive class of a two-class model, the predicted class of a multi-class one. Contributions
  list every input the model uses, sorted by absolute size.
- **The path:** `ai_sql.apply("ai_explain", ...)` asks `serving.score_model(..., explain=True)`; `model_runner_client.predict` sends
  `"explain": true` with the records; the worker answers `"explanations"` next to `"predictions"`; the runner validates them (finite
  numbers, one per record, one value per input, sizes capped) like it validates probabilities; the client and `score_model` pass them on;
  `ai_sql._value` builds the JSON. `predict` and the other functions never ask for explanations (no cost for them).
- **In the worker:** `shap.TreeExplainer(model)` built on first use and kept with the model; an unsupported model (shap raises, or the
  model is a pipeline / not one of the tree families) answers an explain error with a fixed text: "this kind of model cannot be
  explained yet: only tree models (xgboost, lightgbm, scikit-learn trees and forests)".
- **The check:** for every row, `base_value + sum(contributions)` must equal the model's own output in the stated measure (within a small
  tolerance): the regression prediction, the class probability, or the class log-odds (logit of the probability for two classes, the
  model's raw margin where it gives one). A row that does not match fails the call ("the explanation does not add up to the model's
  output"). The worker works out the measure by this check, never by assuming a library's default.
- **Multi-class scikit-learn `GradientBoostingClassifier`** (call after the builder check): SHAP 0.54.1 refuses it ("only supported
  for binary classification", checked 2026-12-28; its two-class form, `HistGradientBoostingClassifier` and the forests work for any
  number of classes). It gets the same fixed "cannot be explained yet" error; no second explanation engine for it.
- **Input names must be the model's own** (call after the builder check): a contribution is only worth something under the right input
  name. `predict` falls back from the model's own names (`feature_names_in_`, the booster's names) to the version's signature and then to
  the order of the keys in the user's record; for `ai_explain` the last fallback is refused ("the model does not name its inputs and its
  version has no signature, so the contributions could not be labelled reliably"), because the additivity check cannot see a wrong
  order. The worker reports where its names came from; the explanation path refuses the record-order case.
- **Demo formulas:** `ai_explain` on one is refused ("<name> is a demo formula, not a trained model: there is nothing to explain").
- **Old behaviour:** the `recommendation` text is gone from `ai_explain`. Every place that shows or documents the old behaviour changes
  with it: the manual, README, `FEATURE_COMPARISON.md` (row "Explain a prediction" -> ✅ with what it covers), samples and notebook
  templates that call it, the notebook kernel's function list (same name, still VARCHAR).

## Left to the builder

- The exact tolerance of the check, and how the runner caps the explanation's size (inputs per record).
- How the worker tells the tree families apart and finds the class index; how a multi-class raw margin is checked.
- Whether explanations are computed in one SHAP call per request or in chunks under the time limit.
- Test layout: extend `scratch/test_model_runner.py` (worker + runner + client: each tree family, regression, two-class, multi-class,
  a refused linear model and pipeline, the additivity check, the validation) and the SQL / notebook tests of the model functions
  (`test_honest_predictions.py`, `test_model_functions_notebooks.py`).
