# Explaining Predictions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `ai_explain(model, features)` returns the model's prediction with each input's SHAP contribution, for tree models, computed in the model runner.

**Architecture:** The worker (`model_runner/worker.py`) gains an explain mode on the same `/predict` request (`"explain": true`): SHAP's
TreeExplainer, the class / measure worked out by an additivity check, refusals with fixed texts. The runner validates the explanations
like probabilities and passes them on; the client and `serving.score_model(explain=True)` carry them; `ai_sql` turns them into the JSON
answer. Nothing else asks for explanations.

**Tech Stack:** Python 3.14, shap 0.54.1, xgboost / lightgbm / scikit-learn, DuckDB UDFs (`web/ai_sql.py`, `web/kernel_model_functions.py`).

**Spec:** `docs/superpowers/specs/2026-12-29-explaining-predictions-design.md`

## Global Constraints

- The model file is only opened and SHAP only runs in the model runner's worker; the studio never imports shap.
- `shap==0.54.1` in `requirements.txt` and `requirements-lock.txt` (+ `slicer`, `cloudpickle`, `tqdm` at the versions a `--no-cache` build's `pip freeze` gives); the image is rebuilt (`docker compose build`).
- Refusal texts (fixed, exact): `"this kind of model cannot be explained yet: only tree models (xgboost, lightgbm, scikit-learn trees and forests)"`, `"the model does not name its inputs and its version has no signature, so the contributions could not be labelled reliably"`, `"the explanation does not add up to the model's output"`, `"<name> is a demo formula, not a trained model: there is nothing to explain"`.
- `measure` is one of `prediction`, `probability`, `log-odds`, `raw score`; `class` is the positive class (two classes) or the predicted class (more), as text; null for a regression.
- Contributions list every input the model uses, sorted by absolute contribution, largest first.
- No "Databricks" in anything the application shows; ISO dates; every refusal is an error, never a placeholder.

## Review Focus

- A text (categorical) input to a tree model: a fixed refusal or a correct explanation, never a crash or a raw library message.
- A missing value (NaN / NULL field) in one row of a batch: the explanation still adds up (trees route missing values).
- A model with many inputs (300): the answer passes the runner's size caps and stays complete.
- 2,048 rows in one SQL vector: explained within the runner's time limit, one answer per row in order.
- `predict` and `ai_explain` on the same model alternating: the cached explainer never changes `predict`'s answers.

---

### Task 1: The worker explains (and the image has shap)

**Files:**
- Modify: `requirements.txt`, `requirements-lock.txt`
- Modify: `model_runner/worker.py`
- Test: `scratch/test_model_runner.py` (new `section_explain_worker`, called after `section_worker`)

**Interfaces:**
- Produces (worker answer, when the request has `"explain": true` and the prediction succeeded): `"explanations": [{"base": float, "values": [float, ...], "measure": str, "class": str | None}]` (one per record, `values` in the order of `"explain_inputs": [str, ...]`), or `{"ok": False, "explain_error": <one of the fixed texts>}`.
- Produces: `explain(model, df, names, names_trusted: bool, probabilities) -> dict` in `model_runner/worker.py`; `EXPLAIN_REASONS: tuple[str, ...]` (the three worker texts of Global Constraints).

- [ ] **Step 1: Add shap to the image.** `shap==0.54.1` in `requirements.txt` (model section); `docker compose build --no-cache datakilnworks-studio`, then regenerate `requirements-lock.txt` from `pip freeze` in the new image as its header says.
  Expected: `docker run --rm localspark-lakehouse-notebook python -c "import shap; print(shap.__version__)"` prints `0.54.1`.
- [ ] **Step 2: Write the failing tests** in `section_explain_worker` (models trained in the test on `make_classification` / `make_regression`, saved with joblib, run through `run_model(..., requests)` with `{"records", "columns", "explain": True}`):
  - `xgboost.XGBClassifier` two classes, trained on a DataFrame: `ok`, one explanation per record, `class == "1"`, `measure in ("log-odds", "probability")`, `abs(base + sum(values) - target) < 1e-3` where target is the logit of `probabilities[i][1]` for log-odds or the probability itself.
  - `lightgbm.LGBMRegressor`: `measure == "prediction"`, `class is None`, sum check against `predictions[i]`.
  - `RandomForestClassifier` with 3 classes: `class == str(predictions[i])`, sum check.
  - `HistGradientBoostingClassifier` two classes: sum check.
  - Refused with the first text: `LogisticRegression`, a `Pipeline(StandardScaler, RandomForestClassifier)`, a 3-class `GradientBoostingClassifier`.
  - A `RandomForestClassifier` trained on a numpy array: with `columns=None` refused with the second text; with `columns=[...]` explained.
  - Review Focus: a row with a `None` input to an XGBClassifier explains and adds up; a 300-input regressor answers 300 values per record; 2,048 rows answer 2,048 explanations; a text column in an XGB model trained with `enable_categorical` answers either a sum-checked explanation or the first text.
  - A request without `explain` answers no `explanations` key (unchanged).
- [ ] **Step 3: Run, verify they fail.** `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh model_runner`. Expected: the explain checks FAIL (no `explanations` key), the old checks pass.
- [ ] **Step 4: Implement `explain(...)` and the `explain` flag in `predict` / `main`.** Names are trusted when they come from `feature_names(model)` or from `columns`; otherwise the second text. `shap.TreeExplainer(model)` built once per worker process (module global keyed by `id(model)`); a `Pipeline` or any shap exception at construction = the first text. Class index: 1 for two classes, the argmax of the probability row otherwise. Measure = the first of `probability` (`probabilities[i][k]`), `log-odds` (logit of it, two classes only, or the model's margin: xgboost `output_margin=True`, lightgbm `raw_score=True`, scikit-learn `decision_function`), `raw score` (that margin for more than two classes), `prediction` (no `predict_proba`), whose value equals `base + sum(values)` within `1e-3 * max(1, |target|)` for every row; none = the third text. Values are plain floats, all finite.
- [ ] **Step 5: Run, verify they pass.** Same command. Expected: `ALL TESTS PASSED`.
- [ ] **Step 6: Commit.** `git add requirements.txt requirements-lock.txt model_runner/worker.py scratch/test_model_runner.py && git commit -m "feat(explain): the model runner's worker explains tree models with SHAP"`

### Task 2: The runner and the client carry explanations

**Files:**
- Modify: `model_runner/runner.py`, `web/model_runner_client.py`
- Test: `scratch/test_model_runner.py` (`section_runner`, `section_client`)

**Interfaces:**
- Consumes: Task 1's worker answer.
- Produces: `POST /predict` accepts `"explain": bool`; answers `"explanations"` and `"explain_inputs"` when asked; an explain refusal = 422 `{"error": <text>, "explain_error": true}` only for a text in `EXPLAIN_REASONS` (anything else: the existing fixed "the model failed: ..." text).
- Produces: `model_runner_client.predict(opened, records, columns, explain: bool = False) -> {"predictions", "probabilities", "features", "explanations" | None, "explain_inputs" | None}`; an explain refusal raises `PredictionError(<text>)`.

- [ ] **Step 1: Write the failing tests.** Runner: `ask(..., explain=True)` on an XGB model answers explanations of the right length; a worker answer with a NaN value, a wrong count, more than 10,000 inputs or a `values` length unlike `explain_inputs` = 422 "the model failed: it returned no usable explanation"; an `explain_error` text not in `EXPLAIN_REASONS` = the generic text. Client: `predict(..., explain=True)` returns them; a LogisticRegression raises `PredictionError` with the first text; `explain=False` sends no `explain` key.
- [ ] **Step 2: Run, verify they fail.** `ci/run_test.sh model_runner` as above. Expected: the new checks FAIL.
- [ ] **Step 3: Implement** `Worker.predict(records, columns, explain=False)`, `_validated(answer, n, explain)` (explanation checks next to the probability checks), `ExplainError` mapped in `predict_route`, and the client's `explain` parameter and answer checks.
- [ ] **Step 4: Run, verify they pass.** Expected: `ALL TESTS PASSED`; `scratch/test_model_runner_compose.py` (host) still passes.
- [ ] **Step 5: Commit.** `git commit -m "feat(explain): the model runner and its client carry explanations"`

### Task 3: ai_explain answers the explanation (SQL and notebooks), docs

**Files:**
- Modify: `web/serving.py` (`score_model(..., explain: bool = False)`, `_score_with_trained_model`), `web/ai_sql.py` (`_score_many`, `_value`, `ai_explain_scalar` docstring), `web/copilot.py` (the function's description), `web/kernel_model_functions.py` (header comment only)
- Modify docs: `docs/index.html` (model functions section and its `ai_explain` example), `README.md`, `FEATURE_COMPARISON.md` (row "Explain a prediction" and line 247's list), `proposals/feature-roadmap-2026-12.md` (item 11 done), `CLAUDE.md` (the predictions bullet)
- Test: `scratch/test_honest_predictions.py`, `scratch/test_model_functions_notebooks.py`, `scratch/test_sql_native_inference.py`

**Interfaces:**
- Consumes: Task 2's client.
- Produces: each prediction dict of `score_model(..., explain=True)` has `"explanation": {"base_value", "measure", "class", "contributions": [{"input", "value", "contribution"}]}` (sorted); `ai_explain` returns `json.dumps({"model_name", "model_version", "stage", "prediction", "explains": {"measure", "class"}, "base_value", "contributions"})`.

- [ ] **Step 1: Write the failing tests.** In `test_honest_predictions.py`: `ai_explain` on a registered XGB model returns JSON whose `contributions` are sorted by `abs(contribution)` and whose `base_value + sum` matches the model's output in `explains.measure`; the `value` of each entry is the record's own value; on a demo formula the query fails with the fourth text; on a registered LogisticRegression with the first text; `predict` on the same model still answers as before (no `explanation` key asked). In `test_model_functions_notebooks.py` and `test_sql_native_inference.py`: replace the recommendation expectations with the JSON shape.
- [ ] **Step 2: Run, verify they fail.** `ci/run_test.sh honest_predictions`, `ci/run_test.sh model_functions_notebooks`. Expected: the ai_explain checks FAIL (they get the recommendation text).
- [ ] **Step 3: Implement.** `score_model(explain=True)` refuses a demo version with the fourth text before scoring; `_score_with_trained_model` passes `explain` and builds `explanation` (names from `explain_inputs`, values from the record); `_score_many(name, features, explain=False)`; `apply` asks for explanations only for `ai_explain`; `_value("ai_explain", ...)` builds the JSON (`default=` as `ai_predict`). The `recommendation` field stays in `score_model`'s answer for the REST serving API.
- [ ] **Step 4: Run, verify they pass,** plus `ci/run_test.sh model_runner`, `ai_query_llm`, `ai_text_functions`, `copilot_llm`. Expected: all pass.
- [ ] **Step 5: Docs** as listed in Files (manual example with a real tree model and the JSON answer; what is refused and why). `python3 scratch/test_iso_dates.py` passes.
- [ ] **Step 6: Commit.** `git commit -m "feat(explain): ai_explain returns the model's own explanation"`

## Closing checks

- `python3 scratch/test_governance_coverage.py` (no new execution site) and `python3 ci/test_run_local.py` pass.
- `ci/plan.json` needs no new entry (the tests above are already in it); confirm with `grep -c model_runner ci/plan.json`.
