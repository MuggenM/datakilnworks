"""
Volume files for sandboxed notebook kernels: `dbutils.fs` and `spark.read.<format>('/Volumes/...')` in sandbox/shim.py
(design docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md section 5).

The sandbox has no warehouse. These routes take a `/Volumes/<catalog>/<schema>/<volume>/<path>` path and apply exactly the rules
of the studio's own volume routes (app._volume_for: registered volume, catalog READ to look, WRITE to change, an unreadable
catalog's volume is 404; delete is for admins and power users) and its file helpers (web/volumes.py: O_NOFOLLOW at every step,
no hidden names, no `..`, uploads through a hidden temp file and a rename):

    GET    /api/sandbox/files/list?path=              [{name, is_dir, size, modified}]
    GET    /api/sandbox/files/read?path=&limit=       the bytes (limit = at most that many; over SANDBOX_FILE_MAX_MB = 413)
    PUT    /api/sandbox/files/write?path=&overwrite=  body = the bytes; 409 existing, 413 over VOLUME_UPLOAD_MAX_MB
    DELETE /api/sandbox/files/delete?path=&recurse=&check_only=
                                                      a folder needs recurse=true (400 otherwise); check_only=true deletes
                                                      nothing and answers whether a delete would be allowed (mv checks first)
"""

import asyncio
import io
import os
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

router = APIRouter(prefix="/api/sandbox/files", tags=["sandbox"])


def max_read_bytes() -> int:
    try:
        return max(1, int(os.getenv("SANDBOX_FILE_MAX_MB", "512"))) * 1024 * 1024
    except ValueError:
        return 512 * 1024 * 1024


def _split(path: str, need_file: bool) -> Tuple[str, str, str, List[str]]:
    """(catalog, schema, volume, [parts]) of a /Volumes path; parts validated by volumes.split_path."""
    from web import volumes
    p = (path or "").strip()
    if p.startswith("dbfs:"):
        p = p[len("dbfs:"):]
    if not p.startswith("/Volumes/"):
        raise HTTPException(status_code=400, detail="Only /Volumes/<catalog>/<schema>/<volume>/... paths are available in the notebook sandbox.")
    bits = [b for b in p[len("/Volumes/"):].split("/") if b != ""]
    if len(bits) < 3:
        raise HTTPException(status_code=400, detail="Name the volume: /Volumes/<catalog>/<schema>/<volume>/...")
    try:
        parts = volumes.split_path("/".join(bits[3:]))
    except volumes.VolumePathError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if need_file and not parts:
        raise HTTPException(status_code=400, detail="Name a file inside the volume.")
    return bits[0], bits[1], bits[2], parts


def _volume(user: Dict[str, Any], path: str, action: str, need_file: bool):
    from web import app as app_module
    cat, sch, vol, parts = _split(path, need_file)
    rec = app_module._volume_for(user, cat, sch, vol, action)
    return rec, parts


def _list(rec, parts) -> List[Dict[str, Any]]:
    from web import volumes
    items = volumes.list_volume_files(rec["catalog"], rec["schema"], rec["name"], "/".join(parts))
    return [{"name": i["name"], "is_dir": i["is_directory"], "size": i["size_bytes"], "modified": i["modified_at"],
             "path": i["posix_path"]} for i in items]


def _read(rec, parts, limit: Optional[int]) -> bytes:
    from web import volumes
    cap = max_read_bytes()
    root = volumes.open_volume_dir(rec["catalog"], rec["schema"], rec["name"], [])
    try:
        opened = volumes.open_regular_file(root, "/".join(parts))
    finally:
        os.close(root)
    try:
        want = opened.stat.st_size if limit is None else min(int(limit), opened.stat.st_size)
        if want > cap:
            raise HTTPException(status_code=413, detail=f"The file is too large to read into a notebook (over {cap // (1024 * 1024)} MB): "
                                                        "load it into a table with an ingestion pipeline or SQL instead.")
        buf = io.BytesIO()
        while buf.tell() < want:
            chunk = os.read(opened.fd, min(1024 * 1024, want - buf.tell()))
            if not chunk:
                break
            buf.write(chunk)
        return buf.getvalue()
    finally:
        opened.close()


def _errors(exc: Exception):
    from web import volumes
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, volumes.VolumeFileExists):
        raise HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, volumes.VolumeFileTooLarge):
        raise HTTPException(status_code=413, detail=str(exc))
    if isinstance(exc, volumes.VolumePathError):
        raise HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, FileNotFoundError):
        raise HTTPException(status_code=404, detail="No such file or folder in the volume.")
    if isinstance(exc, NotADirectoryError):
        raise HTTPException(status_code=400, detail="A part of the path is not a folder.")
    if isinstance(exc, OSError):
        raise HTTPException(status_code=400, detail="The path cannot be used (symbolic links are not followed).")
    raise exc


def _user(request: Request) -> Dict[str, Any]:
    from web.sandbox_gateway import _user_from_request
    return _user_from_request(request)


@router.get("/list")
async def sandbox_files_list(request: Request, path: str):
    user = _user(request)
    rec, parts = _volume(user, path, "READ", need_file=False)
    try:
        return await asyncio.to_thread(_list, rec, parts)
    except Exception as exc:
        _errors(exc)


@router.get("/read")
async def sandbox_files_read(request: Request, path: str, limit: Optional[int] = None):
    user = _user(request)
    rec, parts = _volume(user, path, "READ", need_file=True)
    try:
        data = await asyncio.to_thread(_read, rec, parts, limit)
    except Exception as exc:
        _errors(exc)
    return Response(content=data, media_type="application/octet-stream")


@router.put("/write")
async def sandbox_files_write(request: Request, path: str, overwrite: bool = False):
    from web import volumes
    user = _user(request)
    rec, parts = _volume(user, path, "WRITE", need_file=True)
    limit = volumes.max_upload_bytes()
    chunks, size = [], 0
    async for chunk in request.stream():                 # read to the end even when too large: an early answer resets the kernel's upload
        size += len(chunk)
        if size <= limit:
            chunks.append(chunk)
        else:
            chunks = []
    if size > limit:
        raise HTTPException(status_code=413, detail=f"The file is larger than the upload limit of {limit // (1024 * 1024)} MB.")
    try:
        res = await asyncio.to_thread(volumes.upload_file_to_volume, rec["catalog"], rec["schema"], rec["name"], parts[-1],
                                      b"".join(chunks), "/".join(parts[:-1]), None, overwrite)
    except Exception as exc:
        _errors(exc)
    return {"size": res["size_bytes"], "path": res["posix_path"], "replaced": res["replaced"]}


@router.delete("/delete")
async def sandbox_files_delete(request: Request, path: str, recurse: bool = False, check_only: bool = False):
    from web import volumes
    user = _user(request)
    if user.get("role") not in ("admin", "power_user"):
        raise HTTPException(status_code=403, detail="Only admins and power users can delete files from volumes.")
    rec, parts = _volume(user, path, "WRITE", need_file=True)
    rel = "/".join(parts)
    try:
        kind = await asyncio.to_thread(volumes.volume_entry_kind, rec["catalog"], rec["schema"], rec["name"], rel)
        if kind is None:
            raise HTTPException(status_code=404, detail="No such file or folder in the volume.")
        if kind == "dir" and not recurse:
            raise HTTPException(status_code=400, detail=f"{path} is a folder: use recurse=True to delete it with everything in it.")
        if check_only:
            return {"success": True, "kind": kind}
        ok = await asyncio.to_thread(volumes.delete_file_from_volume, rec["catalog"], rec["schema"], rec["name"], rel, recurse)
    except IsADirectoryError:
        raise HTTPException(status_code=400, detail=f"{path} is a folder: use recurse=True to delete it with everything in it.")
    except Exception as exc:
        _errors(exc)
    if not ok:
        raise HTTPException(status_code=404, detail="No such file or folder in the volume.")
    return {"success": True}
