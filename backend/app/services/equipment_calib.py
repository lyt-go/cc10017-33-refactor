"""仪器标定领域服务。

「确认标定」「标记过期」保持基类既有行为；「停用设备」在既有状态流转之外，
把绑定该设备且仍生效的重做受理轮次同步置为失效，并把实际设备结果与下次
启动资格回写到对应室内试验记录，避免设备准用与重做资格冲突。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.lab_test import _sync_entry
from app.services.redo_acceptance import redo_manager
from app.store import store


class EquipmentCalibService(BaseModuleService):
    MODULE = "equipment_calib"
    ENTITY = "标定记录"
    LIST_FIELDS = ["仪器名称", "仪器编号", "标定日期", "标定结果", "有效期至", "标定人", "标定机构", "备注说明"]
    REQUIRED_FIELDS = ["仪器名称", "仪器编号", "标定日期"]
    STATUS_ORDER = ["待标定", "已标定", "已过期", "不合格"]
    ACTION_RULES = {"确认标定": "已标定", "标记过期": "已过期", "停用设备": "不合格"}
    NEGATIVE_ACTIONS = ["停用设备"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is None or action != "停用设备":
            return entry, message

        reason = "已停用"
        affected = redo_manager.invalidate_for_equipment(entry_id, reason)
        for receipt in affected:
            lab_entry = store.find("lab_test", int(receipt.get("试验记录id", 0)))
            if lab_entry is not None:
                _sync_entry(lab_entry, receipt)

        if affected:
            redo_nos = "、".join(item["重做编号"] for item in affected)
            message = f"{message}，在途重做受理{redo_nos}绑定本设备，已置为失效并需重新办理"
        return entry, message
