import json
import os
import re
import time
import uuid
import logging
import threading
from typing import Dict, Any, List, Optional

import hashlib

import nbformat
from nbformat.v4 import new_code_cell, new_markdown_cell, new_output
from jupyter_client import KernelManager

logger = logging.getLogger("notebook_runner")

NOTEBOOKS_DIR = os.getenv("NOTEBOOKS_DIR", "/workspace/notebooks")


def get_safe_path(rel_path: str) -> str:
    """Resolve and sanitize relative path against NOTEBOOKS_DIR to avoid traversal."""
    cleaned = rel_path.strip().lstrip("/\\")
    full_path = os.path.abspath(os.path.join(NOTEBOOKS_DIR, cleaned))
    real_base = os.path.abspath(NOTEBOOKS_DIR)
    if os.path.commonpath([full_path, real_base]) != real_base:
        raise ValueError(f"Access denied: path '{rel_path}' escapes notebook directory")
    return full_path


def clean_ansi(text: str) -> str:
    """Remove ANSI escape sequences from strings (e.g. traceback color codes)."""
    if not text:
        return ""
    return re.sub(r"\x1b\[[0-9;]*[mK]", "", text)


class KernelSession:
    """Manages an active IPython kernel for a specific notebook."""

    def __init__(self, notebook_rel_path: str, owner: str = "anonymous"):
        self.notebook_rel_path = notebook_rel_path
        self.owner = owner
        self.km: Optional[KernelManager] = None
        self.kc = None
        self.lock = threading.Lock()
        self.last_active = time.time()
        self.status = "stopped"
        self.execution_count = 0

    # Subclasses (the sandbox worker's kernels) change how the kernel process is created.
    kernel_name = "python3"

    def _start_kwargs(self) -> Dict[str, Any]:
        return {}

    def is_alive(self) -> bool:
        return self.km is not None and self.km.is_alive()

    def start(self, timeout: int = 15):
        with self.lock:
            if self.km is not None and self.km.is_alive():
                return
            logger.info(f"Starting kernel for notebook: {self.notebook_rel_path}")
            self.status = "starting"
            km = KernelManager(kernel_name=self.kernel_name)
            km.start_kernel(**self._start_kwargs())
            kc = km.client()
            kc.start_channels()
            kc.wait_for_ready(timeout=timeout)
            self.km = km
            self.kc = kc
            self.status = "idle"
            self.last_active = time.time()
            logger.info(f"Kernel ready for notebook: {self.notebook_rel_path}")

    def shutdown(self):
        with self.lock:
            if self.kc is not None:
                try:
                    self.kc.stop_channels()
                except Exception:
                    pass
                self.kc = None
            if self.km is not None:
                try:
                    self.km.shutdown_kernel(now=True)
                except Exception:
                    pass
                self.km = None
            self.status = "stopped"

    def kill(self):
        """Stops the kernel process at once, without waiting for a running cell (shutdown() waits for the cell's lock, and a cell's
        timeout is per output message, so a cell that keeps printing never lets go). The cell's own loop then ends with an error."""
        import signal
        km = self.km
        process = getattr(getattr(km, "provisioner", None), "process", None) if km is not None else None
        pid = getattr(process, "pid", None)
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)        # the kernel runs as its own uid: the caller needs CAP_KILL (root / the worker)
            except ProcessLookupError:
                pass
            except OSError as exc:
                logger.warning(f"could not stop the kernel of {self.notebook_rel_path}: {exc}")
        self.status = "stopped"
        if self.lock.acquire(blocking=False):     # idle: tidy up now; busy: the running cell's loop ends on its own (kernel gone)
            try:
                pass
            finally:
                self.lock.release()
            self.shutdown()

    def restart(self, timeout: int = 15):
        self.shutdown()
        self.start(timeout=timeout)

    def execute_code(self, code: str, timeout: int = 120) -> Dict[str, Any]:
        """Executes code in the kernel and captures all IOPub outputs."""
        self.start()
        with self.lock:
            self.last_active = time.time()
            self.status = "busy"
            start_t = time.perf_counter()

            raw_outputs = []
            final_status = "ok"
            exec_count = None

            try:
                msg_id = self.kc.execute(code)

                while True:
                    try:
                        msg = self.kc.get_iopub_msg(timeout=timeout)
                    except Exception as e:
                        logger.warning(f"Kernel timeout or IOPub error: {e}")
                        final_status = "error"
                        raw_outputs.append({
                            "output_type": "error",
                            "ename": "TimeoutError",
                            "evalue": f"Cell execution timed out after {timeout} seconds",
                            "traceback": [f"TimeoutError: Cell execution timed out after {timeout} seconds"]
                        })
                        break

                    header = msg.get("header", {})
                    msg_type = header.get("msg_type")
                    parent_id = msg.get("parent_header", {}).get("msg_id")
                    content = msg.get("content", {})

                    if parent_id != msg_id:
                        continue

                    if msg_type == "status":
                        if content.get("execution_state") == "idle":
                            break

                    elif msg_type == "stream":
                        stream_name = content.get("name", "stdout")
                        text_val = content.get("text", "")
                        raw_outputs.append({
                            "output_type": "stream",
                            "name": stream_name,
                            "text": text_val
                        })

                    elif msg_type in ("execute_result", "display_data"):
                        data_dict = content.get("data", {})
                        if "execution_count" in content:
                            exec_count = content["execution_count"]
                            self.execution_count = exec_count

                        formatted_data = {}
                        if "text/plain" in data_dict:
                            formatted_data["text/plain"] = data_dict["text/plain"]
                        if "text/html" in data_dict:
                            formatted_data["text/html"] = data_dict["text/html"]
                        if "image/png" in data_dict:
                            formatted_data["image/png"] = data_dict["image/png"]
                        if "application/json" in data_dict:
                            formatted_data["application/json"] = data_dict["application/json"]

                        if not formatted_data and data_dict:
                            formatted_data["text/plain"] = str(data_dict)

                        raw_outputs.append({
                            "output_type": msg_type,
                            "data": formatted_data,
                            "metadata": content.get("metadata", {}),
                            "execution_count": content.get("execution_count")
                        })

                    elif msg_type == "error":
                        final_status = "error"
                        cleaned_tb = [clean_ansi(line) for line in content.get("traceback", [])]
                        raw_outputs.append({
                            "output_type": "error",
                            "ename": content.get("ename", "Exception"),
                            "evalue": content.get("evalue", ""),
                            "traceback": cleaned_tb
                        })

                try:
                    reply = self.kc.get_shell_msg(timeout=5)
                    if reply and reply.get("parent_header", {}).get("msg_id") == msg_id:
                        rep_content = reply.get("content", {})
                        if rep_content.get("execution_count"):
                            exec_count = rep_content["execution_count"]
                            self.execution_count = exec_count
                        if rep_content.get("status") == "error":
                            final_status = "error"
                except Exception:
                    pass

            except Exception as e:
                logger.error(f"Unexpected kernel execution error: {e}")
                final_status = "error"
                raw_outputs.append({
                    "output_type": "error",
                    "ename": type(e).__name__,
                    "evalue": str(e),
                    "traceback": [f"{type(e).__name__}: {str(e)}"]
                })

            finally:
                self.status = "idle"

            duration_ms = round((time.perf_counter() - start_t) * 1000, 2)
            if exec_count is None:
                self.execution_count += 1
                exec_count = self.execution_count

            return {
                "status": final_status,
                "execution_count": exec_count,
                "outputs": raw_outputs,
                "duration_ms": duration_ms
            }


def _sandbox_api_token(owner: str, timeout: int) -> str:
    """The MLflow API token for a sandboxed kernel (web/kernel_api_token.py: MLflow routes only, owner = subject)."""
    try:
        from web import kernel_api_token
        return kernel_api_token.mint(owner, lifetime=max(kernel_api_token.ttl(), int(timeout) + 60))
    except Exception as exc:
        logger.warning(f"could not mint the MLflow API token of {owner}: {exc}")
        return ""


class KernelMovedError(RuntimeError):
    """The notebook's kernel was on the other route (local / sandbox) and has been shut down; run again."""


class RemoteKernelSession:
    """
    A kernel that lives in the notebook sandbox container (see sandbox/worker.py) instead of in this process.

    Used for users a masking policy applies to: the sandbox has no access to the warehouse files, runs each user's
    kernels under a separate OS user, and reads data only through the governed endpoint /api/sandbox/sql with a token
    that is bound to that user. Same interface as KernelSession, so the notebook endpoints do not care which they get.
    """

    def __init__(self, notebook_rel_path: str, owner: str, kid_seed: Optional[str] = None):
        self.notebook_rel_path = notebook_rel_path
        self.owner = owner
        self.status = "stopped"
        self.execution_count = 0
        self.job = kid_seed is not None         # a scheduled task's kernel (notebook_runner.run_notebook_in_sandbox), not a user's
        seed = kid_seed if kid_seed is not None else f"{owner}\0{notebook_rel_path}"
        self.kid = hashlib.sha256(seed.encode()).hexdigest()[:32]
        self._alive = False

    def _call(self, method: str, suffix: str = "", body: Optional[dict] = None, timeout: float = 30.0):
        from web import sandbox_client
        return sandbox_client.call(method, f"/kernels/{self.kid}{suffix}", body, timeout=timeout)

    def is_alive(self) -> bool:
        try:
            self._alive = bool(self._call("GET", "/status", timeout=5).get("is_alive"))
        except Exception:
            self._alive = False
        return self._alive

    def start(self, timeout: int = 15):
        pass  # created on first execution by the worker

    def shutdown(self):
        try:
            self._call("DELETE")
        except Exception:
            pass
        self.status = "stopped"

    def kill(self):
        self.shutdown()                         # the worker's DELETE stops the process without waiting (sandbox/worker.py)

    def restart(self, timeout: int = 15):
        from web import sandbox_client
        self._call("POST", "/restart", {"owner": self.owner, "notebook": self.notebook_rel_path,
                                        "token": sandbox_client.mint_kernel_token(self.owner),
                                        "api_token": _sandbox_api_token(self.owner, 60)}, timeout=60)
        self.status = "idle"

    def execute_code(self, code: str, timeout: int = 120) -> Dict[str, Any]:
        from web import sandbox_client
        self.status = "busy"
        try:
            result = self._call("POST", "/execute", {
                "owner": self.owner, "notebook": self.notebook_rel_path, "code": code, "timeout": timeout,
                "token": sandbox_client.mint_kernel_token(self.owner),
                "api_token": _sandbox_api_token(self.owner, timeout)}, timeout=timeout + 45)
        except Exception as exc:
            return {"status": "error", "execution_count": self.execution_count, "duration_ms": 0, "outputs": [{
                "output_type": "error", "ename": "SandboxError", "evalue": str(exc), "traceback": [f"SandboxError: {exc}"]}]}
        finally:
            self.status = "idle"
        self.execution_count = result.get("execution_count") or self.execution_count
        return result


class LocalKernelSession(KernelSession):
    """A kernel in the studio container for a user no policy applies to, run under that user's own OS uid with a clean
    environment (web/kernel_isolation.py): full warehouse data access, no access to the studio's secrets."""

    def __init__(self, notebook_rel_path: str, owner: str = "anonymous"):
        super().__init__(notebook_rel_path, owner)
        from web import kernel_isolation
        self._iso = kernel_isolation.enabled()

    def start(self, timeout: int = 15):
        if self._iso:
            from web import kernel_isolation
            self.kernel_name = kernel_isolation.kernelspec_for(self.owner)      # raises IsolationUnavailable: fail closed
        super().start(timeout=timeout)

    def execute_code(self, code: str, timeout: int = 120) -> Dict[str, Any]:
        if self._iso:
            try:
                from web import kernel_api_token          # the notebook's mlflow calls the studio as the owner with it
                kernel_api_token.write_for(self.owner, lifetime=max(kernel_api_token.ttl(), int(timeout) + 60))
            except Exception as exc:
                logger.warning(f"could not write the kernel API token: {exc}")
        try:
            return super().execute_code(code, timeout=timeout)
        finally:
            if self._iso:
                try:
                    from web import kernel_isolation
                    kernel_isolation.ingest_history(self.owner)
                except Exception as exc:
                    logger.warning(f"could not ingest notebook query history: {exc}")


# Registry of active kernel sessions: { (owner, rel_path, sandboxed): session }. Kernels are per user: two users who open
# the same Shared notebook get separate kernels, so one cannot read or alter the other's variables. A notebook has at most one
# kernel: when the owner's route changes (web/notebook_access.py: a role change, a masking policy that starts or stops
# applying) the kernel on the other side is shut down and the cell is answered with KernelMoved instead of being run.
SESSIONS: Dict[tuple, Any] = {}
SESSIONS_LOCK = threading.Lock()


def _session_and_move(notebook_rel_path: str, owner: str, sandboxed: bool):
    """(session for the current route, "sandbox" | "studio" when a kernel of the other route was shut down, else None)."""
    norm_path = notebook_rel_path.strip().replace("\\", "/").lstrip("/")
    key = (owner, norm_path, bool(sandboxed))
    with SESSIONS_LOCK:
        stale = SESSIONS.pop((owner, norm_path, not bool(sandboxed)), None)
        if key not in SESSIONS:
            SESSIONS[key] = RemoteKernelSession(norm_path, owner) if sandboxed else LocalKernelSession(norm_path, owner)
        session = SESSIONS[key]
    if stale is not None:
        try:
            stale.kill()                        # never wait for its busy cell: a demoted admin's kernel must stop now
        except Exception:
            pass
        return session, ("sandbox" if sandboxed else "studio")
    return session, None


def get_kernel_session(notebook_rel_path: str, owner: str = "anonymous", sandboxed: bool = False):
    """Retrieve or create the session of `owner` for the given notebook (in the sandbox container when `sandboxed`)."""
    return _session_and_move(notebook_rel_path, owner, sandboxed)[0]


def _kernel_moved_result(where: str) -> Dict[str, Any]:
    text = f"The kernel was restarted in the {where}: run the cell again."
    return {"status": "error", "execution_count": None, "duration_ms": 0, "outputs": [{
        "output_type": "error", "ename": "KernelMoved", "evalue": text, "traceback": [f"KernelMoved: {text}"]}]}


def restart_notebook_kernel(notebook_rel_path: str, owner: str = "anonymous", sandboxed: bool = False) -> Dict[str, Any]:
    """Restart kernel for a specific notebook."""
    session = get_kernel_session(notebook_rel_path, owner, sandboxed)
    session.restart()
    return {"success": True, "status": session.status, "message": "Kernel restarted successfully"}


def get_kernel_status(notebook_rel_path: str, owner: str = "anonymous", sandboxed: bool = False) -> Dict[str, Any]:
    """Get the live status of the notebook's kernel."""
    session = get_kernel_session(notebook_rel_path, owner, sandboxed)
    is_alive = session.is_alive()
    return {
        "status": session.status if is_alive else "stopped",
        "is_alive": is_alive,
        "execution_count": session.execution_count,
        "sandboxed": bool(sandboxed)
    }


def _convert_raw_outputs_to_nb_outputs(raw_outputs: List[Dict[str, Any]]) -> list:
    """Converts our internal raw_outputs dict into valid nbformat output objects."""
    nb_outputs = []
    for out in raw_outputs:
        otype = out.get("output_type")
        if otype == "stream":
            nb_outputs.append(new_output(
                output_type="stream",
                name=out.get("name", "stdout"),
                text=out.get("text", "")
            ))
        elif otype == "execute_result":
            nb_outputs.append(new_output(
                output_type="execute_result",
                data=out.get("data", {}),
                metadata=out.get("metadata", {}),
                execution_count=out.get("execution_count")
            ))
        elif otype == "display_data":
            nb_outputs.append(new_output(
                output_type="display_data",
                data=out.get("data", {}),
                metadata=out.get("metadata", {})
            ))
        elif otype == "error":
            nb_outputs.append(new_output(
                output_type="error",
                ename=out.get("ename", "Error"),
                evalue=out.get("evalue", ""),
                traceback=out.get("traceback", [])
            ))
    return nb_outputs


def _parse_cell_for_ui(cell, index: int) -> Dict[str, Any]:
    """Serializes an nbformat cell into the dictionary expected by the studio's notebook view."""
    raw_outputs = []
    for out in getattr(cell, "outputs", []):
        otype = out.get("output_type", "")
        if otype == "stream":
            raw_outputs.append({
                "type": "stream",
                "name": out.get("name", "stdout"),
                "text": out.get("text", "")
            })
        elif otype in ("execute_result", "display_data"):
            data = out.get("data", {})
            html_content = data.get("text/html")
            image_content = data.get("image/png")
            text_content = data.get("text/plain", "")
            raw_outputs.append({
                "type": otype,
                "text": text_content,
                "html": html_content,
                "image": image_content,
                "execution_count": out.get("execution_count")
            })
        elif otype == "error":
            raw_outputs.append({
                "type": "error",
                "ename": out.get("ename", "Error"),
                "evalue": out.get("evalue", ""),
                "traceback": [clean_ansi(l) for l in out.get("traceback", [])],
                "text": f"{out.get('ename', 'Error')}: {out.get('evalue', '')}"
            })

    return {
        "index": index,
        "id": cell.get("id"),
        "type": cell.cell_type,
        "source": cell.source,
        "execution_count": getattr(cell, "execution_count", None),
        "outputs": raw_outputs,
        "ai": ai_mark(cell),
    }


def ai_mark(cell) -> Optional[Dict[str, str]]:
    """{provider, model} while the notebook assistant's text is in the cell (metadata.dkw.ai_written), else None."""
    dkw = ((cell.get("metadata") or {}).get("dkw") or {}) if hasattr(cell, "get") else {}
    if not isinstance(dkw, dict) or dkw.get("ai_written") is not True:
        return None
    return {"provider": str(dkw.get("provider") or ""), "model": str(dkw.get("model") or "")}


def _clear_ai_mark(cell) -> None:
    md = cell.get("metadata")
    if isinstance(md, dict) and isinstance(md.get("dkw"), dict):
        md["dkw"].pop("ai_written", None)
        md["dkw"].pop("provider", None)
        md["dkw"].pop("model", None)
        if not md["dkw"]:
            md.pop("dkw")


# Every read-modify-write of a notebook file in this process holds this lock (the quick ones whole; a cell run only while
# it reads and while it writes back, never while the kernel works).
_NB_FILE_LOCK = threading.RLock()


def _nb_file_locked(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _NB_FILE_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def execute_single_cell(
    notebook_rel_path: str,
    cell_index: int,
    source_override: Optional[str] = None,
    owner: str = "anonymous",
    sandboxed: bool = False
) -> Dict[str, Any]:
    """
    Executes a single code cell (1-indexed) in the notebook's persistent kernel.
    Saves outputs and updated execution count back to the .ipynb file.

    The file is read again when the run ends and only this cell (found by its id, else by position and text) gets the
    outputs: the whole notebook as read at the start used to be written back, which undid every save, added or deleted
    cell made while the cell ran (Shift+Enter moves on at once). A cell deleted meanwhile gets nothing.
    """
    full_path = get_safe_path(notebook_rel_path)
    if not os.path.exists(full_path):
        raise FileNotFoundError(f"Notebook not found: {notebook_rel_path}")

    with _NB_FILE_LOCK:
        nb = nbformat.read(full_path, as_version=4)
        zero_idx = cell_index - 1
        if zero_idx < 0 or zero_idx >= len(nb.cells):
            raise IndexError(f"Cell index {cell_index} out of range (1..{len(nb.cells)})")

        cell = nb.cells[zero_idx]
        changed = source_override is not None and cell.source != source_override
        if changed:
            cell.source = source_override
        if ai_mark(cell) is not None and cell.cell_type == "code":
            _clear_ai_mark(cell)                # the user runs it: from now on the cell is theirs, also if the run fails to start
            changed = True
        if changed:
            with open(full_path, "w", encoding="utf-8") as f:
                nbformat.write(nb, f)

        # If it's a markdown cell, the edits are saved; nothing runs
        if cell.cell_type != "code":
            return {
                "success": True,
                "status": "ok",
                "cell": _parse_cell_for_ui(cell, cell_index),
                "duration_ms": 0
            }
        cell_id, source = cell.get("id"), cell.source

    session, moved = _session_and_move(notebook_rel_path, owner, sandboxed)
    result = _kernel_moved_result(moved) if moved else session.execute_code(source)
    outputs = _convert_raw_outputs_to_nb_outputs(result["outputs"])

    cell.execution_count = result["execution_count"]
    cell.outputs = outputs
    index_now = cell_index
    with _NB_FILE_LOCK:
        if os.path.exists(full_path):
            nb = nbformat.read(full_path, as_version=4)
            pos = None
            if cell_id:
                pos = next((i for i, c in enumerate(nb.cells) if c.get("id") == cell_id), None)
            elif zero_idx < len(nb.cells) and nb.cells[zero_idx].cell_type == "code" and nb.cells[zero_idx].source == source:
                pos = zero_idx
            if pos is not None:
                nb.cells[pos].execution_count = result["execution_count"]
                nb.cells[pos].outputs = outputs
                _clear_ai_mark(nb.cells[pos])          # once run, the cell is the user's
                with open(full_path, "w", encoding="utf-8") as f:
                    nbformat.write(nb, f)
                index_now = pos + 1

    _clear_ai_mark(cell)
    parsed_cell = _parse_cell_for_ui(cell, index_now)

    return {
        "success": True,
        "status": result["status"],
        "execution_count": result["execution_count"],
        "duration_ms": result["duration_ms"],
        "cell": parsed_cell
    }


def execute_all_cells(notebook_rel_path: str, owner: str = "anonymous", sandboxed: bool = False) -> Dict[str, Any]:
    """
    Sequentially executes all code cells in the notebook, maintaining state in the kernel.
    Persists updated outputs and execution counts to the .ipynb file.
    """
    full_path = get_safe_path(notebook_rel_path)
    if not os.path.exists(full_path):
        raise FileNotFoundError(f"Notebook not found: {notebook_rel_path}")

    nb = nbformat.read(full_path, as_version=4)
    session, moved = _session_and_move(notebook_rel_path, owner, sandboxed)
    if moved:
        # Only tell: running every cell in a kernel that just lost all state would surprise.
        raise KernelMovedError(_kernel_moved_result(moved)["outputs"][0]["evalue"])

    total_start = time.perf_counter()
    executed_count = 0
    errors_encountered = 0

    for idx, cell in enumerate(nb.cells, start=1):
        if cell.cell_type != "code":
            continue

        result = session.execute_code(cell.source)
        cell.execution_count = result["execution_count"]
        cell.outputs = _convert_raw_outputs_to_nb_outputs(result["outputs"])
        _clear_ai_mark(cell)                   # once run, the cell is the user's
        executed_count += 1
        if result["status"] == "error":
            errors_encountered += 1

    with open(full_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)

    total_ms = round((time.perf_counter() - total_start) * 1000, 2)
    parsed_cells = [_parse_cell_for_ui(c, i) for i, c in enumerate(nb.cells, start=1)]

    return {
        "success": True,
        "executed_cells": executed_count,
        "errors": errors_encountered,
        "total_duration_ms": total_ms,
        "cells": parsed_cells
    }


@_nb_file_locked
def ensure_cell_ids(notebook_rel_path: str) -> bool:
    """Gives every cell without one a stored id (an older notebook, format 4.4 or below, has none; the notebook assistant finds
    cells by id). Written back only when something changed. True when it wrote."""
    full_path = get_safe_path(notebook_rel_path)
    # judged on the FILE: for a format 4.5 file without ids nbformat invents ids in memory, so nb.cells always looked complete
    # and nothing was stored (a new notebook from create_blank_notebook had none: Ask AI stayed hidden, hand test N76)
    with open(full_path, "r", encoding="utf-8") as f:
        stored = json.load(f).get("cells") or []
    if all(isinstance(c, dict) and c.get("id") for c in stored):
        return False
    nb = nbformat.read(full_path, as_version=4)
    for c, raw in zip(nb.cells, stored):
        if not (isinstance(raw, dict) and raw.get("id")):
            c["id"] = ""                            # drop the id nbformat made up while reading: a fresh one is stored below
    missing = [c for c in nb.cells if not c.get("id")]
    from nbformat.v4.nbbase import random_cell_id
    taken = {c.get("id") for c in nb.cells if c.get("id")}
    for c in missing:
        new = random_cell_id()
        while new in taken:
            new = random_cell_id()
        c["id"] = new
        taken.add(new)
    nb.nbformat_minor = max(int(nb.get("nbformat_minor") or 0), 5)
    with open(full_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)
    return True


@_nb_file_locked
def save_cell_source(
    notebook_rel_path: str,
    cell_index: int,
    source: str,
    ai: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Updates the source code of a cell without executing it."""
    full_path = get_safe_path(notebook_rel_path)
    if not os.path.exists(full_path):
        raise FileNotFoundError(f"Notebook not found: {notebook_rel_path}")

    nb = nbformat.read(full_path, as_version=4)
    zero_idx = cell_index - 1
    if zero_idx < 0 or zero_idx >= len(nb.cells):
        raise IndexError(f"Cell index {cell_index} out of range")

    nb.cells[zero_idx].source = source
    if ai:          # the notebook assistant's text (the page sends the mark only while the text is still the AI's)
        nb.cells[zero_idx].setdefault("metadata", {})["dkw"] = {"ai_written": True, "provider": str(ai.get("provider") or "")[:100],
                                                              "model": str(ai.get("model") or "")[:100]}
    else:
        _clear_ai_mark(nb.cells[zero_idx])
    with open(full_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)

    return {
        "success": True,
        "cell": _parse_cell_for_ui(nb.cells[zero_idx], cell_index)
    }


@_nb_file_locked
def add_new_cell(
    notebook_rel_path: str,
    after_index: int = 0,
    cell_type: str = "code"
) -> Dict[str, Any]:
    """Inserts a new blank cell after after_index (1-indexed, 0 = prepend)."""
    full_path = get_safe_path(notebook_rel_path)
    if not os.path.exists(full_path):
        raise FileNotFoundError(f"Notebook not found: {notebook_rel_path}")

    nb = nbformat.read(full_path, as_version=4)
    new_c = new_code_cell("") if cell_type == "code" else new_markdown_cell("")

    insert_idx = max(0, min(after_index, len(nb.cells)))
    nb.cells.insert(insert_idx, new_c)

    with open(full_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)

    return {
        "success": True,
        "cells": [_parse_cell_for_ui(c, i) for i, c in enumerate(nb.cells, start=1)],
        "new_cell_index": insert_idx + 1
    }


@_nb_file_locked
def delete_cell(notebook_rel_path: str, cell_index: int) -> Dict[str, Any]:
    """Deletes cell at cell_index (1-indexed)."""
    full_path = get_safe_path(notebook_rel_path)
    if not os.path.exists(full_path):
        raise FileNotFoundError(f"Notebook not found: {notebook_rel_path}")

    nb = nbformat.read(full_path, as_version=4)
    zero_idx = cell_index - 1
    if zero_idx < 0 or zero_idx >= len(nb.cells):
        raise IndexError(f"Cell index {cell_index} out of range")

    del nb.cells[zero_idx]
    with open(full_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)

    return {
        "success": True,
        "cells": [_parse_cell_for_ui(c, i) for i, c in enumerate(nb.cells, start=1)]
    }


@_nb_file_locked
def clear_notebook_outputs(notebook_rel_path: str) -> Dict[str, Any]:
    """Clears all outputs and execution counts from the notebook."""
    full_path = get_safe_path(notebook_rel_path)
    if not os.path.exists(full_path):
        raise FileNotFoundError(f"Notebook not found: {notebook_rel_path}")

    nb = nbformat.read(full_path, as_version=4)
    for c in nb.cells:
        if c.cell_type == "code":
            c.execution_count = None
            c.outputs = []

    with open(full_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)

    return {
        "success": True,
        "cells": [_parse_cell_for_ui(c, i) for i, c in enumerate(nb.cells, start=1)]
    }


def run_notebook_in_sandbox(owner: str, input_path: str, output_path: str, parameters: Dict[str, Any], timeout: int,
                            kid_seed: str) -> None:
    """A scheduled notebook task of a user whose route is the sandbox (web/notebook_access.py): like Papermill, but in a fresh
    sandbox kernel of that user (kid from `kid_seed`, one per run and task). The parameters become a code cell tagged
    `injected-parameters` after the cell tagged `parameters` (or first); code cells run in order; outputs and execution counts
    are written to `output_path`. Raises RuntimeError("Cell <n> failed: ...") at the first error (n counts the notebook's own
    code cells) and TimeoutError past `timeout` seconds in total. The kernel is always shut down."""
    nb = nbformat.read(input_path, as_version=4)
    if parameters:
        from papermill.translators import PythonTranslator
        injected = nbformat.v4.new_code_cell(PythonTranslator.codify(parameters))
        injected.metadata["tags"] = ["injected-parameters"]
        at = next((i + 1 for i, c in enumerate(nb.cells) if "parameters" in (c.get("metadata", {}).get("tags") or [])), 0)
        nb.cells.insert(at, injected)
    try:
        rel = os.path.relpath(os.path.realpath(input_path), os.path.realpath(NOTEBOOKS_DIR))
    except ValueError:
        rel = os.path.basename(input_path)
    session = RemoteKernelSession(rel, owner, kid_seed=kid_seed)
    deadline = time.time() + timeout if timeout else None
    number = 0
    # A cell's timeout is per output message: one that keeps printing would outlive the task. At the deadline the kernel is
    # stopped from here (the worker kills it at once), which also ends the cell that is waiting.
    stopper = threading.Timer(timeout, session.kill) if timeout else None
    if stopper is not None:
        stopper.daemon = True
        stopper.start()
    try:
        for cell in nb.cells:
            if cell.cell_type != "code":
                continue
            own = "injected-parameters" not in (cell.get("metadata", {}).get("tags") or [])
            number += 1 if own else 0
            left = None if deadline is None else deadline - time.time()
            if left is not None and left <= 0:
                raise TimeoutError(f"Timed out after {timeout}s (before cell {number}).")
            result = session.execute_code(cell.source, timeout=int(max(1, min(left if left is not None else 3600, 3600))))
            cell.execution_count = result.get("execution_count")
            cell.outputs = _convert_raw_outputs_to_nb_outputs(result.get("outputs") or [])
            if result.get("status") == "error":
                err = next((o for o in result.get("outputs") or [] if o.get("output_type") == "error"), {})
                if err.get("ename") == "TimeoutError" or (deadline is not None and time.time() >= deadline):
                    raise TimeoutError(f"Timed out after {timeout}s (in cell {number}).")
                where = f"Cell {number}" if own else "The parameters cell"
                raise RuntimeError(f"{where} failed: {err.get('ename', 'Error')}: {err.get('evalue', '')}")
    finally:
        try:
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            with open(output_path, "w", encoding="utf-8") as f:
                nbformat.write(nb, f)
        except Exception as exc:
            logger.warning(f"could not write the output notebook {output_path}: {exc}")
        if stopper is not None:
            stopper.cancel()
        session.shutdown()
