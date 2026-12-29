"""One model file in one process: `python -I worker.py <model path>`.

Started by the model runner (runner.py) already as the model's own uid, in its private folder, with an empty environment and resource
limits. Opening a pickle runs whatever code it holds: that code runs here, with nothing to read and no network (see the runner's
container in docker-compose.yml). This file imports nothing from the studio.

Protocol on the original stdin / stdout: frames of a 4-byte big-endian length plus UTF-8 JSON.
  start:   {"ok": true, "features": [str] | null}   or {"ok": false, "error": "<ExcType>: <message>"}
  request: {"records": [dict], "columns": [str] | null, "explain": bool (optional)}
  answer:  {"ok": true, "predictions": [...], "probabilities": [[float]] | null}
           (+ with explain: "explanations": [{"base", "values", "measure", "class"}], "explain_inputs": [str])
           or {"ok": false, "error": ...} (the model failed) or {"ok": false, "input_error": ...} (the records lack an input)
           or {"ok": false, "explain_error": <one of EXPLAIN_REASONS>, "explain_record": n (optional: the first record that does not add up)}
"""
import json
import math
import os
import struct
import sys

MAX_FRAME = 64 << 20


def _channels():
    """Keep the protocol on private copies of stdin / stdout; whatever the model prints goes to stderr, never into an answer frame."""
    proto_in = os.fdopen(os.dup(0), "rb", buffering=0)
    proto_out = os.fdopen(os.dup(1), "wb", buffering=0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.dup2(2, 1)
    os.close(devnull)
    return proto_in, proto_out


def _read_exact(f, n):
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def recv(f):
    head = _read_exact(f, 4)
    if head is None:
        return None
    n = struct.unpack(">I", head)[0]
    if n > MAX_FRAME:
        return None
    data = _read_exact(f, n)
    return None if data is None else json.loads(data)


def send(f, obj):
    data = json.dumps(obj, allow_nan=False).encode()
    f.write(struct.pack(">I", len(data)) + data)


def _error(exc):
    return f"{type(exc).__name__}: {str(exc)[:300]}"


class Unusable(Exception):
    pass


def _plain(value):
    """A NumPy scalar as a Python value; anything that is no usable result raises."""
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            value = value.item()
        except Exception:
            raise Unusable("the model returned no usable value")
    if isinstance(value, bool) or isinstance(value, (int, str)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise Unusable("the model returned no usable value")


def feature_names(model):
    try:
        if hasattr(model, "feature_names_in_"):
            return [str(c) for c in model.feature_names_in_]
        if hasattr(model, "get_booster"):
            names = model.get_booster().feature_names
            return [str(c) for c in names] if names else None
    except Exception:
        return None
    return None


def predict(model, records, columns, explain_it=False):
    import numpy as np
    import pandas as pd

    names_trusted = bool(feature_names(model) or columns)      # from the model or the version's signature, not the record's key order
    names = feature_names(model) or (list(columns) if columns else None) or list(dict.fromkeys(k for rec in records for k in rec))
    if not names:
        return {"ok": False, "input_error": "the records have no inputs"}
    for idx, rec in enumerate(records):
        missing = [n for n in names if n not in rec]
        if missing:
            return {"ok": False, "input_error": f"record {idx} has missing inputs: {', '.join(missing)}"}

    df = pd.DataFrame([{n: rec[n] for n in names} for rec in records], columns=names)
    for n in names:
        numbers = pd.to_numeric(df[n], errors="coerce")
        if numbers.isna().sum() == df[n].isna().sum():          # otherwise it holds text: the model decides, text never becomes "missing"
            df[n] = numbers

    used = [df]

    def call(method):
        try:
            return method(used[0])
        except Exception:
            used[0] = df.values               # a model trained without column names
            return method(used[0])

    try:
        preds = call(model.predict)
        probs = call(model.predict_proba) if hasattr(model, "predict_proba") else None
    except Exception as e:
        return {"ok": False, "error": _error(e)}

    try:
        arr = np.asarray(preds, dtype=object) if not hasattr(preds, "shape") else np.asarray(preds)
        if arr.ndim == 2 and arr.shape[1] == 1:
            arr = arr.reshape(-1)
        if arr.ndim != 1 or len(arr) != len(records):
            raise Unusable("the model returned a different number of predictions than records")
        predictions = [_plain(v) for v in arr.tolist()] if arr.dtype != object else [_plain(v) for v in arr]
        probabilities = None
        if probs is not None:
            parr = np.asarray(probs, dtype=float)
            if parr.ndim == 1:
                parr = parr.reshape(-1, 1)
            if parr.ndim != 2 or len(parr) != len(records):
                raise Unusable("the model returned a different number of probabilities than records")
            if not np.all(np.isfinite(parr)):
                raise Unusable("the model returned no usable value")
            probabilities = parr.tolist()
    except Unusable as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": _error(e)}
    answer = {"ok": True, "predictions": predictions, "probabilities": probabilities}
    if explain_it:
        ex = explain(model, used[0], names, names_trusted, predictions, probabilities)
        if "explain_error" in ex:
            return {"ok": False, **ex}
        answer.update(ex)
    return answer


# -- explanations (ai_explain) ------------------------------------------------------------------------------------------------------
REFUSE_KIND = "this kind of model cannot be explained yet: only tree models (xgboost, lightgbm, scikit-learn trees and forests)"
REFUSE_NAMES = ("the model does not name its inputs and its version has no signature, so the contributions could not be labelled "
                "reliably")
REFUSE_SUM = "the explanation does not add up to the model's output"
REFUSE_MEMORY = "explaining this model needs more memory than the model runner allows"
EXPLAIN_REASONS = (REFUSE_KIND, REFUSE_NAMES, REFUSE_SUM, REFUSE_MEMORY)
TREE_MODULES = ("xgboost", "lightgbm", "sklearn.ensemble", "sklearn.tree")
_EXPLAINERS = {}


def _margin(model, X):
    """The model's raw output before the link function, asked the way its own library names it (lightgbm passes an unknown
    `output_margin` on as a parameter and answers labels), as floats; None when it has none (a forest)."""
    module = type(model).__module__
    try:
        if module.startswith("xgboost"):
            raw = model.predict(X, output_margin=True)
        elif module.startswith("lightgbm"):
            raw = model.predict(X, raw_score=True)
        elif hasattr(model, "decision_function"):
            raw = model.decision_function(X)
        else:
            return None
        import numpy as np
        return np.asarray(raw, dtype=float)
    except Exception:
        return None


def explain(model, X, names, names_trusted, predictions, probabilities):
    """SHAP contributions of a tree model per record; the measure is the one whose values the contributions add up to. Never a number
    that does not: then REFUSE_SUM."""
    import numpy as np
    if not names_trusted:
        return {"explain_error": REFUSE_NAMES}
    if not type(model).__module__.startswith(TREE_MODULES):
        return {"explain_error": REFUSE_KIND}
    try:
        import shap
        ex = _EXPLAINERS.get(id(model))
        if ex is None:
            ex = _EXPLAINERS[id(model)] = shap.TreeExplainer(model)
        raw = ex.shap_values(X, check_additivity=False)
        vals = np.stack(raw, axis=-1) if isinstance(raw, list) else np.asarray(raw, dtype=float)
        base = np.atleast_1d(np.asarray(ex.expected_value, dtype=float))
    except (MemoryError, ImportError):              # under RLIMIT_AS a library that cannot be mapped is ImportError too
        return {"explain_error": REFUSE_MEMORY}
    except Exception:
        return {"explain_error": REFUSE_KIND}
    n = len(predictions)
    if vals.ndim not in (2, 3) or vals.shape[0] != n or vals.shape[1] != len(names):
        return {"explain_error": REFUSE_SUM}
    probs = np.asarray(probabilities, dtype=float) if probabilities is not None else None
    classes = [str(c) for c in getattr(model, "classes_", [])]
    if probs is None:
        ks = [None] * n
    elif probs.shape[1] == 2:
        ks = [1] * n
    else:
        ks = [int(np.argmax(row)) for row in probs]
    rows, bases = [], []
    for i, k in enumerate(ks):
        if vals.ndim == 3:
            if k is None or k >= vals.shape[2] or k >= len(base):
                return {"explain_error": REFUSE_SUM}
            rows.append(vals[i, :, k]); bases.append(base[k])
        else:
            rows.append(vals[i]); bases.append(base[0])
    sums = np.array([b + r.sum() for b, r in zip(bases, rows)])
    if probs is None:
        candidates = [("prediction", np.asarray(predictions, dtype=float))]
    else:
        p = np.array([probs[i, k] for i, k in enumerate(ks)])
        m = _margin(model, X)
        margin = None
        if m is not None and m.ndim in (1, 2) and m.shape[0] == n and (m.ndim == 1 or m.shape[1] == probs.shape[1]):
            margin = m if m.ndim == 1 else np.array([m[i, k] for i, k in enumerate(ks)])
        with np.errstate(divide="ignore", invalid="ignore"):
            logit = np.log(p / (1 - p))
        # The model's own raw output first: where log-odds happen to equal their probability (x = sigmoid(x) at 0.659) a
        # first-match on "probability" would label log-odds contributions as probabilities.
        if margin is not None:
            candidates = [("log-odds" if probs.shape[1] == 2 else "raw score", margin), ("probability", p)]
        else:
            candidates = [("probability", p)] + ([("log-odds", logit)] if probs.shape[1] == 2 else [])
    best = None                                      # (rows that add up, measure, which do)
    for measure, target in candidates:
        if target is None or len(target) != n:
            continue
        ok = np.isfinite(target) & (np.abs(sums - target) <= 1e-3 * np.maximum(1.0, np.abs(target)))
        if ok.all():
            break
        if best is None or ok.sum() > best[0]:
            best = (int(ok.sum()), measure, ok)
    else:
        if best is not None and best[0] > 0:         # the measure most rows add up in: name the first row that does not
            return {"explain_error": REFUSE_SUM, "explain_record": int(np.flatnonzero(~best[2])[0])}
        return {"explain_error": REFUSE_SUM}
    out = []
    for i, k in enumerate(ks):
        if not (np.all(np.isfinite(rows[i])) and math.isfinite(bases[i])):
            return {"explain_error": REFUSE_SUM}
        label = None if k is None else (classes[k] if k < len(classes) else str(k))
        out.append({"base": float(bases[i]), "values": [float(v) for v in rows[i]], "measure": measure, "class": label})
    return {"explanations": out, "explain_inputs": list(names)}


def main():
    proto_in, proto_out = _channels()
    path = sys.argv[1]
    os.chdir(os.path.dirname(os.path.abspath(path)))          # its private folder (the runner cannot enter it to start us there)
    try:
        import joblib
        model = joblib.load(path)
        if not hasattr(model, "predict"):
            raise TypeError("the file holds no model with a predict method")
        features = feature_names(model)
    except BaseException as e:          # a pickle can raise anything, SystemExit included
        send(proto_out, {"ok": False, "error": _error(e)})
        return 1
    send(proto_out, {"ok": True, "features": features})
    while True:
        try:
            req = recv(proto_in)
        except Exception:
            return 1
        if req is None:
            return 0
        try:
            answer = predict(model, req.get("records") or [], req.get("columns"), req.get("explain") is True)
            send(proto_out, answer)
        except BaseException as e:
            try:
                send(proto_out, {"ok": False, "error": _error(e)})
            except Exception:
                return 1


if __name__ == "__main__":
    sys.exit(main())
