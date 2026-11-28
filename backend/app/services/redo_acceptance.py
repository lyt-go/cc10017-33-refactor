"""重做受理领域：室内试验重做申请的受理回执、在途设备绑定与中断重放。

设计要点：
- 每笔重做申请按「原试验编号」幂等受理：实验室重试丢失的收件请求时，
  返回同一轮回执，不会出现第二条重做申请。
- 同一次受理仅绑定一台「办理时」准用的仪器，回执固化设备快照与受理时点。
- 设备被停用后，绑定该设备且仍生效的受理轮次同步失效，并在试验记录上
  标注下次启动资格；接班人凭回执中的实际设备结果发起下一次开始试验。
- 失效/驳回的轮次保留可查，只能通过「重新办理」开启新一轮，旧轮次记录
  新轮回执编号，任何时刻同一原试验编号至多一轮生效。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.store import store

ACCEPTED = "已受理"
INVALID = "已失效"
REJECTED = "已驳回"

# rehandle 结果码
CREATED = "created"
REPLAYED = "replayed"
STILL_EFFECTIVE = "still_effective"
NOT_FOUND = "not_found"
NO_EQUIPMENT = "no_equipment"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RedoManager:
    """内存重做受理仓库；真实项目中替换为数据库事务表。"""

    def __init__(self) -> None:
        self._acceptances: dict[str, dict[str, Any]] = {}
        # 原试验编号 -> 当前轮次重做编号（同一试验至多一轮当前受理）
        self._test_index: dict[str, str] = {}
        self._seq = 0

    def reset(self) -> None:
        """测试隔离用：清空全部受理记录。"""
        self._acceptances.clear()
        self._test_index.clear()
        self._seq = 0

    def _new_key(self) -> str:
        self._seq += 1
        return f"RR-{self._seq:04d}"

    # ---------- 查询 ----------

    def list_acceptances(
        self,
        *,
        test_no: str | None = None,
        effective: bool | None = None,
    ) -> list[dict[str, Any]]:
        rows = list(self._acceptances.values())
        if test_no:
            rows = [row for row in rows if row.get("原试验编号") == test_no]
        if effective is not None:
            rows = [row for row in rows if row.get("是否生效") is effective]
        return rows

    def get(self, redo_no: str) -> dict[str, Any] | None:
        return self._acceptances.get(redo_no)

    def current_for_test(self, test_no: str) -> dict[str, Any] | None:
        key = self._test_index.get(test_no)
        return self._acceptances.get(key) if key else None

    # ---------- 设备处置 ----------

    def pick_usable_equipment(self) -> dict[str, Any] | None:
        """返回办理时点准用的仪器：已标定且在有效期内，取编号最小的一台。"""
        today = _now().date().isoformat()
        usable = [
            row for row in store.rows("equipment_calib")
            if row.get("status") == "已标定"
            and str(row.get("有效期至") or "").strip() >= today
        ]
        if not usable:
            return None
        return min(usable, key=lambda row: int(row.get("id", 0)))

    def invalidate_for_equipment(
        self, equipment_id: int, reason: str
    ) -> list[dict[str, Any]]:
        """设备停用：失效所有绑定该设备且仍生效的受理轮次。"""
        affected: list[dict[str, Any]] = []
        for receipt in self._acceptances.values():
            if receipt.get("设备id") == equipment_id and receipt.get("是否生效"):
                now = _now()
                receipt["受理状态"] = INVALID
                receipt["是否生效"] = False
                receipt["下次启动资格"] = False
                receipt["失效时间"] = now.isoformat()
                receipt["失效时间戳"] = now.timestamp()
                receipt["失效原因"] = reason
                affected.append(receipt)
        return affected

    # ---------- 受理 ----------

    def accept(self, test_entry: dict[str, Any]) -> dict[str, Any]:
        """受理一次重做申请；同一原试验编号的重复请求返回当前轮次。"""
        test_no = str(test_entry.get("试验编号") or "")
        existing = self.current_for_test(test_no)
        if existing is not None:
            return existing

        rounds = [
            row for row in self._acceptances.values()
            if row.get("原试验编号") == test_no
        ]
        key = self._new_key()
        now = _now()
        equipment = self.pick_usable_equipment()
        receipt: dict[str, Any] = {
            "重做编号": key,
            "原试验编号": test_no,
            "试验记录id": int(test_entry.get("id", 0)),
            "轮次": len(rounds) + 1,
            "受理时间": now.isoformat(),
            "受理时间戳": now.timestamp(),
            "受理状态": ACCEPTED,
            "是否生效": False,
            "下次启动资格": False,
            "设备id": None,
            "设备编号": "",
            "设备名称": "",
            "受理时设备状态": "",
            "设备有效期至": "",
            "失效时间": None,
            "失效时间戳": None,
            "失效原因": None,
            "重办理编号": None,
        }
        if equipment is None:
            # 无准用设备：记录驳回轮次而非生效审查，重试仍取回同一笔。
            receipt["受理状态"] = REJECTED
            receipt["失效原因"] = "办理时无准用设备"
        else:
            receipt["是否生效"] = True
            receipt["下次启动资格"] = True
            receipt["设备id"] = int(equipment.get("id", 0))
            receipt["设备编号"] = str(equipment.get("仪器编号") or "")
            receipt["设备名称"] = str(equipment.get("仪器名称") or "")
            receipt["受理时设备状态"] = str(equipment.get("status") or "")
            receipt["设备有效期至"] = str(equipment.get("有效期至") or "")
        self._acceptances[key] = receipt
        self._test_index[test_no] = key
        return receipt

    def rehandle(self, redo_no: str) -> tuple[dict[str, Any] | None, str]:
        """对失效/驳回轮次重新办理，开启新一轮；重复调用取回既有后继轮次。"""
        old = self._acceptances.get(redo_no)
        if old is None:
            return None, NOT_FOUND
        if old.get("是否生效"):
            return old, STILL_EFFECTIVE
        successor_key = old.get("重办理编号")
        if successor_key:
            return self._acceptances[successor_key], REPLAYED

        test_no = str(old.get("原试验编号") or "")
        test_entry = next(
            (row for row in store.rows("lab_test")
             if str(row.get("试验编号") or "") == test_no),
            None,
        )
        equipment = self.pick_usable_equipment()
        if equipment is None:
            return None, NO_EQUIPMENT

        now = _now()
        new_key = self._new_key()
        receipt: dict[str, Any] = {
            "重做编号": new_key,
            "原试验编号": test_no,
            "试验记录id": int(test_entry.get("id", 0)) if test_entry else old.get("试验记录id"),
            "轮次": int(old.get("轮次", 1)) + 1,
            "受理时间": now.isoformat(),
            "受理时间戳": now.timestamp(),
            "受理状态": ACCEPTED,
            "是否生效": True,
            "下次启动资格": True,
            "设备id": int(equipment.get("id", 0)),
            "设备编号": str(equipment.get("仪器编号") or ""),
            "设备名称": str(equipment.get("仪器名称") or ""),
            "受理时设备状态": str(equipment.get("status") or ""),
            "设备有效期至": str(equipment.get("有效期至") or ""),
            "失效时间": None,
            "失效时间戳": None,
            "失效原因": None,
            "重办理编号": None,
        }
        self._acceptances[new_key] = receipt
        old["重办理编号"] = new_key
        self._test_index[test_no] = new_key
        return receipt, CREATED


redo_manager = RedoManager()
