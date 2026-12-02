"""One model file in one process: `python -I worker.py <model path>`.

Started by the model runner (runner.py) already as the model's own uid, in its private folder, with an empty environment and resource
limits. Opening a pickle runs whatever code it holds: that code runs here, with nothing to read and no network (see the runner's
container in docker-compose.yml). This file imports nothing from the studio.

Protocol on the original stdin / stdout: frames of a 4-byte big-endian length plus UTF-8 JSON.
  start:   {"ok": true, "features": [str] | null}   or {"ok": false, "error": "<ExcType>: <message>"}
  request: {"records": [dict], "columns": [str] | null}
  answer:  {"ok": true, "predictions": [...], "probabilities": [[float]] | null}
           or {"ok": false, "error": ...} (the model failed) or {"ok": false, "input_error": ...} (the records lack an input)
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


def predict(model, records, columns):
    import numpy as np
    import pandas as pd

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

    def call(method):
        try:
            return method(df)
        except Exception:
            return method(df.values)          # a model trained without column names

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
    return {"ok": True, "predictions": predictions, "probabilities": probabilities}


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
            answer = predict(model, req.get("records") or [], req.get("columns"))
            send(proto_out, answer)
        except BaseException as e:
            try:
                send(proto_out, {"ok": False, "error": _error(e)})
            except Exception:
                return 1


if __name__ == "__main__":
    sys.exit(main())
