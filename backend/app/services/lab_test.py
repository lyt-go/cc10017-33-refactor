"""室内试验领域服务。

正常动作（开始试验、提交报告）的既有输入输出保持不变；「申请重做」改为
经重做受理域幂等受理，并把受理回执随动作响应返回，「开始试验」凭回执中的
实际设备结果判断下次启动资格。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.redo_acceptance import redo_manager

# 试验记录上固化最近一轮受理结论的注解字段（不改变原有字段与状态语义）
RECEIPT_FIELDS = (
    "重做编号",
    "实际设备编号",
    "实际设备名称",
    "重做受理状态",
    "是否生效",
    "下次启动资格",
    "受理时间",
    "失效原因",
)


def _sync_entry(entry: dict[str, Any], receipt: dict[str, Any]) -> None:
    """把受理回执的实际设备结果与启动资格固化到试验记录，供重放后查询。"""
    entry["重做编号"] = receipt.get("重做编号")
    entry["实际设备编号"] = receipt.get("设备编号")
    entry["实际设备名称"] = receipt.get("设备名称")
    entry["重做受理状态"] = receipt.get("受理状态")
    entry["是否生效"] = receipt.get("是否生效")
    entry["下次启动资格"] = receipt.get("下次启动资格")
    entry["受理时间"] = receipt.get("受理时间")
    entry["失效原因"] = receipt.get("失效原因")


class LabTestService(BaseModuleService):
    MODULE = "lab_test"
    ENTITY = "试验记录"
    LIST_FIELDS = ["试验编号", "样品编号", "试验项目", "试验方法", "试验结果", "试验人", "试验日期", "备注说明"]
    REQUIRED_FIELDS = ["试验编号", "样品编号", "试验项目"]
    STATUS_ORDER = ["待试验", "试验中", "已报告", "需重做"]
    ACTION_RULES = {"开始试验": "试验中", "提交报告": "已报告", "申请重做": "需重做"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "申请重做":
            return self._request_redo(entry_id)
        if action == "开始试验":
            return self._start_test(entry_id)
        return super().run_action(entry_id, action)

    def _request_redo(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        current = redo_manager.current_for_test(str(entry.get("试验编号") or ""))
        # 中断重放（含收件请求丢失重试）：无论本轮是否仍生效，都取回同一轮
        # 受理，不产生第二条重做申请；失效时说明哪笔重做要重新办理。
        if current is not None:
            _sync_entry(entry, current)
            if current.get("是否生效"):
                message = "重做申请已受理（重放回执），以回执实际设备为准"
            elif current.get("受理状态") == "已驳回":
                message = (
                    f"重做{current['重做编号']}办理时无准用设备，"
                    "请在仪器恢复准用后凭该回执重新办理"
                )
            else:
                message = (
                    f"实际设备{current.get('设备编号') or '（未绑定）'}"
                    f"{current.get('失效原因') or '已停用'}，"
                    f"重做{current['重做编号']}需重新办理后方可开始试验"
                )
            return self._with_receipt(entry, current), message

        # 首次申请：先走既有的状态流转，保持「需重做/pending/abnormal」既有行为。
        entry, base_message = super().run_action(entry_id, "申请重做")
        receipt = redo_manager.accept(entry)
        _sync_entry(entry, receipt)
        if receipt.get("受理状态") == "已驳回":
            message = (
                f"重做申请已登记为{receipt['重做编号']}，但办理时无准用设备，"
                "请在仪器恢复准用后凭该回执重新办理"
            )
        else:
            message = (
                f"{base_message}，受理回执{receipt['重做编号']}已绑定实际设备"
                f"{receipt['设备编号']}（{receipt['设备名称']}）"
            )
        return self._with_receipt(entry, receipt), message

    def _start_test(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 已进入重做流程的记录：接班人凭受理回执的实际设备结果启动。
        current = redo_manager.current_for_test(str(entry.get("试验编号") or ""))
        if current is not None:
            _sync_entry(entry, current)
            if not current.get("下次启动资格"):
                reason = current.get("失效原因") or "设备已停用"
                message = (
                    f"实际设备{current.get('设备编号') or '（未绑定）'}{reason}，"
                    f"重做{current.get('重做编号')}需重新办理后方可开始试验"
                )
                return entry, message
            entry, base_message = super().run_action(entry_id, "开始试验")
            message = (
                f"{base_message}，使用重做回执{current['重做编号']}绑定的实际设备"
                f"{current['设备编号']}（{current['设备名称']}）"
            )
            return self._with_receipt(entry, current), message

        # 未涉及重做流程的普通试验：既有行为完全不变。
        return super().run_action(entry_id, "开始试验")

    @staticmethod
    def _with_receipt(entry: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
        """动作响应附加完整受理回执；存储记录本身仍只保留扁平注解字段。"""
        response = dict(entry)
        response["重做受理回执"] = dict(receipt)
        return response
