"""SQLite v2 表结构。

设计要点
--------
- 租约带「轮次 lease_round」：同一租约编号可因撤回后重新分配而产生多轮，
  同一轮次只有一行，业务主键是 ``(lease_no, lease_round)``。
- 死信保留原始编号，并通过 ``lease_no`` 关联到原租约编号（不带轮次），
  旧租约撤回后仍可凭原编号查回交接依据。
- ``handoff_evidence`` 是「交接依据」版本表：同一租约轮次始终至多一份
  ``status='active'`` 的有效依据，旧版本被新版本 supersede，读者只认 active。
- ``lease_events`` 用幂等键 ``request_id`` 记录实际受理的事件，重复请求重放
  同一结果，不产生第二条死信、第二份依据。
- ``migration_batches / migration_items`` 记录迁移批次与逐条进度，
  迁移中断后重跑同一批次只会跳过已完成条目，旧死信保持一条。
"""
from __future__ import annotations

SCHEMA_VERSION = 2

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lease_v2 (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        lease_no       TEXT NOT NULL,
        lease_round    INTEGER NOT NULL,
        task_type      TEXT NOT NULL,
        assigned_at    TEXT NOT NULL,
        expires_at     TEXT NOT NULL DEFAULT '',
        owner          TEXT NOT NULL DEFAULT '',
        status         TEXT NOT NULL,
        remark         TEXT NOT NULL DEFAULT '',
        abnormal       INTEGER NOT NULL DEFAULT 0,
        origin         TEXT NOT NULL DEFAULT 'v2',
        source_id      INTEGER,
        migrated_batch TEXT,
        created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (lease_no, lease_round)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deadletter_v2 (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        deadletter_no       TEXT NOT NULL UNIQUE,
        lease_no            TEXT NOT NULL,
        source_queue        TEXT NOT NULL DEFAULT '',
        failure_reason      TEXT NOT NULL DEFAULT '',
        redeliveries        INTEGER NOT NULL DEFAULT 0,
        owner               TEXT NOT NULL DEFAULT '',
        status              TEXT NOT NULL,
        abnormal            INTEGER NOT NULL DEFAULT 1,
        origin              TEXT NOT NULL DEFAULT 'v2',
        source_id           INTEGER,
        migrated_batch      TEXT,
        created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS migration_batches (
        batch_id     TEXT PRIMARY KEY,
        status       TEXT NOT NULL,
        started_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        finished_at  TEXT,
        lease_total  INTEGER NOT NULL DEFAULT 0,
        deadletter_total INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS migration_items (
        batch_id    TEXT NOT NULL,
        module      TEXT NOT NULL,
        source_id   INTEGER NOT NULL,
        target_id   INTEGER,
        status      TEXT NOT NULL,
        migrated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (module, source_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoff_evidence (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        evidence_no      TEXT NOT NULL UNIQUE,
        lease_no         TEXT NOT NULL,
        lease_round      INTEGER NOT NULL,
        version          INTEGER NOT NULL,
        event_type       TEXT NOT NULL,
        request_id       TEXT,
        lease_status     TEXT NOT NULL,
        deadletter_id    INTEGER,
        deadletter_no    TEXT,
        status           TEXT NOT NULL DEFAULT 'active',
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (lease_no, lease_round, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lease_events (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id    TEXT NOT NULL UNIQUE,
        event_type    TEXT NOT NULL,
        lease_no      TEXT NOT NULL,
        lease_round   INTEGER NOT NULL,
        accepted      INTEGER NOT NULL DEFAULT 1,
        result_id     INTEGER,
        result_no     TEXT,
        evidence_id   INTEGER,
        detail        TEXT NOT NULL DEFAULT '',
        created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lease_dispositions (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        lease_no        TEXT NOT NULL,
        lease_round     INTEGER NOT NULL,
        deadletter_id   INTEGER,
        deadletter_no   TEXT,
        request_id      TEXT,
        disposition     TEXT NOT NULL,
        detail          TEXT NOT NULL DEFAULT '',
        created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (lease_no, lease_round)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_lease_v2_no ON lease_v2(lease_no)",
    "CREATE INDEX IF NOT EXISTS idx_deadletter_v2_lease ON deadletter_v2(lease_no)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_lookup ON handoff_evidence(lease_no, lease_round, status)",
    "CREATE INDEX IF NOT EXISTS idx_events_lease ON lease_events(lease_no, lease_round)",
    "CREATE INDEX IF NOT EXISTS idx_migration_batch ON migration_items(batch_id)",
]
