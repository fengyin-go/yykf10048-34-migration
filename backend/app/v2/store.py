"""SQLite v2 存储：租约轮次、死信接管、交接依据与幂等事件台账。"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.v2.schema import DDL_STATEMENTS, SCHEMA_VERSION

# 旧模块 JSON 里租约/死信使用的业务字段名。
LEASE_NO_FIELD = "租约编号"
TASK_TYPE_FIELD = "任务类型"
ASSIGNED_AT_FIELD = "分配时间"
EXPIRES_AT_FIELD = "过期时间"
OWNER_FIELD = "负责人"
REMARK_FIELD = "附注"
DL_NO_FIELD = "死信编号"
DL_QUEUE_FIELD = "原始队列"
DL_REASON_FIELD = "失败原因"
DL_RETRY_FIELD = "重投次数"

DEFAULT_BATCH_ID = "legacy-bootstrap"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class V2Store:
    """读写 SQLite v2 结构，并负责从旧 modules 表幂等迁移。"""

    def __init__(self, path: str | Path | None = None, *, auto_migrate: bool = True):
        self.path = Path(path or os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()
        if auto_migrate:
            self.migrate_legacy()

    # ------------------------------------------------------------------ 基础

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _ensure_schema(self) -> None:
        with closing(self.connect()) as db, db:
            for statement in DDL_STATEMENTS:
                db.execute(statement)
            db.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _lease_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["abnormal"] = bool(data["abnormal"])
        return data

    @staticmethod
    def _deadletter_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["abnormal"] = bool(data["abnormal"])
        data["redeliveries"] = int(data["redeliveries"] or 0)
        return data

    # ----------------------------------------------------------- 旧库读取

    def _legacy_rows(self, db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        if row is None:
            return []
        return json.loads(row[0])

    def legacy_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """供迁移窗口对账：读取旧 modules 表当前的租约与死信。"""
        with closing(self.connect()) as db:
            return {
                "lease": self._legacy_rows(db, "lease"),
                "deadletter": self._legacy_rows(db, "deadletter"),
            }

    # ------------------------------------------------------------- 迁移

    def migration_status(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            batch = db.execute(
                "SELECT * FROM migration_batches WHERE batch_id=?",
                (DEFAULT_BATCH_ID,),
            ).fetchone()
            items = db.execute(
                "SELECT module, source_id, target_id, status FROM migration_items "
                "WHERE batch_id=? ORDER BY module, source_id",
                (DEFAULT_BATCH_ID,),
            ).fetchall()
            counts = {
                "lease_v2": db.execute("SELECT COUNT(*) FROM lease_v2").fetchone()[0],
                "deadletter_v2": db.execute(
                    "SELECT COUNT(*) FROM deadletter_v2"
                ).fetchone()[0],
                "handoff_evidence": db.execute(
                    "SELECT COUNT(*) FROM handoff_evidence"
                ).fetchone()[0],
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "batch": dict(batch) if batch else None,
            "items": [dict(item) for item in items],
            "counts": counts,
        }

    def _migrate_one_lease(
        self, db: sqlite3.Connection, legacy: dict[str, Any], batch_id: str
    ) -> None:
        source_id = int(legacy["id"])
        done = db.execute(
            "SELECT 1 FROM migration_items WHERE module='lease' AND source_id=?",
            (source_id,),
        ).fetchone()
        if done:
            return
        lease_no = str(legacy.get(LEASE_NO_FIELD, "")).strip()
        if not lease_no:
            return
        existing = db.execute(
            "SELECT id FROM lease_v2 WHERE lease_no=? AND lease_round=1",
            (lease_no,),
        ).fetchone()
        if existing:
            target_id = int(existing["id"])
        else:
            cur = db.execute(
                """
                INSERT INTO lease_v2(lease_no, lease_round, task_type, assigned_at,
                    expires_at, owner, status, remark, abnormal, origin,
                    source_id, migrated_batch)
                VALUES(?, 1, ?, ?, ?, ?, ?, ?, ?, 'legacy', ?, ?)
                """,
                (
                    lease_no,
                    str(legacy.get(TASK_TYPE_FIELD, "")),
                    str(legacy.get(ASSIGNED_AT_FIELD, "")),
                    str(legacy.get(EXPIRES_AT_FIELD, "")),
                    str(legacy.get(OWNER_FIELD, "")),
                    str(legacy.get("status", "草稿")),
                    str(legacy.get(REMARK_FIELD, "")),
                    1 if legacy.get("abnormal") else 0,
                    source_id,
                    batch_id,
                ),
            )
            target_id = int(cur.lastrowid)
        db.execute(
            "INSERT INTO migration_items(batch_id, module, source_id, target_id, status)"
            " VALUES(?, 'lease', ?, ?, 'migrated')",
            (batch_id, source_id, target_id),
        )

    def _migrate_one_deadletter(
        self, db: sqlite3.Connection, legacy: dict[str, Any], batch_id: str
    ) -> None:
        source_id = int(legacy["id"])
        done = db.execute(
            "SELECT 1 FROM migration_items WHERE module='deadletter' AND source_id=?",
            (source_id,),
        ).fetchone()
        if done:
            return
        deadletter_no = str(legacy.get(DL_NO_FIELD, "")).strip()
        if not deadletter_no:
            return
        try:
            redeliveries = int(legacy.get(DL_RETRY_FIELD, 0) or 0)
        except (TypeError, ValueError):
            redeliveries = 0
        # 旧死信没有显式关联租约字段：优先按 DL-{lease_id} 约定反查，
        # 查不到再回退到死信编号，保证原编号始终能查回记录。
        lease_no = ""
        suffix = deadletter_no.split("-", 1)[1] if "-" in deadletter_no else ""
        if suffix.isdigit():
            lease_row = db.execute(
                "SELECT lease_no FROM lease_v2 WHERE source_id=? AND origin='legacy'",
                (int(suffix),),
            ).fetchone()
            if lease_row:
                lease_no = lease_row["lease_no"]
        if not lease_no:
            lease_no = deadletter_no
        existing = db.execute(
            "SELECT id FROM deadletter_v2 WHERE deadletter_no=?",
            (deadletter_no,),
        ).fetchone()
        if existing:
            target_id = int(existing["id"])
        else:
            cur = db.execute(
                """
                INSERT INTO deadletter_v2(deadletter_no, lease_no, source_queue,
                    failure_reason, redeliveries, owner, status, abnormal, origin,
                    source_id, migrated_batch)
                VALUES(?, ?, ?, ?, ?, ?, ?, 1, 'legacy', ?, ?)
                """,
                (
                    deadletter_no,
                    lease_no,
                    str(legacy.get(DL_QUEUE_FIELD, "")),
                    str(legacy.get(DL_REASON_FIELD, "")),
                    redeliveries,
                    str(legacy.get(OWNER_FIELD, "")),
                    str(legacy.get("status", "草稿")),
                    source_id,
                    batch_id,
                ),
            )
            target_id = int(cur.lastrowid)
        db.execute(
            "INSERT INTO migration_items(batch_id, module, source_id, target_id, status)"
            " VALUES(?, 'deadletter', ?, ?, 'migrated')",
            (batch_id, source_id, target_id),
        )
        self._ensure_evidence(
            db,
            lease_no=lease_no,
            lease_round=1,
            event_type="legacy_migration",
            request_id=None,
            lease_status="已撤回",
            deadletter_id=target_id,
            deadletter_no=deadletter_no,
        )

    def migrate_legacy(self, batch_id: str = DEFAULT_BATCH_ID) -> dict[str, Any]:
        """把旧 modules 表的租约/死信搬到 v2 表。

        逐条提交、逐条登记 migration_items：中断后重跑同一批次只会跳过
        已完成条目，旧死信仍只保留一条。
        """
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO migration_batches(batch_id, status)"
                " VALUES(?, 'running')",
                (batch_id,),
            )
            legacy_leases = self._legacy_rows(db, "lease")
            legacy_deadletters = self._legacy_rows(db, "deadletter")
        for legacy in sorted(legacy_leases, key=lambda r: int(r["id"])):
            with self.tx() as db:
                self._migrate_one_lease(db, legacy, batch_id)
        for legacy in sorted(legacy_deadletters, key=lambda r: int(r["id"])):
            with self.tx() as db:
                self._migrate_one_deadletter(db, legacy, batch_id)
        with self.tx() as db:
            lease_total = db.execute(
                "SELECT COUNT(*) FROM migration_items WHERE module='lease'"
            ).fetchone()[0]
            deadletter_total = db.execute(
                "SELECT COUNT(*) FROM migration_items WHERE module='deadletter'"
            ).fetchone()[0]
            db.execute(
                "UPDATE migration_batches SET status='completed', finished_at=?, "
                "lease_total=?, deadletter_total=? WHERE batch_id=?",
                (_now(), lease_total, deadletter_total, batch_id),
            )
        return self.migration_status()

    def reconcile_legacy(self) -> dict[str, Any]:
        """迁移窗口对账：旧进程迟到写入但未被迁移的旧记录补迁进来。

        返回新增（迟到受理）条目；已迁移的原编号不会重复插入。
        """
        before = self.migration_status()
        self.migrate_legacy()
        after = self.migration_status()
        return {
            "before_items": len(before["items"]),
            "after_items": len(after["items"]),
            "late_accepted": len(after["items"]) - len(before["items"]),
            "counts": after["counts"],
        }

    # ------------------------------------------------------- 交接依据

    def _next_evidence_version(self, db: sqlite3.Connection, lease_no: str,
                               lease_round: int) -> int:
        row = db.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM handoff_evidence "
            "WHERE lease_no=? AND lease_round=?",
            (lease_no, lease_round),
        ).fetchone()
        return int(row["v"]) + 1

    def _ensure_evidence(
        self,
        db: sqlite3.Connection,
        *,
        lease_no: str,
        lease_round: int,
        event_type: str,
        request_id: str | None,
        lease_status: str,
        deadletter_id: int | None,
        deadletter_no: str | None,
    ) -> int:
        """确保一轮租约只有一份 active 交接依据，返回依据 id。"""
        active = db.execute(
            "SELECT id FROM handoff_evidence WHERE lease_no=? AND lease_round=? "
            "AND status='active'",
            (lease_no, lease_round),
        ).fetchone()
        if active:
            return int(active["id"])
        version = self._next_evidence_version(db, lease_no, lease_round)
        evidence_no = f"EV-{lease_no}-R{lease_round}-V{version}"
        cur = db.execute(
            """
            INSERT INTO handoff_evidence(evidence_no, lease_no, lease_round, version,
                event_type, request_id, lease_status, deadletter_id, deadletter_no,
                status)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
            """,
            (
                evidence_no, lease_no, lease_round, version, event_type,
                request_id, lease_status, deadletter_id, deadletter_no,
            ),
        )
        return int(cur.lastrowid)

    def _supersede_evidence(self, db: sqlite3.Connection, lease_no: str,
                            lease_round: int) -> None:
        db.execute(
            "UPDATE handoff_evidence SET status='superseded' "
            "WHERE lease_no=? AND lease_round=? AND status='active'",
            (lease_no, lease_round),
        )

    def active_evidence(self, lease_no: str, lease_round: int | None = None
                        ) -> dict[str, Any] | None:
        """读者确认接管时只使用这份 active 依据；同一轮次至多一条。"""
        with closing(self.connect()) as db:
            if lease_round is None:
                row = db.execute(
                    "SELECT * FROM handoff_evidence WHERE lease_no=? AND status='active'"
                    " ORDER BY lease_round DESC, version DESC LIMIT 1",
                    (lease_no,),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM handoff_evidence WHERE lease_no=? AND lease_round=?"
                    " AND status='active'",
                    (lease_no, lease_round),
                ).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------- 查询

    def list_leases(self, status: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if status:
                rows = db.execute(
                    "SELECT * FROM lease_v2 WHERE status=? ORDER BY lease_no, lease_round",
                    (status,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM lease_v2 ORDER BY lease_no, lease_round"
                ).fetchall()
            return [self._lease_row(row) for row in rows]

    def get_lease(self, lease_no: str, lease_round: int | None = None
                  ) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            if lease_round is None:
                row = db.execute(
                    "SELECT * FROM lease_v2 WHERE lease_no=? "
                    "ORDER BY lease_round DESC LIMIT 1",
                    (lease_no,),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM lease_v2 WHERE lease_no=? AND lease_round=?",
                    (lease_no, lease_round),
                ).fetchone()
            return self._lease_row(row) if row else None

    def list_deadletters(self, status: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if status:
                rows = db.execute(
                    "SELECT * FROM deadletter_v2 WHERE status=? ORDER BY id",
                    (status,),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM deadletter_v2 ORDER BY id").fetchall()
            return [self._deadletter_row(row) for row in rows]

    def get_deadletter(self, identifier: str | int) -> dict[str, Any] | None:
        """按主键 id 或原始死信编号查回；迁移前后原编号一一对应。"""
        with closing(self.connect()) as db:
            if isinstance(identifier, int) or str(identifier).isdigit():
                row = db.execute(
                    "SELECT * FROM deadletter_v2 WHERE id=?", (int(identifier),)
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM deadletter_v2 WHERE deadletter_no=?",
                    (str(identifier),),
                ).fetchone()
            return self._deadletter_row(row) if row else None

    def list_events(self, lease_no: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if lease_no:
                rows = db.execute(
                    "SELECT * FROM lease_events WHERE lease_no=? ORDER BY id",
                    (lease_no,),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM lease_events ORDER BY id").fetchall()
            return [dict(row) for row in rows]

    def get_event(self, request_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM lease_events WHERE request_id=?", (request_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_disposition(self, lease_no: str, lease_round: int | None = None
                        ) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            if lease_round is None:
                row = db.execute(
                    "SELECT * FROM lease_dispositions WHERE lease_no=? "
                    "ORDER BY lease_round DESC LIMIT 1",
                    (lease_no,),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM lease_dispositions WHERE lease_no=? AND lease_round=?",
                    (lease_no, lease_round),
                ).fetchone()
            return dict(row) if row else None

    def list_dispositions(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM lease_dispositions ORDER BY id").fetchall()]

    # ------------------------------------------------------------- 撤回

    def revoke_lease(self, lease_no: str, request_id: str,
                     *, reason: str = "租约撤回",
                     lease_round: int | None = None) -> dict[str, Any]:
        """新版受理撤回：幂等、带租约轮次、生成死信与唯一 active 交接依据。

        同一 request_id 迟到重放时直接返回首次受理结果，不产生第二笔死信。
        找不到租约时登记一条 accepted=0 的事件，给出「明确未受理」结果。
        """
        request_id = request_id.strip()
        if not request_id:
            raise ValueError("request_id 不能为空")
        with self.tx() as db:
            replay = db.execute(
                "SELECT * FROM lease_events WHERE request_id=?", (request_id,)
            ).fetchone()
            if replay:
                return self._revoke_replay(db, dict(replay))
            lease = db.execute(
                "SELECT * FROM lease_v2 WHERE lease_no=? "
                "ORDER BY lease_round DESC LIMIT 1",
                (lease_no,),
            ).fetchone() if lease_round is None else db.execute(
                "SELECT * FROM lease_v2 WHERE lease_no=? AND lease_round=?",
                (lease_no, lease_round),
            ).fetchone()
            if lease is None:
                cur = db.execute(
                    """
                    INSERT INTO lease_events(request_id, event_type, lease_no,
                        lease_round, accepted, result_id, result_no, evidence_id,
                        detail)
                    VALUES(?, 'revoke', ?, COALESCE(?, 1), 0, NULL, NULL, NULL, ?)
                    """,
                    (request_id, lease_no, lease_round,
                     f"未受理：租约 {lease_no} 不存在，无有效交接依据"),
                )
                return {
                    "accepted": False,
                    "request_id": request_id,
                    "event": dict(db.execute(
                        "SELECT * FROM lease_events WHERE id=?",
                        (cur.lastrowid,),
                    ).fetchone()),
                    "lease": None,
                    "deadletter": None,
                    "evidence": None,
                }
            lease = dict(lease)
            round_no = int(lease["lease_round"])
            # 已撤回且已有同一事件链：重放已有死信，不再新建。
            existing_dl = db.execute(
                "SELECT * FROM deadletter_v2 WHERE lease_no=? AND status!='已接管' "
                "ORDER BY id DESC LIMIT 1",
                (lease_no,),
            ).fetchone()
            if lease["status"] == "已撤回" and existing_dl:
                deadletter = dict(existing_dl)
                dl_id = int(deadletter["id"])
                dl_no = deadletter["deadletter_no"]
            else:
                dl_no = f"DL-{lease_no}-R{round_no}-{uuid.uuid4().hex[:8]}"
                cur = db.execute(
                    """
                    INSERT INTO deadletter_v2(deadletter_no, lease_no, source_queue,
                        failure_reason, redeliveries, owner, status, abnormal, origin)
                    VALUES(?, ?, ?, ?, 0, ?, '草稿', 1, 'v2')
                    """,
                    (
                        dl_no, lease_no, lease["task_type"], reason,
                        lease["owner"],
                    ),
                )
                dl_id = int(cur.lastrowid)
                db.execute(
                    "UPDATE lease_v2 SET status='已撤回', abnormal=1 WHERE id=?",
                    (lease["id"],),
                )
            evidence_id = self._ensure_evidence(
                db,
                lease_no=lease_no,
                lease_round=round_no,
                event_type="revoke",
                request_id=request_id,
                lease_status="已撤回",
                deadletter_id=dl_id,
                deadletter_no=dl_no,
            )
            cur = db.execute(
                """
                INSERT INTO lease_events(request_id, event_type, lease_no, lease_round,
                    accepted, result_id, result_no, evidence_id, detail)
                VALUES(?, 'revoke', ?, ?, 1, ?, ?, ?, ?)
                """,
                (request_id, lease_no, round_no, dl_id, dl_no, evidence_id, reason),
            )
            event = dict(db.execute(
                "SELECT * FROM lease_events WHERE id=?", (cur.lastrowid,)
            ).fetchone())
            return {
                "accepted": True,
                "request_id": request_id,
                "event": event,
                "lease": self._lease_row(db.execute(
                    "SELECT * FROM lease_v2 WHERE id=?", (lease["id"],)
                ).fetchone()),
                "deadletter": self._deadletter_row(db.execute(
                    "SELECT * FROM deadletter_v2 WHERE id=?", (dl_id,)
                ).fetchone()),
                "evidence": dict(db.execute(
                    "SELECT * FROM handoff_evidence WHERE id=?", (evidence_id,)
                ).fetchone()),
            }

    def _revoke_replay(self, db: sqlite3.Connection,
                       event: dict[str, Any]) -> dict[str, Any]:
        evidence = db.execute(
            "SELECT * FROM handoff_evidence WHERE id=?", (event["evidence_id"],)
        ).fetchone() if event["evidence_id"] else None
        deadletter = db.execute(
            "SELECT * FROM deadletter_v2 WHERE id=?", (event["result_id"],)
        ).fetchone() if event["result_id"] else None
        lease = db.execute(
            "SELECT * FROM lease_v2 WHERE lease_no=? AND lease_round=?",
            (event["lease_no"], event["lease_round"]),
        ).fetchone()
        return {
            "accepted": bool(event["accepted"]),
            "request_id": event["request_id"],
            "replayed": True,
            "event": event,
            "lease": self._lease_row(lease) if lease else None,
            "deadletter": self._deadletter_row(deadletter) if deadletter else None,
            "evidence": dict(evidence) if evidence else None,
        }

    # ------------------------------------------------------------- 接管

    def take_over_deadletter(self, deadletter_ref: str | int, request_id: str,
                             *, detail: str = "死信队列接管未完成事项"
                             ) -> dict[str, Any]:
        """死信队列按 v2 关联编号接管未完成事项，结果回写租约处置清单。

        必须凭同一版 active 交接依据确认接管；重复 request_id 重放同一结果。
        """
        request_id = request_id.strip()
        if not request_id:
            raise ValueError("request_id 不能为空")
        with self.tx() as db:
            replay = db.execute(
                "SELECT * FROM lease_events WHERE request_id=?", (request_id,)
            ).fetchone()
            if replay:
                return self._takeover_replay(db, dict(replay))
            if isinstance(deadletter_ref, int) or str(deadletter_ref).isdigit():
                dl_row = db.execute(
                    "SELECT * FROM deadletter_v2 WHERE id=?",
                    (int(deadletter_ref),),
                ).fetchone()
            else:
                dl_row = db.execute(
                    "SELECT * FROM deadletter_v2 WHERE deadletter_no=?",
                    (str(deadletter_ref),),
                ).fetchone()
            if dl_row is None:
                cur = db.execute(
                    """
                    INSERT INTO lease_events(request_id, event_type, lease_no,
                        lease_round, accepted, detail)
                    VALUES(?, 'takeover', ?, 1, 0, ?)
                    """,
                    (request_id, str(deadletter_ref),
                     f"未受理：死信 {deadletter_ref} 不存在"),
                )
                return {
                    "accepted": False,
                    "request_id": request_id,
                    "event": dict(db.execute(
                        "SELECT * FROM lease_events WHERE id=?",
                        (cur.lastrowid,),
                    ).fetchone()),
                    "deadletter": None,
                    "evidence": None,
                }
            dl_row = dict(dl_row)
            lease_no = dl_row["lease_no"]
            lease = db.execute(
                "SELECT * FROM lease_v2 WHERE lease_no=? ORDER BY lease_round DESC LIMIT 1",
                (lease_no,),
            ).fetchone()
            lease_round = int(lease["lease_round"]) if lease else 1
            evidence = db.execute(
                "SELECT * FROM handoff_evidence WHERE lease_no=? AND lease_round=? "
                "AND status='active'",
                (lease_no, lease_round),
            ).fetchone()
            if evidence is None:
                cur = db.execute(
                    """
                    INSERT INTO lease_events(request_id, event_type, lease_no,
                        lease_round, accepted, detail)
                    VALUES(?, 'takeover', ?, ?, 0, ?)
                    """,
                    (request_id, lease_no, lease_round,
                     "未受理：缺少 active 交接依据，读者无法确认同一版交接记录"),
                )
                return {
                    "accepted": False,
                    "request_id": request_id,
                    "event": dict(db.execute(
                        "SELECT * FROM lease_events WHERE id=?",
                        (cur.lastrowid,),
                    ).fetchone()),
                    "deadletter": self._deadletter_row(dl_row),
                    "evidence": None,
                }
            evidence = dict(evidence)
            dl_id = int(dl_row["id"])
            dl_no = dl_row["deadletter_no"]
            db.execute(
                "UPDATE deadletter_v2 SET status='已接管', abnormal=0 WHERE id=?",
                (dl_id,),
            )
            db.execute(
                """
                INSERT INTO lease_dispositions(lease_no, lease_round, deadletter_id,
                    deadletter_no, request_id, disposition, detail)
                VALUES(?, ?, ?, ?, ?, '已接管', ?)
                ON CONFLICT(lease_no, lease_round) DO UPDATE SET
                    deadletter_id=excluded.deadletter_id,
                    deadletter_no=excluded.deadletter_no,
                    request_id=excluded.request_id,
                    disposition=excluded.disposition,
                    detail=excluded.detail,
                    created_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (lease_no, lease_round, dl_id, dl_no, request_id, detail),
            )
            cur = db.execute(
                """
                INSERT INTO lease_events(request_id, event_type, lease_no, lease_round,
                    accepted, result_id, result_no, evidence_id, detail)
                VALUES(?, 'takeover', ?, ?, 1, ?, ?, ?, ?)
                """,
                (request_id, lease_no, lease_round, dl_id, dl_no,
                 evidence["id"], detail),
            )
            event = dict(db.execute(
                "SELECT * FROM lease_events WHERE id=?", (cur.lastrowid,)
            ).fetchone())
            return {
                "accepted": True,
                "request_id": request_id,
                "event": event,
                "deadletter": self._deadletter_row(db.execute(
                    "SELECT * FROM deadletter_v2 WHERE id=?", (dl_id,)
                ).fetchone()),
                "evidence": evidence,
                "disposition": dict(db.execute(
                    "SELECT * FROM lease_dispositions WHERE lease_no=? AND lease_round=?",
                    (lease_no, lease_round),
                ).fetchone()),
            }

    def _takeover_replay(self, db: sqlite3.Connection,
                         event: dict[str, Any]) -> dict[str, Any]:
        evidence = db.execute(
            "SELECT * FROM handoff_evidence WHERE id=?", (event["evidence_id"],)
        ).fetchone() if event["evidence_id"] else None
        deadletter = db.execute(
            "SELECT * FROM deadletter_v2 WHERE id=?", (event["result_id"],)
        ).fetchone() if event["result_id"] else None
        disposition = db.execute(
            "SELECT * FROM lease_dispositions WHERE lease_no=? AND lease_round=?",
            (event["lease_no"], event["lease_round"]),
        ).fetchone()
        return {
            "accepted": bool(event["accepted"]),
            "request_id": event["request_id"],
            "replayed": True,
            "event": event,
            "deadletter": self._deadletter_row(deadletter) if deadletter else None,
            "evidence": dict(evidence) if evidence else None,
            "disposition": dict(disposition) if disposition else None,
        }

    # ------------------------------------------------------------- 轮次

    def renew_lease(self, lease_no: str, *, task_type: str, owner: str = "",
                    assigned_at: str = "", expires_at: str = "") -> dict[str, Any]:
        """撤回后重新分配同一租约编号：轮次 +1，并把上一版交接依据置旧。"""
        with self.tx() as db:
            last = db.execute(
                "SELECT COALESCE(MAX(lease_round), 0) AS r FROM lease_v2 "
                "WHERE lease_no=?",
                (lease_no,),
            ).fetchone()
            next_round = int(last["r"]) + 1
            cur = db.execute(
                """
                INSERT INTO lease_v2(lease_no, lease_round, task_type, assigned_at,
                    expires_at, owner, status, remark, abnormal, origin)
                VALUES(?, ?, ?, ?, ?, ?, '草稿', '', 0, 'v2')
                """,
                (lease_no, next_round, task_type,
                 assigned_at or _now(), expires_at, owner),
            )
            self._supersede_evidence(db, lease_no, next_round - 1)
            return self._lease_row(db.execute(
                "SELECT * FROM lease_v2 WHERE id=?", (cur.lastrowid,)
            ).fetchone())
