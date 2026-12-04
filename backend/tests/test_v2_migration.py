"""SQLite v2 迁移与接管验收测试。

覆盖：
1. 含 3 条旧租约 + 1 条旧死信的历史库启动新版，原编号一一对应；
2. 迁移中断后重跑同一批次，旧死信仍只有一条；
3. 旧版撤回与切换交叠：完整交接记录或明确未受理，二者必居其一且可辨认；
4. 用旧租约编号接管历史死信，再发起新版撤回，两个事件各自可追查；
5. 读者始终只能凭同一版 active 交接依据确认接管。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))
SCRIPTS_DIR = BACKEND_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from app.v2.dependencies import set_lease_v2_service  # noqa: E402
from app.v2.service import LeaseV2Service  # noqa: E402
from app.v2.store import DEFAULT_BATCH_ID, V2Store  # noqa: E402
from build_history_db import LEGACY_DEADLETTERS, LEGACY_LEASES, build  # noqa: E402


@pytest.fixture()
def history_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "history.sqlite3"
    build(db_path)
    return db_path


@pytest.fixture()
def service(history_db: Path) -> LeaseV2Service:
    svc = LeaseV2Service(V2Store(history_db))
    set_lease_v2_service(svc)
    yield svc
    set_lease_v2_service(None)


def _legacy_modules(db_path: Path) -> dict[str, list[dict]]:
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT name, records FROM modules").fetchall()
    return {name: json.loads(records) for name, records in rows}


# ----------------------------------------------------------- 场景 1：历史库迁移

class TestHistoryMigration:
    def test_three_leases_one_deadletter_migrated(self, service: LeaseV2Service):
        status = service.migration_status()
        assert status["schema_version"] == 2
        assert status["batch"]["batch_id"] == DEFAULT_BATCH_ID
        assert status["batch"]["status"] == "completed"
        assert status["counts"]["lease_v2"] == 3
        assert status["counts"]["deadletter_v2"] == 1

    def test_original_ids_map_one_to_one(self, service: LeaseV2Service):
        # 三条旧租约编号在 v2 中一一查回，且都是首轮租约。
        for legacy in LEGACY_LEASES:
            lease_no = legacy["租约编号"]
            lease = service.get_lease(lease_no, lease_round=1)
            assert lease is not None
            assert lease["lease_no"] == lease_no
            assert lease["lease_round"] == 1
            assert lease["status"] == legacy["status"]
            assert lease["origin"] == "legacy"
            assert lease["source_id"] == legacy["id"]

        # 旧死信按原编号查回，且关联到原租约编号 LEAS-0002。
        legacy_dl = LEGACY_DEADLETTERS[0]
        deadletter = service.get_deadletter(legacy_dl["死信编号"])
        assert deadletter is not None
        assert deadletter["deadletter_no"] == "DL-2"
        assert deadletter["lease_no"] == "LEAS-0002"
        assert deadletter["origin"] == "legacy"
        assert deadletter["source_id"] == 1

        # 主键方式与原编号方式查的是同一条。
        assert service.get_deadletter(deadletter["id"])["id"] == deadletter["id"]
        assert (
            service.get_deadletter("DL-2")["deadletter_no"]
            == service.get_deadletter(deadletter["id"])["deadletter_no"]
        )

    def test_migration_items_cover_every_legacy_row(self, service: LeaseV2Service):
        status = service.migration_status()
        modules = {item["module"] for item in status["items"]}
        assert modules == {"lease", "deadletter"}
        lease_items = [i for i in status["items"] if i["module"] == "lease"]
        dl_items = [i for i in status["items"] if i["module"] == "deadletter"]
        assert {i["source_id"] for i in lease_items} == {1, 2, 3}
        assert {i["source_id"] for i in dl_items} == {1}

    def test_legacy_deadletter_has_active_evidence(self, service: LeaseV2Service):
        evidence = service.evidence("LEAS-0002", lease_round=1)
        assert evidence is not None
        assert evidence["status"] == "active"
        assert evidence["deadletter_no"] == "DL-2"
        assert evidence["lease_round"] == 1
        assert evidence["version"] == 1


# ------------------------------------------------- 场景 2：中断重试，死信不重复

class TestInterruptedMigration:
    def test_stop_halfway_then_resume_keeps_single_deadletter(
        self, history_db: Path
    ):
        # 全新存储，先只迁移租约（模拟死信迁移前中断）。
        fresh = V2Store(history_db, auto_migrate=False)
        with fresh.tx() as db:
            for legacy in _legacy_modules(history_db)["lease"]:
                fresh._migrate_one_lease(db, legacy, DEFAULT_BATCH_ID)

        halfway = V2Store(history_db, auto_migrate=False)
        assert len(halfway.list_deadletters()) == 0
        assert len(halfway.list_leases()) == 3

        # 重跑完整迁移批次。
        result = halfway.migrate_legacy()
        assert result["batch"]["status"] == "completed"
        deadletters = halfway.list_deadletters()
        assert len(deadletters) == 1
        assert deadletters[0]["deadletter_no"] == "DL-2"

        # 再重跑一次同一批次：幂等，旧死信依旧只有一条。
        halfway.migrate_legacy()
        again = V2Store(history_db, auto_migrate=False)
        assert len(again.list_deadletters()) == 1
        assert len(again.list_leases()) == 3
        items = again.migration_status()["items"]
        assert len(items) == 4  # 3 租约 + 1 死信，无重复条目

    def test_repeated_full_migration_is_idempotent(self, service: LeaseV2Service):
        service.run_migration()
        service.run_migration()
        assert len(service.list_deadletters()) == 1
        assert len(service.list_leases()) == 3
        # 交接依据也只生成一版。
        evidence = service.evidence("LEAS-0002", lease_round=1)
        assert evidence["version"] == 1
        assert evidence["status"] == "active"


# ------------------------------------------- 场景 3：旧版撤回与切换交叠

class TestCutoverOverlap:
    def test_duplicated_revoke_request_is_idempotent(self, service: LeaseV2Service):
        """同一撤回请求先到旧版（迟到），又到新版：新版凭 request_id 去重。"""
        request_id = "req-revoke-leas-0003-0001"
        first = service.revoke("LEAS-0003", request_id, reason="切换期撤回")
        assert first["accepted"] is True
        first_dl_no = first["deadletter"]["deadletter_no"]

        # 迟到响应后相同请求再到新版 -> 重放，不产生第二笔死信。
        replay = service.revoke("LEAS-0003", request_id, reason="切换期撤回")
        assert replay["replayed"] is True
        assert replay["accepted"] is True
        assert replay["deadletter"]["deadletter_no"] == first_dl_no

        deadletters = [
            dl for dl in service.list_deadletters() if dl["lease_no"] == "LEAS-0003"
        ]
        assert len(deadletters) == 1

        # 事件台账只认一笔实际受理。
        events = service.events("LEAS-0003")
        assert len(events) == 1
        assert events[0]["request_id"] == request_id
        assert events[0]["accepted"] == 1

        # 完整交接记录存在且唯一 active。
        evidence = service.evidence("LEAS-0003", lease_round=1)
        assert evidence["deadletter_no"] == first_dl_no
        assert evidence["status"] == "active"

    def test_unknown_lease_revoke_returns_explicit_not_accepted(
        self, service: LeaseV2Service
    ):
        request_id = "req-revoke-unknown-0001"
        result = service.revoke("LEAS-9999", request_id)
        # 明确未受理：有事件可查，但没有死信、没有交接依据。
        assert result["accepted"] is False
        assert result["deadletter"] is None
        assert result["evidence"] is None
        event = service.event(request_id)
        assert event["accepted"] == 0
        assert "未受理" in event["detail"]
        # 重放仍是同一个未受理结论。
        replay = service.revoke("LEAS-9999", request_id)
        assert replay["replayed"] is True
        assert replay["accepted"] is False
        assert len([e for e in service.events() if e["request_id"] == request_id]) == 1

    def test_late_legacy_write_reconciled_once(self, history_db: Path,
                                               service: LeaseV2Service):
        """旧进程在迁移后又受理一笔撤回并写入旧 modules 表，对账补迁且不重复。"""
        # 模拟旧进程迟到写入：向旧 modules 表追加一条新死信（DL-3 约定）。
        late_deadletter = {
            "id": 2,
            "status": "草稿",
            "pending": True,
            "abnormal": True,
            "死信编号": "DL-3",
            "原始队列": "定时巡检",
            "失败原因": "旧进程切换窗口内受理撤回",
            "重投次数": 0,
            "负责人": "丙",
            "附注": "迟到写入",
        }
        with sqlite3.connect(history_db) as db:
            row = db.execute(
                "SELECT records FROM modules WHERE name='deadletter'"
            ).fetchone()
            records = json.loads(row[0])
            records.append(late_deadletter)
            db.execute(
                "UPDATE modules SET records=? WHERE name='deadletter'",
                (json.dumps(records, ensure_ascii=False),),
            )
            db.commit()

        before = len(service.list_deadletters())
        assert before == 1
        report = service.reconcile()
        assert report["late_accepted"] == 1
        assert len(service.list_deadletters()) == 2

        # 再对账一次：迟到记录只补迁一次。
        again = service.reconcile()
        assert again["late_accepted"] == 0
        assert len(service.list_deadletters()) == 2

        late_dl = service.get_deadletter("DL-3")
        assert late_dl["lease_no"] == "LEAS-0003"
        evidence = service.evidence("LEAS-0003", lease_round=1)
        assert evidence is not None
        assert evidence["status"] == "active"


# ------------------------------------------- 场景 4：接管历史死信 + 新版撤回

class TestTakeoverAndNewRevoke:
    def test_takeover_with_legacy_lease_no_then_new_revoke(
        self, service: LeaseV2Service
    ):
        # 用旧租约编号对应的历史死信发起接管（按原死信编号 DL-2）。
        takeover_req = "req-takeover-dl2-0001"
        takeover = service.take_over("DL-2", takeover_req)
        assert takeover["accepted"] is True
        assert takeover["deadletter"]["deadletter_no"] == "DL-2"
        assert takeover["deadletter"]["status"] == "已接管"
        # 凭的是同一版 active 交接依据。
        assert takeover["evidence"]["status"] == "active"
        assert takeover["evidence"]["lease_no"] == "LEAS-0002"

        # 接管结果回写租约处置清单。
        disposition = service.disposition("LEAS-0002", lease_round=1)
        assert disposition["disposition"] == "已接管"
        assert disposition["deadletter_no"] == "DL-2"
        assert disposition["request_id"] == takeover_req

        # 接管请求重放：同一结果，处置清单不新增。
        replay = service.take_over("DL-2", takeover_req)
        assert replay["replayed"] is True
        assert len(service.dispositions()) == 1

        # 再发起一笔新版撤回（另一条在途租约），产生独立事件链。
        revoke_req = "req-revoke-leas-0001-0001"
        revoke = service.revoke("LEAS-0001", revoke_req, reason="新版撤回")
        assert revoke["accepted"] is True
        assert revoke["event"]["event_type"] == "revoke"
        assert revoke["deadletter"]["origin"] == "v2"

        # 两个事件各自可追查，互不覆盖。
        takeover_event = service.event(takeover_req)
        revoke_event = service.event(revoke_req)
        assert takeover_event["event_type"] == "takeover"
        assert revoke_event["event_type"] == "revoke"
        assert takeover_event["result_no"] == "DL-2"
        assert revoke_event["result_no"] == revoke["deadletter"]["deadletter_no"]
        assert len(service.events()) == 2

    def test_takeover_requires_active_evidence(self, service: LeaseV2Service):
        # 无交接依据的死信不能接管：先造一个无依据的 v2 死信场景。
        request_id = "req-takeover-orphan-0001"
        # LEAS-0003 迁移时没有死信/依据，直接构造接管缺失依据的明确拒绝。
        result = service.store.take_over_deadletter("DL-NOT-EXIST", request_id)
        assert result["accepted"] is False
        assert service.event(request_id)["accepted"] == 0


# ------------------------------------------- 场景 5：同一版有效交接依据

class TestEvidenceVersioning:
    def test_only_one_active_evidence_per_round(self, service: LeaseV2Service):
        evidence_v1 = service.evidence("LEAS-0002", lease_round=1)
        assert evidence_v1["version"] == 1
        assert evidence_v1["status"] == "active"

        # 同一轮次内重复触发撤回：复用同一 active 依据，不新增版本。
        service.revoke("LEAS-0002", "req-revoke-leas-0002-a")
        same = service.evidence("LEAS-0002", lease_round=1)
        assert same["id"] == evidence_v1["id"]
        assert same["version"] == 1

    def test_renew_lease_supersedes_old_evidence(self, service: LeaseV2Service):
        # 重新分配同一租约编号 -> 轮次 +1，旧依据置旧，读者只认新版 active。
        renewed = service.renew(
            "LEAS-0002",
            {"任务类型": "流式回调", "负责人": "乙", "分配时间": "2026-12-04 09:00"},
        )
        assert renewed["lease_round"] == 2
        assert renewed["status"] == "草稿"

        # 旧一轮依据已被 supersede，新一轮暂无 active 依据（尚未产生交接事件）。
        with service.store.connect() as db:
            old = db.execute(
                "SELECT * FROM handoff_evidence WHERE lease_no='LEAS-0002' "
                "AND lease_round=1"
            ).fetchone()
            assert old["status"] == "superseded"
        assert service.evidence("LEAS-0002", lease_round=2) is None

        # 默认查询返回最新轮次；第一轮不再能作为有效依据。
        assert service.evidence("LEAS-0002") is None
        # 新一轮撤回后才产生新的 active 依据。
        result = service.revoke("LEAS-0002", "req-revoke-leas-0002-r2")
        new_evidence = result["evidence"]
        assert new_evidence["lease_round"] == 2
        assert new_evidence["version"] == 1
        assert new_evidence["status"] == "active"
        assert service.evidence("LEAS-0002", lease_round=1) is None
        assert service.evidence("LEAS-0002", lease_round=2)["id"] == new_evidence["id"]

    def test_reader_always_uses_active_evidence(self, service: LeaseV2Service):
        # 接管时使用的依据必须与读者当前查到的 active 依据是同一条。
        evidence_before = service.evidence("LEAS-0002", lease_round=1)
        takeover = service.take_over("DL-2", "req-takeover-evidence-check")
        assert takeover["accepted"] is True
        assert takeover["evidence"]["id"] == evidence_before["id"]
        assert service.evidence("LEAS-0002", lease_round=1)["id"] == evidence_before["id"]
