"""仪器标定处置与试验重做受理逻辑测试。

覆盖：
- 正常标定/试验动作及旧试验编号查询的既有行为保持不变；
- 重做受理幂等：丢失收件请求重试取回同一轮，不产生第二条申请；
- 一次受理仅绑定一台办理时有效的设备，不存在两份互斥生效审查；
- 停用与重做申请并发时，在途受理按实际处置失效并回写启动资格；
- 中断重放后仍可查实际设备、时点与下次启动资格；
- G01 场景：确认标定后重做申请应答丢失，停用后凭原试验编号重试并尝试开始试验。
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.seed import SEED_ROWS
from app.services.redo_acceptance import redo_manager
from app.store import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolated_store():
    """每个用例恢复种子数据并清空重做受理，保证用例间完全隔离。"""
    snapshot = {name: [dict(row) for row in rows] for name, rows in store._tables.items()}
    seed = {name: [copy.deepcopy(row) for row in rows] for name, rows in SEED_ROWS.items()}
    store._tables = seed
    redo_manager.reset()
    yield
    store._tables = snapshot
    redo_manager.reset()


def _find_equipment(equip_no: str) -> dict:
    return next(
        row for row in store.rows("equipment_calib") if row.get("仪器编号") == equip_no
    )


def _create_lab_test(test_no: str) -> int:
    response = client.post("/api/lab_test", json={
        "values": {
            "试验编号": test_no,
            "样品编号": "TY-A1-01",
            "试验项目": "固结试验",
            "试验方法": "GB/T 50123",
        }
    })
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    return data["entry"]["id"]


class TestLegacyBehaviorUnchanged:
    """正常标定、试验动作与原编号查询的既有行为保持不变。"""

    def test_confirm_calibration_keeps_base_behavior(self):
        g01 = _find_equipment("G01")
        response = client.post(f"/api/equipment_calib/{g01['id']}/actions",
                               json={"action": "确认标定"})
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["message"] == "标定记录已确认标定"
        assert data["entry"]["status"] == "已标定"
        assert data["entry"]["abnormal"] is False

    def test_normal_start_and_report_without_redo_unchanged(self):
        entry_id = _create_lab_test("SY-LEGACY-01")
        start = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "开始试验"})
        assert start.json()["ok"] is True
        assert start.json()["message"] == "试验记录已开始试验"
        assert start.json()["entry"]["status"] == "试验中"
        assert "重做受理回执" not in start.json()["entry"]

        report = client.post(f"/api/lab_test/{entry_id}/actions",
                             json={"action": "提交报告"})
        assert report.json()["entry"]["status"] == "已报告"

    def test_old_reported_test_still_queryable_by_original_number(self):
        response = client.get("/api/lab_test", params={"试验编号": "SY-A1-01"})
        assert response.status_code == 200
        items = response.json()["items"]
        assert len(items) == 1
        row = items[0]
        assert row["试验编号"] == "SY-A1-01"
        assert row["status"] == "已报告"
        assert "含水率" in row["试验结果"]

    def test_original_action_request_payload_shape_unchanged(self):
        entry_id = _create_lab_test("SY-LEGACY-02")
        response = client.post(f"/api/lab_test/{entry_id}/actions",
                               json={"action": "开始试验"})
        assert set(response.json().keys()) == {"ok", "message", "entry"}


class TestRedoAcceptanceHappyPath:
    """准用设备存在时的正常重做受理链路。"""

    def test_redo_binds_single_effective_equipment_and_returns_receipt(self):
        # 停用另一台准用设备，保证办理时只有 G01 有效，绑定结果确定。
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-01")

        resp = client.post(f"/api/lab_test/{entry_id}/actions",
                           json={"action": "申请重做"})
        data = resp.json()
        assert data["ok"] is True
        assert data["entry"]["status"] == "需重做"
        receipt = data["entry"]["重做受理回执"]
        assert receipt["设备编号"] == "G01"
        assert receipt["受理状态"] == "已受理"
        assert receipt["是否生效"] is True
        assert receipt["下次启动资格"] is True
        assert receipt["轮次"] == 1
        # 同一次受理仅绑定一台设备，不存在第二份生效审查。
        assert redo_manager.list_acceptances(effective=True).__len__() == 1

    def test_replay_returns_same_round_no_second_application(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-02")

        first = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "申请重做"}).json()
        # 模拟实验室重试丢失的收件请求：原试验编号、原动作、原输入不变。
        second = client.post(f"/api/lab_test/{entry_id}/actions",
                             json={"action": "申请重做"}).json()
        third = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "申请重做"}).json()

        assert first["entry"]["重做受理回执"]["重做编号"] == \
            second["entry"]["重做受理回执"]["重做编号"] == \
            third["entry"]["重做受理回执"]["重做编号"]
        all_rows = redo_manager.list_acceptances(test_no="SY-REDO-02")
        assert len(all_rows) == 1
        assert "重放回执" in second["message"]

    def test_receipt_list_and_detail_show_in_flight_equipment(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-03")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        listing = client.get("/api/redo-acceptance",
                             params={"test_no": "SY-REDO-03"}).json()
        assert listing["total"] == 1
        assert listing["items"][0]["设备编号"] == "G01"

        detail = client.get(f"/api/redo-acceptance/{redo_no}")
        assert detail.status_code == 200
        assert detail.json()["原试验编号"] == "SY-REDO-03"

    def test_start_test_uses_receipt_actual_equipment(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-04")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        start = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "开始试验"}).json()
        assert start["ok"] is True
        assert start["entry"]["status"] == "试验中"
        assert start["entry"]["重做受理回执"]["重做编号"] == redo_no
        assert "G01" in start["message"]

    def test_interrupted_acceptance_still_queryable_after_replay(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-05")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        # 受理中断后重放：记录与回执都仍可查实际设备及启动资格。
        replayed = client.post(f"/api/lab_test/{entry_id}/actions",
                               json={"action": "申请重做"}).json()
        assert replayed["entry"]["实际设备编号"] == "G01"
        assert replayed["entry"]["下次启动资格"] is True

        stored = client.get(f"/api/lab_test/{entry_id}").json()
        assert stored["重做编号"] == redo_no
        assert stored["实际设备编号"] == "G01"
        assert stored["下次启动资格"] is True
        assert stored["受理时间"] == applied["entry"]["重做受理回执"]["受理时间"]


class TestEquipmentStopInvalidatesAcceptance:
    """停用设备与重做受理并发时的在途设备处置。"""

    def test_stop_equipment_invalidates_bound_effective_acceptance(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-06")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        g01 = _find_equipment("G01")
        stop = client.post(f"/api/equipment_calib/{g01['id']}/actions",
                           json={"action": "停用设备"}).json()
        assert redo_no in stop["message"]
        assert stop["entry"]["status"] == "不合格"

        receipt = client.get(f"/api/redo-acceptance/{redo_no}").json()
        assert receipt["是否生效"] is False
        assert receipt["下次启动资格"] is False
        assert receipt["受理状态"] == "已失效"
        assert receipt["失效时间"] is not None
        assert receipt["失效时间戳"] > receipt["受理时间戳"]

        stored = client.get(f"/api/lab_test/{entry_id}").json()
        assert stored["下次启动资格"] is False
        assert stored["重做受理状态"] == "已失效"

    def test_start_test_blocked_and_names_redo_to_rehandle(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-07")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        g01 = _find_equipment("G01")
        client.post(f"/api/equipment_calib/{g01['id']}/actions",
                    json={"action": "停用设备"})

        start = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "开始试验"}).json()
        assert start["ok"] is True
        assert start["entry"]["status"] == "需重做"
        assert redo_no in start["message"]
        assert "重新办理" in start["message"]

    def test_replay_after_stop_returns_same_invalid_round_no_second_application(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-08")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        g01 = _find_equipment("G01")
        client.post(f"/api/equipment_calib/{g01['id']}/actions",
                    json={"action": "停用设备"})

        # 中断重放：用原试验编号重试只取回同一轮失效受理，绝不出现第二条申请。
        replay = client.post(f"/api/lab_test/{entry_id}/actions",
                             json={"action": "申请重做"}).json()
        assert replay["entry"]["重做受理回执"]["重做编号"] == redo_no
        assert replay["entry"]["重做受理回执"]["是否生效"] is False
        assert "重新办理" in replay["message"]
        rows = redo_manager.list_acceptances(test_no="SY-REDO-08")
        assert len(rows) == 1
        assert rows[0]["重做编号"] == redo_no

    def test_stop_does_not_touch_acceptance_bound_to_other_equipment(self):
        # 两台准用设备：受理绑定编号更小的 EQUI-SZ-001，停用 G01 不影响它。
        entry_id = _create_lab_test("SY-REDO-09")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        assert applied["entry"]["重做受理回执"]["设备编号"] == "EQUI-SZ-001"
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        g01 = _find_equipment("G01")
        stop = client.post(f"/api/equipment_calib/{g01['id']}/actions",
                           json={"action": "停用设备"}).json()
        assert redo_no not in stop["message"]

        receipt = client.get(f"/api/redo-acceptance/{redo_no}").json()
        assert receipt["是否生效"] is True

    def test_rehandle_opens_new_round_and_restarts_test(self):
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-10")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        old_no = applied["entry"]["重做受理回执"]["重做编号"]

        g01 = _find_equipment("G01")
        client.post(f"/api/equipment_calib/{g01['id']}/actions",
                    json={"action": "停用设备"})
        # 恢复 G01 准用后重新办理。
        client.post(f"/api/equipment_calib/{g01['id']}/actions",
                    json={"action": "确认标定"})

        rehandle = client.post(f"/api/redo-acceptance/{old_no}/rehandle").json()
        assert rehandle["ok"] is True
        new_no = rehandle["entry"]["重做编号"]
        assert new_no != old_no
        assert rehandle["entry"]["轮次"] == 2
        assert rehandle["entry"]["设备编号"] == "G01"

        old = client.get(f"/api/redo-acceptance/{old_no}").json()
        assert old["重办理编号"] == new_no

        # 重复重新办理取回既有后继轮次，不再新增。
        again = client.post(f"/api/redo-acceptance/{old_no}/rehandle").json()
        assert again["entry"]["重做编号"] == new_no
        assert len(redo_manager.list_acceptances(test_no="SY-REDO-10")) == 2

        start = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "开始试验"}).json()
        assert start["entry"]["status"] == "试验中"
        assert start["entry"]["重做受理回执"]["重做编号"] == new_no

    def test_rehandle_rejected_while_still_effective(self):
        entry_id = _create_lab_test("SY-REDO-11")
        applied = client.post(f"/api/lab_test/{entry_id}/actions",
                              json={"action": "申请重做"}).json()
        redo_no = applied["entry"]["重做受理回执"]["重做编号"]

        resp = client.post(f"/api/redo-acceptance/{redo_no}/rehandle").json()
        assert resp["ok"] is True
        assert "仍生效" in resp["message"]
        assert len(redo_manager.list_acceptances()) == 1


class TestNoUsableEquipment:
    """办理时无准用设备的驳回链路。"""

    def test_redo_rejected_when_no_equipment_usable(self):
        for equip in store.rows("equipment_calib"):
            if equip["status"] == "已标定":
                client.post(f"/api/equipment_calib/{equip['id']}/actions",
                            json={"action": "停用设备"})
        entry_id = _create_lab_test("SY-REDO-12")

        resp = client.post(f"/api/lab_test/{entry_id}/actions",
                           json={"action": "申请重做"}).json()
        assert resp["entry"]["status"] == "需重做"
        receipt = resp["entry"]["重做受理回执"]
        assert receipt["受理状态"] == "已驳回"
        assert receipt["是否生效"] is False
        assert receipt["设备编号"] == ""
        assert "重新办理" in resp["message"]

        # 重试取回同一笔驳回记录，不新增轮次。
        replay = client.post(f"/api/lab_test/{entry_id}/actions",
                             json={"action": "申请重做"}).json()
        assert replay["entry"]["重做受理回执"]["重做编号"] == receipt["重做编号"]
        assert len(redo_manager.list_acceptances(test_no="SY-REDO-12")) == 1

        start = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "开始试验"}).json()
        assert start["entry"]["status"] == "需重做"
        assert "重新办理" in start["message"]


class TestG01RaceScenario:
    """G01：确认标定已返回，重做申请应答丢失，另一班停用后凭原编号重试。"""

    def test_dropped_redo_response_then_equipment_stop_and_replay(self):
        # 1) G01 确认标定已返回（种子数据即已标定，再确认一次走既有动作）。
        g01 = _find_equipment("G01")
        confirm = client.post(f"/api/equipment_calib/{g01['id']}/actions",
                              json={"action": "确认标定"}).json()
        assert confirm["entry"]["status"] == "已标定"
        other = _find_equipment("EQUI-SZ-001")
        client.post(f"/api/equipment_calib/{other['id']}/actions",
                    json={"action": "停用设备"})

        # 2) 试验员对原试验编号发起重做申请，应答丢失（服务端已受理）。
        entry_id = _create_lab_test("SY-G01-RACE")
        first = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "申请重做"}).json()
        first_no = first["entry"]["重做受理回执"]["重做编号"]
        first_ts = first["entry"]["重做受理回执"]["受理时间戳"]
        assert first["entry"]["重做受理回执"]["设备编号"] == "G01"

        # 3) 另一班随后发送 G01 停用。
        stop = client.post(f"/api/equipment_calib/{g01['id']}/actions",
                           json={"action": "停用设备"}).json()
        assert stop["entry"]["status"] == "不合格"
        invalidated = client.get(f"/api/redo-acceptance/{first_no}").json()
        assert invalidated["是否生效"] is False
        assert invalidated["失效时间戳"] >= first_ts

        # 4) 用原试验编号重试重做申请（原动作请求输入不变）：取回同一轮失效受理。
        replay = client.post(f"/api/lab_test/{entry_id}/actions",
                             json={"action": "申请重做"}).json()
        replayed_receipt = replay["entry"]["重做受理回执"]
        assert replayed_receipt["重做编号"] == first_no
        assert replayed_receipt["是否生效"] is False
        assert replayed_receipt["受理状态"] == "已失效"
        assert first_no in replay["message"] and "重新办理" in replay["message"]

        # 5) 恢复 G01 准用，按受理响应指引重新办理，开启新一轮生效受理。
        client.post(f"/api/equipment_calib/{g01['id']}/actions",
                    json={"action": "确认标定"})
        rehandle = client.post(
            f"/api/redo-acceptance/{first_no}/rehandle"
        ).json()
        assert rehandle["ok"] is True
        third = rehandle["entry"]
        assert third["重做编号"] != first_no
        assert third["设备编号"] == "G01"
        assert third["是否生效"] is True
        assert third["下次启动资格"] is True
        assert third["轮次"] == 2

        # 6) 尝试开始试验：接班人用回执中的实际设备结果发起。
        start = client.post(f"/api/lab_test/{entry_id}/actions",
                            json={"action": "开始试验"}).json()
        assert start["ok"] is True
        assert start["entry"]["status"] == "试验中"
        assert start["entry"]["重做受理回执"]["重做编号"] == third["重做编号"]
        assert start["entry"]["实际设备编号"] == "G01"

        # 7) 核对实际设备、时点与记录数。
        all_rows = redo_manager.list_acceptances(test_no="SY-G01-RACE")
        assert len(all_rows) == 2
        effective = [row for row in all_rows if row["是否生效"]]
        assert len(effective) == 1
        assert effective[0]["重做编号"] == third["重做编号"]
        timestamps = [row["受理时间戳"] for row in all_rows]
        assert timestamps == sorted(timestamps)
        assert all(row["设备id"] in (g01["id"], None) for row in all_rows)

        stored = client.get(f"/api/lab_test/{entry_id}").json()
        assert stored["试验编号"] == "SY-G01-RACE"
        assert stored["重做编号"] == third["重做编号"]
        assert stored["实际设备编号"] == "G01"
        assert stored["下次启动资格"] is True
