"""/api/metric-views*: list, read, create, change and delete metric views (web/metric_views.py). Separate from that module because
governance imports it for every statement and these routes need web.auth. A metric view someone may not see (a source table they cannot
read) answers 404 everywhere, also for changing it."""
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException

from web import metric_views, semantics
from web.auth import get_current_user

router = APIRouter(tags=["metric views"])


def _http(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except semantics.Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except (semantics.SemanticsError, metric_views.MetricViewError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=404, detail="Metric view not found")


def _may_manage(user: Dict[str, Any], view: Dict[str, Any]) -> bool:
    from web.permissions import can_user_manage_catalog
    return all(can_user_manage_catalog(user, r.split(".")[0]) for r in [view["name"]] + metric_views.tables_of(view))


def _public(user: Dict[str, Any], view: Dict[str, Any]) -> Dict[str, Any]:
    return {**view, "can_edit": _may_manage(user, view)}


def _visible(user: Dict[str, Any], view_id: int) -> Dict[str, Any]:
    v = next((x for x in metric_views.visible_for(user) if x["id"] == view_id), None)
    if v is None:
        raise HTTPException(status_code=404, detail="Metric view not found")
    return v


@router.get("/api/metric-views")
async def list_metric_views(user: Dict[str, Any] = Depends(get_current_user)):
    return {"metric_views": [_public(user, v) for v in metric_views.visible_for(user)]}


@router.get("/api/metric-views/{catalog}/{schema}/{name}")
async def get_metric_view(catalog: str, schema: str, name: str, user: Dict[str, Any] = Depends(get_current_user)):
    ref = f"{catalog}.{schema}.{name}".lower()
    v = next((x for x in metric_views.visible_for(user) if x["name"] == ref), None)
    if v is None:
        raise HTTPException(status_code=404, detail="Metric view not found")
    return _public(user, v)


@router.post("/api/metric-views")
async def create_metric_view(payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(get_current_user)):
    return _public(user, _http(metric_views.save, user, semantics._engine(), payload))


@router.put("/api/metric-views/{view_id}")
async def update_metric_view(view_id: int, payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(get_current_user)):
    _visible(user, view_id)
    return _public(user, _http(metric_views.save, user, semantics._engine(), payload, view_id))


@router.delete("/api/metric-views/{view_id}")
async def delete_metric_view(view_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    _visible(user, view_id)
    _http(metric_views.delete, user, view_id)
    return {"deleted": True}
