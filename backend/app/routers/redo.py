"""重做受理回执接口：核对在途设备处置、中断重放查询与失效后重新办理。

该路由注册在通用资源路由之前，固定路径不会被 /api/{module} 动态路由抢占。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.schemas import ActionResult, PageResult
from app.services.lab_test import _sync_entry
from app.services.redo_acceptance import (
    NOT_FOUND,
    NO_EQUIPMENT,
    REPLAYED,
    STILL_EFFECTIVE,
    redo_manager,
)
from app.store import store

router = APIRouter(prefix="/api/redo-acceptance", tags=["重做受理"])


@router.get("", response_model=PageResult[dict])
def list_acceptances(
    test_no: str | None = Query(default=None, description="按原试验编号过滤"),
    effective: bool | None = Query(default=None, description="按是否生效过滤"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    """列出重做受理回执，可核对每轮受理绑定的在途设备及其处置状态。"""
    items = redo_manager.list_acceptances(test_no=test_no, effective=effective)
    total = len(items)
    start = (page - 1) * size
    return PageResult(items=items[start:start + size], total=total, page=page, size=size)


@router.get("/{redo_no}", response_model=dict)
def get_acceptance(redo_no: str) -> dict[str, Any]:
    """中断重放后取回本轮受理：实际设备、受理/失效时点与下次启动资格。"""
    receipt = redo_manager.get(redo_no)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"重做受理回执 {redo_no} 不存在")
    return receipt


@router.post("/{redo_no}/rehandle", response_model=ActionResult)
def rehandle_acceptance(redo_no: str) -> ActionResult:
    """设备停用导致受理失效后，凭原回执重新办理，开启新一轮生效受理。"""
    receipt, code = redo_manager.rehandle(redo_no)
    if code == NOT_FOUND:
        raise HTTPException(status_code=404, detail=f"重做受理回执 {redo_no} 不存在")
    if code == NO_EQUIPMENT:
        return ActionResult(
            ok=False,
            message=f"重做{redo_no}重新办理失败：当前无准用设备，请在仪器恢复准用后再办",
        )
    if code == STILL_EFFECTIVE:
        return ActionResult(
            ok=True,
            message=f"重做{redo_no}仍生效，无需重新办理",
            entry=receipt,
        )

    # 新建或重放后继轮次：把实际设备结果回写试验记录，保证重放后仍可查。
    lab_entry = store.find("lab_test", int(receipt.get("试验记录id", 0)))
    if lab_entry is not None:
        _sync_entry(lab_entry, receipt)
    if code == REPLAYED:
        message = f"重做{redo_no}的重新办理已存在，取回后继回执{receipt['重做编号']}"
    else:
        message = (
            f"重做{redo_no}已重新办理，新回执{receipt['重做编号']}绑定实际设备"
            f"{receipt['设备编号']}（{receipt['设备名称']}），可发起开始试验"
        )
    return ActionResult(ok=True, message=message, entry=receipt)
