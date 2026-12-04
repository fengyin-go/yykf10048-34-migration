#!/usr/bin/env python3
"""构建 v1 历史库：modules 表内整模块 JSON，含 3 条旧租约与 1 条旧死信。

用法：python -I scripts/build_history_db.py <输出 sqlite 路径>

历史死信沿用旧版 LeaseService 的编号约定 DL-{租约主键 id}，
迁移时据此反查原租约编号，保证原编号一一对应。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

LEGACY_LEASES = [
    {
        "id": 1,
        "status": "已确认",
        "pending": False,
        "abnormal": False,
        "租约编号": "LEAS-0001",
        "任务类型": "批量推理",
        "分配时间": "2026-11-01 09:00",
        "过期时间": "2026-11-01 10:00",
        "负责人": "甲",
        "附注": "历史正常租约",
    },
    {
        "id": 2,
        "status": "已撤回",
        "pending": False,
        "abnormal": True,
        "租约编号": "LEAS-0002",
        "任务类型": "流式回调",
        "分配时间": "2026-11-02 09:00",
        "过期时间": "2026-11-02 10:00",
        "负责人": "乙",
        "附注": "旧版受理撤回，响应迟到",
    },
    {
        "id": 3,
        "status": "待确认",
        "pending": True,
        "abnormal": False,
        "租约编号": "LEAS-0003",
        "任务类型": "定时巡检",
        "分配时间": "2026-11-03 09:00",
        "过期时间": "2026-11-03 10:00",
        "负责人": "丙",
        "附注": "在途租约",
    },
]

LEGACY_DEADLETTERS = [
    {
        "id": 1,
        "status": "草稿",
        "pending": True,
        "abnormal": True,
        "死信编号": "DL-2",
        "原始队列": "流式回调",
        "失败原因": "租约撤回未完成交接",
        "重投次数": 0,
        "负责人": "乙",
        "附注": "LEAS-0002 撤回后遗留的唯一历史死信",
    },
]


def build(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
        )
        db.executemany(
            "INSERT INTO modules(name, records) VALUES(?, ?)",
            [
                ("lease", json.dumps(LEGACY_LEASES, ensure_ascii=False)),
                ("deadletter", json.dumps(LEGACY_DEADLETTERS, ensure_ascii=False)),
            ],
        )
        db.commit()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("用法: python -I build_history_db.py <db 路径>")
    target = Path(sys.argv[1])
    build(target)
    print(f"历史库已写入 {target}：3 条旧租约，1 条旧死信")
