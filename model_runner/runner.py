"""The model runner: users' own model files run here and nowhere else.

`python -m uvicorn runner:app --uds /run/model-runner/runner.sock --app-dir /opt/model_runner`, in the compose service `model-runner`
(no network, read-only root, no warehouse, no keys). The studio and the compute nodes call it through web/model_runner_client.py.

Every model file (keyed by its SHA-256) gets ONE worker process (worker.py) under its own uid from MODEL_RUNNER_UID_BASE.., in a private
0700 folder, started with `python -I`, an environment without secrets and resource limits. A worker answers its requests one at a time.
A load or prediction that takes too long kills the worker, and so does stopping an idle one: every process of its uid is killed.

  POST /predict {"sha256", "records": [dict], "columns": [str] | null, "explain": bool (optional)}
       200 {"predictions", "probabilities", "features"} (+ "explanations", "explain_inputs" when explain)
       | 409 {"error": "need_model"} | 422 {"error": ...} (+ "explain_error": true for an explanation refused, + "record": n for the
       first record whose explanation does not add up) | 401 | 413
  POST /model/<sha256>  the model file as the raw body, streamed to a staging file and checked against the SHA-256 (after a 409)
       200 {"ok": true} | 413 | 422 | 401
  GET  /health  {"ok": true, "workers": n}
Both need `Authorization: Bearer <token>` (MODEL_RUNNER_TOKEN, else the file MODEL_RUNNER_TOKEN_FILE, created 0600 when missing).
"""
import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import resource
import secrets
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s model-runner %(levelname)s %(message)s")
log = logging.getLogger("model-runner")

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "worker.py")


def _num(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


LOAD_TIMEOUT = _num("MODEL_RUNNER_LOAD_TIMEOUT", 60)
PREDICT_TIMEOUT = _num("MODEL_RUNNER_PREDICT_TIMEOUT", 30)
IDLE_SECONDS = _num("MODEL_RUNNER_IDLE_SECONDS", 600)
MAX_WORKERS = max(1, int(_num("MODEL_RUNNER_MAX_WORKERS", 8)))
MAX_MODEL_MB = _num("MODEL_RUNNER_MAX_MODEL_MB", 200)          # 8 workers x 200 MB fit the 2 GB tmpfs
WORKER_MEMORY_MB = int(_num("MODEL_RUNNER_WORKER_MEMORY_MB", 2048))
UID_BASE = int(_num("MODEL_RUNNER_UID_BASE", 30001))
UID_COUNT = int(_num("MODEL_RUNNER_UID_COUNT", 64))
WORK_DIR = os.environ.get("MODEL_RUNNER_WORK_DIR", "/tmp/models")
TOKEN_FILE = os.environ.get("MODEL_RUNNER_TOKEN_FILE", "/run/model-runner-token/token")
MAX_ANSWER = 8 << 20
MAX_MODEL_BYTES = int(MAX_MODEL_MB * (1 << 20))
MAX_REQUEST = 32 << 20          # a /predict body: records only (the model file comes through /model/<sha>)
MAX_STAGED = 4                  # uploaded model files waiting for their worker
STAGED_SECONDS = 120
# Not secrets: they keep numeric libraries to one thread, so a worker stays within its process limit.
# MALLOC_ARENA_MAX: glibc reserves a 64 MB heap per thread that allocates; one lightgbm prediction took a loaded worker from 1.56 to
# 2.08 GB of address space, so the next library it loaded (shap, for ai_explain) failed to map under RLIMIT_AS (2 GB). With 2: +58 MB.
WORKER_ENV = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2", "LANG": "C.UTF-8"}
_SHA = re.compile(r"^[0-9a-f]{64}$")
_EXC = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]{0,60}):")


def _load_token() -> str:
    token = os.environ.pop("MODEL_RUNNER_TOKEN", "").strip()
    if token:
        return token
    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    with open(TOKEN_FILE) as f:
        return f.read().strip()


TOKEN = _load_token().encode()


def _harden_shared_dirs():
    """No folder that every uid may write: a model could otherwise leave the inputs it saw for the next model to read."""
    for d in ("/tmp", "/dev/shm", "/var/tmp"):
        try:
            st = os.stat(d)
            if st.st_uid == 0 and st.st_mode & 0o002:
                os.chmod(d, 0o711)
        except OSError:
            pass


class Failed(Exception):
    """The answer is 422 with this text."""


class NeedModel(Exception):
    pass


def _reason(error: str, stage: str) -> str:
    """The model's own error text stays in this log; the caller gets a reason of fixed words."""
    if error.startswith("the model returned "):
        return "the model failed: it returned " + error[len("the model returned "):]
    m = _EXC.match(error or "")
    kind = f" ({m.group(1)})" if m else ""
    return f"the model failed: it could not be loaded{kind}" if stage == "load" else f"the model failed: it could not score these inputs{kind}"


def _kill_uid(uid: int) -> bool:
    """SIGKILL every process of this uid (a model may have forked and left its process group). False when some survived."""
    for _ in range(100):
        found = False
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/status") as f:
                    line = next((l for l in f if l.startswith("Uid:")), "")
                if line and int(line.split()[1]) == uid:
                    found = True
                    os.kill(int(pid), signal.SIGKILL)
            except (OSError, ValueError, StopIteration):
                continue
        if not found:
            return True
        time.sleep(0.05)
    return False


def _wipe(top: str):
    """Remove a worker's folder. The runner is root WITHOUT DAC_OVERRIDE (compose cap_drop ALL), so every folder the worker owns is first
    given back to root (CAP_CHOWN) and opened 0700, by name relative to its parent's fd: a link is never followed. Every process of the
    worker's uid is gone before this runs."""
    parent_path, name = os.path.split(os.path.abspath(top))
    try:
        parent = os.open(parent_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        _take_back(parent, name, 0)
        shutil.rmtree(name, dir_fd=parent, ignore_errors=True)
    finally:
        os.close(parent)


def _take_back(parent: int, name: str, depth: int):
    if depth > 200:
        return
    try:
        st = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode):
            return
        os.chown(name, 0, 0, dir_fd=parent, follow_symlinks=False)
        os.chmod(name, 0o700, dir_fd=parent)          # a directory owned by root now: nobody else can swap it
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError:
        return
    try:
        for entry in os.listdir(fd):
            _take_back(fd, entry, depth + 1)
    finally:
        os.close(fd)


def _limits():
    mem = WORKER_MEMORY_MB << 20
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    # No RLIMIT_CPU: it counts over the worker's whole life and killed busy workers; each request has its wall-clock limit instead.
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 << 20, 64 << 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class Worker:
    def __init__(self, sha: str, slot: int):
        self.sha, self.slot, self.uid = sha, slot, UID_BASE + slot
        self.dir = os.path.join(WORK_DIR, f"s{slot}")
        self.lock = threading.Lock()
        self.proc = None
        self.features = None
        self.last_used = time.monotonic()
        self.dead = False
        self.idle_seconds = None        # the endpoint's own limit (the latest call's); None = IDLE_SECONDS, 0 = never stopped for idleness
        self.cold_start_s = None        # how long this worker took to start, reported once to the call that started it

    def idle_limit(self) -> float:
        return IDLE_SECONDS if self.idle_seconds is None else self.idle_seconds

    def is_idle(self, now: float) -> bool:
        limit = self.idle_limit()
        return limit > 0 and now - self.last_used > limit

    # -- process ----------------------------------------------------------------------------------------------------------------
    def start(self, staged: str):
        """Start from an uploaded model file (moved into the slot folder)."""
        if not _kill_uid(self.uid):
            raise Failed("the model runner could not free a worker slot")
        _wipe(self.dir)
        os.makedirs(self.dir, mode=0o700)
        path = os.path.join(self.dir, "model.pkl")
        os.rename(staged, path)
        os.chmod(path, 0o400)
        os.chown(path, self.uid, self.uid)
        os.chown(self.dir, self.uid, self.uid)          # last: the runner has no DAC_OVERRIDE, it could not write into it afterwards
        self.proc = subprocess.Popen([sys.executable, "-I", WORKER, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     user=self.uid, group=self.uid, extra_groups=[], env=dict(WORKER_ENV), cwd=WORK_DIR,          # worker.py enters its own folder: Popen's chdir runs before the uid switch
                                     preexec_fn=_limits, start_new_session=True, close_fds=True)
        os.set_blocking(self.proc.stdin.fileno(), False)
        start = self._recv(time.monotonic() + LOAD_TIMEOUT, "load")
        if not start.get("ok"):
            log.warning("model %s did not load: %s", self.sha[:12], str(start.get("error"))[:400])
            raise Failed(_reason(str(start.get("error") or ""), "load"))
        feats = start.get("features")
        self.features = [str(x) for x in feats] if isinstance(feats, list) and all(isinstance(x, str) for x in feats) else None

    def stop(self):
        self.dead = True
        try:
            if self.proc:
                os.killpg(self.proc.pid, signal.SIGKILL)
        except OSError:
            pass
        _kill_uid(self.uid)
        if self.proc:
            try:
                self.proc.wait(5)
            except Exception:
                pass
            for f in (self.proc.stdin, self.proc.stdout):
                try:
                    f.close()
                except Exception:
                    pass
        _wipe(self.dir)

    def _send(self, obj, deadline, stage):
        data = json.dumps(obj).encode()
        buf = memoryview(struct.pack(">I", len(data)) + data)
        fd = self.proc.stdin.fileno()
        while buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            _, w, _ = select.select([], [fd], [], left)
            if w:
                try:
                    n = os.write(fd, buf)
                except BlockingIOError:
                    continue
                except OSError:
                    raise EOFError
                buf = buf[n:]

    def _read(self, n, deadline):
        fd = self.proc.stdout.fileno()
        out = bytearray()
        while len(out) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            r, _, _ = select.select([fd], [], [], left)
            if r:
                chunk = os.read(fd, min(1 << 20, n - len(out)))
                if not chunk:
                    raise EOFError
                out += chunk
        return bytes(out)

    def _recv(self, deadline, stage):
        timeout = LOAD_TIMEOUT if stage == "load" else PREDICT_TIMEOUT
        try:
            n = struct.unpack(">I", self._read(4, deadline))[0]
            if n > MAX_ANSWER:
                raise Failed("the model failed: its answer is larger than 8 MB")
            answer = json.loads(self._read(n, deadline))
            if not isinstance(answer, dict):
                raise Failed("the model failed: it returned no usable value")
            return answer
        except TimeoutError:
            raise Failed(f"the model failed: it took longer than {timeout:g} s" + (" to load" if stage == "load" else ""))
        except EOFError:
            code = self.proc.poll()
            log.warning("model %s stopped (exit %s) during %s", self.sha[:12], code, stage)
            raise Failed("the model failed: it stopped (out of memory or a crash)")
        except ValueError:
            raise Failed("the model failed: it returned no usable value")

    def predict(self, records, columns, explain=False):
        """With self.lock held. Failed = the worker must be stopped, except for an input or scoring error (it stays)."""
        request = {"records": records, "columns": columns}
        if explain:
            request["explain"] = True
        try:
            self._send(request, time.monotonic() + PREDICT_TIMEOUT, "predict")
        except TimeoutError:
            raise Failed(f"the model failed: it took longer than {PREDICT_TIMEOUT:g} s")
        except EOFError:
            raise Failed("the model failed: it stopped (out of memory or a crash)")
        answer = self._recv(time.monotonic() + PREDICT_TIMEOUT, "predict")
        self.last_used = time.monotonic()
        if answer.get("ok") is not True:
            if isinstance(answer.get("input_error"), str):
                raise InputError(answer["input_error"][:300])
            if "explain_error" in answer:                 # only the worker's own fixed texts reach the caller
                record = answer.get("explain_record")
                if answer["explain_error"] in EXPLAIN_REASONS and (record is None or (
                        type(record) is int and 0 <= record < len(records) and answer["explain_error"] == EXPLAIN_REASONS[2])):
                    raise ExplainError(answer["explain_error"], record)
                log.warning("model %s: an explanation refusal that is none of ours: %s", self.sha[:12], str(answer["explain_error"])[:400])
                raise ScoreError(NO_EXPLANATION)
            log.warning("model %s failed to score: %s", self.sha[:12], str(answer.get("error"))[:400])
            raise ScoreError(_reason(str(answer.get("error") or ""), "predict"))
        return _validated(answer, len(records), explain)


class InputError(Exception):
    pass


class ScoreError(Exception):
    pass


def _plain_ok(v):
    return isinstance(v, (str, bool, int)) or (isinstance(v, float) and math.isfinite(v))


EXPLAIN_REASONS = (                              # the same texts as model_runner/worker.py's EXPLAIN_REASONS
    "this kind of model cannot be explained yet: only tree models (xgboost, lightgbm, scikit-learn trees and forests)",
    "the model does not name its inputs and its version has no signature, so the contributions could not be labelled reliably",
    "the explanation does not add up to the model's output",
    "explaining this model needs more memory than the model runner allows",
)
NO_EXPLANATION = "the model failed: it returned no usable explanation"
MEASURES = ("prediction", "probability", "log-odds", "raw score")
MAX_EXPLAIN_INPUTS = 10000


class ExplainError(Exception):
    def __init__(self, text, record=None):
        super().__init__(text)
        self.record = record                         # the first record whose explanation does not add up, when known


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _validated_explanations(answer, n):
    names, ex = answer.get("explain_inputs"), answer.get("explanations")
    if not (isinstance(names, list) and 0 < len(names) <= MAX_EXPLAIN_INPUTS and all(isinstance(x, str) and len(x) <= 500 for x in names)):
        raise ScoreError(NO_EXPLANATION)
    if not (isinstance(ex, list) and len(ex) == n):
        raise ScoreError(NO_EXPLANATION)
    for e in ex:
        if not (isinstance(e, dict) and "class" in e and _number(e.get("base")) and e.get("measure") in MEASURES
                and (e.get("class") is None or (isinstance(e.get("class"), str) and len(e["class"]) <= 200))
                and isinstance(e.get("values"), list) and len(e["values"]) == len(names) and all(_number(v) for v in e["values"])):
            raise ScoreError(NO_EXPLANATION)
    return {"explanations": [{"base": e["base"], "values": e["values"], "measure": e["measure"], "class": e["class"]} for e in ex],
            "explain_inputs": names}


def _validated(answer, n, explain=False):
    preds, probs = answer.get("predictions"), answer.get("probabilities")
    if not isinstance(preds, list) or len(preds) != n or not all(_plain_ok(v) for v in preds):
        raise ScoreError("the model failed: it returned no usable value")
    if probs is not None:
        if (not isinstance(probs, list) or len(probs) != n
                or not all(isinstance(row, list) and 0 < len(row) <= 10000 and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                                                   and math.isfinite(x) for x in row) for row in probs)):
            raise ScoreError("the model failed: it returned no usable probabilities")
    out = {"predictions": preds, "probabilities": probs}
    if explain:
        out.update(_validated_explanations(answer, n))
    return out


# -- the pool --------------------------------------------------------------------------------------------------------------------
_POOL: dict = {}
_POOL_LOCK = threading.Lock()
_STOPPING: set = set()          # slots whose worker is being stopped: never given to a new model before that has finished
_STAGED: dict = {}              # sha -> (path, time) of uploaded model files


def _stop_and_release(w: "Worker"):
    try:
        w.stop()
    finally:
        with _POOL_LOCK:
            _STOPPING.discard(w.slot)


def _free_slot() -> int:
    """With _POOL_LOCK held. A free uid slot. When the pool is full the least recently used idle worker is stopped (in the
    background, its slot reserved until then) and another slot is used."""
    if len(_POOL) >= MAX_WORKERS:
        for w in sorted(_POOL.values(), key=lambda w: w.last_used):
            if w.lock.acquire(blocking=False):
                _POOL.pop(w.sha, None)
                _STOPPING.add(w.slot)
                w.dead = True

                def _evict(w=w):
                    try:
                        _stop_and_release(w)
                        log.info("stopped the least recently used worker %s", w.sha[:12])
                    finally:
                        w.lock.release()
                threading.Thread(target=_evict, daemon=True).start()
                break
        else:
            raise Failed("the model runner is busy")
    used = {w.slot for w in _POOL.values()} | _STOPPING
    free = [i for i in range(UID_COUNT) if i not in used]
    if not free:
        raise Failed("the model runner is busy")
    return free[0]


def _take_staged(sha: str):
    """With _POOL_LOCK held: the uploaded file of this model, or None."""
    item = _STAGED.pop(sha, None)
    return item[0] if item else None


def _acquire(sha: str):
    """The live worker of this model with its lock held, starting it from its uploaded file when there is none."""
    while True:
        with _POOL_LOCK:
            w = _POOL.get(sha)
            new = w is None
            if new:
                staged = _take_staged(sha)
                if staged is None:
                    raise NeedModel()
                try:
                    w = Worker(sha, _free_slot())
                except BaseException:
                    _discard_file(staged)
                    raise
                _POOL[sha] = w
                w.lock.acquire()
        if new:
            began = time.monotonic()
            try:
                w.start(staged)
                w.cold_start_s = round(time.monotonic() - began, 3)
            except BaseException:
                _discard_file(staged)
                _drop(w)
                w.lock.release()
                raise
            return w
        w.lock.acquire()
        if not w.dead:
            return w
        w.lock.release()


def _discard_file(path: str):
    try:
        os.unlink(path)
    except OSError:
        pass


def _drop(w: Worker):
    with _POOL_LOCK:
        if _POOL.get(w.sha) is w:
            _POOL.pop(w.sha)
        _STOPPING.add(w.slot)
    _stop_and_release(w)


_KEEP_IDLE = object()


def predict(sha: str, records, columns, explain=False, idle_seconds=_KEEP_IDLE):
    w = _acquire(sha)
    try:
        if idle_seconds is not _KEEP_IDLE and idle_seconds != w.idle_seconds:
            w.idle_seconds = idle_seconds
            _IDLE_WAKE.set()            # the idle loop may be sleeping for a longer limit
        result = w.predict(records, columns, explain)
        result["features"] = w.features
        result["cold_start_s"], w.cold_start_s = w.cold_start_s, None
        return result
    except Failed:
        _drop(w)
        raise
    finally:
        w.lock.release()


_IDLE_WAKE = threading.Event()


def _idle_loop():
    while True:
        with _POOL_LOCK:
            limits = [w.idle_limit() for w in _POOL.values() if w.idle_limit() > 0] + [IDLE_SECONDS]
        _IDLE_WAKE.wait(max(0.5, min(30.0, min(limits) / 4)))
        _IDLE_WAKE.clear()
        now = time.monotonic()
        with _POOL_LOCK:
            idle = [w for w in _POOL.values() if w.is_idle(now)]
            old = [sha for sha, (_, t) in _STAGED.items() if now - t > STAGED_SECONDS]
            for sha in old:
                _discard_file(_STAGED.pop(sha)[0])
        for w in idle:
            if w.lock.acquire(blocking=False):
                try:
                    if w.is_idle(time.monotonic()):
                        _drop(w)
                        log.info("stopped idle worker %s", w.sha[:12])
                finally:
                    w.lock.release()


# -- HTTP ------------------------------------------------------------------------------------------------------------------------
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.on_event("startup")
def _startup():
    _harden_shared_dirs()
    os.makedirs(WORK_DIR, exist_ok=True)
    os.chmod(WORK_DIR, 0o711)
    d = os.path.abspath(WORK_DIR)
    while True:          # a worker's uid must be able to pass through every folder above its own
        if not os.stat(d).st_mode & 0o001:
            raise RuntimeError(f"{d} is not passable for other users: the workers could not reach their model files")
        if d == "/":
            break
        d = os.path.dirname(d)
    for name in os.listdir(WORK_DIR):          # leftovers of an earlier run
        _wipe(os.path.join(WORK_DIR, name))
    threading.Thread(target=_idle_loop, daemon=True, name="idle-workers").start()


def _authorized(request: Request) -> bool:
    got = request.headers.get("authorization", "")
    return got.startswith("Bearer ") and hmac.compare_digest(got[7:].strip().encode(), TOKEN)


def _err(status, text):
    return JSONResponse({"error": text}, status_code=status)


@app.get("/health")
def health(request: Request):
    if not _authorized(request):
        return _err(401, "unauthorized")
    return {"ok": True, "workers": len(_POOL)}


@app.get("/status")
def status(request: Request):
    """Which models are loaded: SHA-256, seconds since the last call, the idle limit. No paths, uids or slots."""
    if not _authorized(request):
        return _err(401, "unauthorized")
    now = time.monotonic()
    with _POOL_LOCK:
        live = [w for w in _POOL.values() if not w.dead]
        return {"workers": [{"sha256": w.sha, "idle_s": round(max(0.0, now - w.last_used), 1), "idle_limit_s": w.idle_limit()} for w in live]}


_UPLOADS = asyncio.Semaphore(2)          # model files being received at once (each is written to the tmpfs, which counts as memory)


@app.post("/model/{sha}")
async def upload_route(sha: str, request: Request):
    if not _authorized(request):
        return _err(401, "unauthorized")
    if not _SHA.match(sha):
        return _err(422, "the path needs the model file's sha256")
    too_big = _err(413, f"the model file is larger than {MAX_MODEL_MB:g} MB")
    try:
        if int(request.headers.get("content-length") or 0) > MAX_MODEL_BYTES:
            return too_big
    except ValueError:
        return _err(400, "bad content-length")
    async with _UPLOADS:
        path = os.path.join(WORK_DIR, f"up-{secrets.token_hex(8)}")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        digest, size, ok = hashlib.sha256(), 0, False
        try:
            with os.fdopen(fd, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_MODEL_BYTES:
                        return too_big
                    digest.update(chunk)
                    f.write(chunk)
            if digest.hexdigest() != sha:
                return _err(422, "the model file does not match its sha256")
            ok = True
        finally:
            if not ok:
                _discard_file(path)
    with _POOL_LOCK:
        if sha in _POOL or sha in _STAGED:
            _discard_file(path)
        else:
            while len(_STAGED) >= MAX_STAGED:
                oldest = min(_STAGED, key=lambda k: _STAGED[k][1])
                _discard_file(_STAGED.pop(oldest)[0])
            _STAGED[sha] = (path, time.monotonic())
    return {"ok": True}


@app.post("/predict")
async def predict_route(request: Request):
    if not _authorized(request):
        return _err(401, "unauthorized")
    try:
        if int(request.headers.get("content-length") or 0) > MAX_REQUEST:
            return _err(413, "the request is larger than 32 MB")
    except ValueError:
        return _err(400, "bad content-length")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST:
            return _err(413, "the request is larger than 32 MB")
    try:
        req = json.loads(bytes(body))
    except ValueError:
        return _err(422, "the request is not JSON")
    sha, records, columns, explain = req.get("sha256"), req.get("records"), req.get("columns"), req.get("explain", False)
    idle = req.get("idle_seconds", _KEEP_IDLE)          # absent = keep the worker's limit, null = the runner's default
    if idle is not _KEEP_IDLE and idle is not None and (type(idle) is not int or not 0 <= idle <= 86400):
        return _err(422, "idle_seconds must be a whole number of seconds from 0 to 86400")
    if (not isinstance(sha, str) or not _SHA.match(sha) or not isinstance(records, list) or not records or not isinstance(explain, bool)
            or not all(isinstance(r, dict) for r in records)
            or not (columns is None or (isinstance(columns, list) and all(isinstance(c, str) for c in columns)))):
        return _err(422, "a request needs sha256, records and optionally columns")
    try:
        result = await asyncio.to_thread(predict, sha, records, columns, explain, idle)
    except NeedModel:
        return _err(409, "need_model")
    except ExplainError as e:
        body = {"error": str(e), "explain_error": True}
        if e.record is not None:
            body["record"] = e.record
        return JSONResponse(body, status_code=422)
    except InputError as e:
        return JSONResponse({"error": str(e), "input_error": True}, status_code=422)
    except (Failed, ScoreError) as e:
        return _err(422, str(e))
    except Exception:
        log.exception("prediction failed")
        return _err(422, "the model failed: the model runner could not run it")
    return result
