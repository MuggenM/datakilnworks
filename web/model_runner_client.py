"""The studio's (and compute nodes') way to a model's predictions: the model runner (model_runner/runner.py), over a Unix socket.

A model file is never opened as a model here: opening a pickle runs its code, and that must happen only in the runner's locked-down
container. This module reads the file's BYTES through an already-opened fd (volumes.OpenedFile, no link followed). It sends the
SHA-256 first (cached per unchanged file: SQL calls this once per row) and streams the file to POST /model/<sha> only when the runner
answers 409 need_model.

MODEL_RUNNER=off, a missing socket, a wrong token or an unreachable runner all give "the model runner is not available"; the details
go to the log only. Env: MODEL_RUNNER_SOCKET (/run/model-runner/runner.sock), MODEL_RUNNER_TOKEN or MODEL_RUNNER_TOKEN_FILE
(/run/model-runner-token/token), MODEL_RUNNER_MAX_MODEL_MB (200).
"""
import hashlib
import json
import logging
import math
import os
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger("localspark.model_runner_client")

NOT_AVAILABLE = "the model runner is not available"
TIMEOUT = 90.0


def _error(text: str):
    from web.serving import PredictionError
    return PredictionError(text)


def enabled() -> bool:
    return os.getenv("MODEL_RUNNER", "on").strip().lower() not in ("off", "false", "0", "no")


def _socket() -> str:
    return os.getenv("MODEL_RUNNER_SOCKET", "/run/model-runner/runner.sock")


def _token() -> Optional[str]:
    token = os.getenv("MODEL_RUNNER_TOKEN", "").strip()
    if token:
        return token
    try:
        with open(os.getenv("MODEL_RUNNER_TOKEN_FILE", "/run/model-runner-token/token")) as f:
            return f.read().strip() or None
    except OSError:
        return None


def max_model_mb() -> float:
    try:
        return float(os.getenv("MODEL_RUNNER_MAX_MODEL_MB", "200"))
    except ValueError:
        return 200.0


_SHA_CACHE: Dict[tuple, str] = {}
_SHA_LOCK = threading.Lock()


def _file_sha256(fd: int) -> str:
    digest, offset = hashlib.sha256(), 0
    while True:
        chunk = os.pread(fd, 1 << 20, offset)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)
        offset += len(chunk)


def _sha_for(opened) -> str:
    """The file's SHA-256, computed once per unchanged file (device, inode, size, mtime and ctime of the opened fd)."""
    st = os.fstat(opened.fd)
    key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    with _SHA_LOCK:
        if key in _SHA_CACHE:
            return _SHA_CACHE[key]
    sha = _file_sha256(opened.fd)
    with _SHA_LOCK:
        if len(_SHA_CACHE) >= 256:
            _SHA_CACHE.pop(next(iter(_SHA_CACHE)))
        _SHA_CACHE[key] = sha
    return sha


def _chunks(fd: int, limit: int):
    offset = 0
    while True:
        chunk = os.pread(fd, 1 << 20, offset)
        if not chunk:
            return
        offset += len(chunk)
        if offset > limit:
            raise ValueError("the model file grew while it was sent")
        yield chunk


def _jsonable(value: Any) -> Any:
    """Values SQL hands over (DECIMAL, dates, NumPy scalars) as JSON values; anything else cannot be sent to the model."""
    import datetime
    import decimal
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(type(value).__name__)


def _plain_ok(v: Any) -> bool:
    return isinstance(v, (str, bool, int)) or (isinstance(v, float) and math.isfinite(v))


EXPLAIN_MAX_ROWS = 256          # rows per explanation request: each one gets the runner's whole time limit
EXPLAIN_MAX_VALUES = 60_000     # rows x inputs per request: ~1.5 MB of contributions, far below the runner's 8 MB answer limit


def predict(opened, records: List[Dict[str, Any]], columns: Optional[List[str]], explain: bool = False,
            idle_seconds: Any = None) -> Dict[str, Any]:
    """{"predictions", "probabilities", "features", "explanations", "explain_inputs"} from the runner, or PredictionError. The two
    explanation keys are None unless `explain` (ai_explain: SHAP contributions, computed in the runner's worker). Explanations are
    asked for in parts (EXPLAIN_MAX_ROWS, EXPLAIN_MAX_VALUES): a notebook sends 2,048 rows at once, and 300 inputs of them are
    ~13 MB of numbers, past the runner's answer limit, and a large forest would pass its time limit."""
    if explain:
        width = max(1, len(columns) if columns else max((len(r) for r in records), default=1))
        step = max(1, min(EXPLAIN_MAX_ROWS, EXPLAIN_MAX_VALUES // width))
        if len(records) > step:
            parts = [_predict_once(opened, records[i:i + step], columns, True, offset=i, idle_seconds=idle_seconds) for i in range(0, len(records), step)]
            if any(pt["explain_inputs"] != parts[0]["explain_inputs"] for pt in parts):
                raise _error("the model failed: it returned no usable explanation")
            probs = [pt["probabilities"] for pt in parts]
            return {"predictions": [v for pt in parts for v in pt["predictions"]],
                    "probabilities": None if any(p is None for p in probs) else [row for p in probs for row in p],
                    "features": parts[0]["features"], "explain_inputs": parts[0]["explain_inputs"],
                    "explanations": [e for pt in parts for e in pt["explanations"]],
                    "cold_start_s": next((pt["cold_start_s"] for pt in parts if pt["cold_start_s"] is not None), None)}
    return _predict_once(opened, records, columns, explain, idle_seconds=idle_seconds)


def _predict_once(opened, records: List[Dict[str, Any]], columns: Optional[List[str]], explain: bool, offset: int = 0,
                  idle_seconds: Any = None) -> Dict[str, Any]:
    if not enabled():
        raise _error(NOT_AVAILABLE)
    limit = max_model_mb()
    too_big = f"the model file is larger than {limit:g} MB"
    if opened.stat.st_size > limit * (1 << 20):
        raise _error(too_big)
    sock, token = _socket(), _token()
    if not os.path.exists(sock) or not token:
        logger.warning("model runner: %s", "no socket at " + sock if not os.path.exists(sock) else "no token")
        raise _error(NOT_AVAILABLE)

    import httpx
    sha = _sha_for(opened)
    body = {"sha256": sha, "records": records, "columns": columns}
    if explain:
        body["explain"] = True
    if idle_seconds is not None:          # "default" = null: the runner's own limit; a number = the endpoint's
        body["idle_seconds"] = None if idle_seconds == "default" else int(idle_seconds)
    try:
        payload = json.dumps(body, default=_jsonable).encode()
    except (TypeError, ValueError) as e:
        raise _error(f"a record holds a value that cannot be sent to the model ({e})")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://model-runner", timeout=TIMEOUT) as c:
            r = c.post("/predict", content=payload, headers=headers)
            if r.status_code == 409:
                up = c.post(f"/model/{sha}", content=_chunks(opened.fd, int(limit * (1 << 20))),
                            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"})
                if up.status_code != 200:
                    r = up
                else:
                    r = c.post("/predict", content=payload, headers=headers)
    except (httpx.HTTPError, OSError, ValueError) as e:
        logger.warning("model runner: %s", e)
        raise _error(NOT_AVAILABLE)
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if r.status_code in (413, 422) and isinstance(answer, dict) and isinstance(answer.get("error"), str):
        record = answer.get("record") if answer.get("explain_error") is True else None
        if type(record) is int and 0 <= record < len(records):       # counted over the whole request, like "record N has missing inputs"
            raise _error(f"{answer['error'][:300]} (record {offset + record})")
        raise _error(answer["error"][:300])
    if r.status_code != 200 or not isinstance(answer, dict):
        logger.warning("model runner answered %s", r.status_code)
        raise _error(NOT_AVAILABLE)
    preds, probs, feats = answer.get("predictions"), answer.get("probabilities"), answer.get("features")
    if not isinstance(preds, list) or len(preds) != len(records) or not all(_plain_ok(v) for v in preds):
        raise _error("the model failed: it returned no usable value")
    if probs is not None and (not isinstance(probs, list) or len(probs) != len(records)
                              or not all(isinstance(row, list) and row and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                                                and math.isfinite(x) for x in row) for row in probs)):
        raise _error("the model failed: it returned no usable probabilities")
    if feats is not None and not (isinstance(feats, list) and all(isinstance(x, str) for x in feats)):
        feats = None
    explanations = inputs = None
    if explain:
        explanations, inputs = answer.get("explanations"), answer.get("explain_inputs")
        if not (isinstance(inputs, list) and inputs and all(isinstance(x, str) for x in inputs) and isinstance(explanations, list)
                and len(explanations) == len(records)
                and all(isinstance(e, dict) and isinstance(e.get("values"), list) and len(e["values"]) == len(inputs)
                        and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in e["values"] + [e.get("base")])
                        and e.get("measure") in ("prediction", "probability", "log-odds", "raw score") for e in explanations)):
            raise _error("the model failed: it returned no usable explanation")
    cold = answer.get("cold_start_s")
    cold = cold if isinstance(cold, (int, float)) and not isinstance(cold, bool) and math.isfinite(cold) and cold >= 0 else None
    return {"predictions": preds, "probabilities": probs, "features": feats, "explanations": explanations, "explain_inputs": inputs,
            "cold_start_s": cold}


def sha_of(opened) -> str:
    """The SHA-256 the runner knows the opened model file by."""
    return _sha_for(opened)


STATUS_TIMEOUT = 2.0


def status() -> Optional[Dict[str, Dict[str, float]]]:
    """{sha256: {"idle_s", "idle_limit_s"}} of the models the runner has loaded, or None when it cannot be asked. A short timeout:
    the models list calls it (in a worker thread)."""
    if not enabled():
        return None
    sock, token = _socket(), _token()
    if not os.path.exists(sock) or not token:
        return None
    import httpx
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://model-runner", timeout=STATUS_TIMEOUT) as c:
            r = c.get("/status", headers={"Authorization": f"Bearer {token}"})
        workers = r.json().get("workers") if r.status_code == 200 else None
    except (httpx.HTTPError, OSError, ValueError, AttributeError):
        return None
    if not isinstance(workers, list):
        return None
    out: Dict[str, Dict[str, float]] = {}
    for w in workers:
        if isinstance(w, dict) and isinstance(w.get("sha256"), str) and len(w["sha256"]) == 64:
            out[w["sha256"]] = {k: float(w[k]) for k in ("idle_s", "idle_limit_s")
                                if isinstance(w.get(k), (int, float)) and not isinstance(w.get(k), bool)}
    return out
