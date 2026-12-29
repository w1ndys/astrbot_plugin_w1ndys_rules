# 数据层：群会话 ID 到平台实例和原始群号的映射。
# 提醒循环、日志回补拿不到真实事件时，要靠这份映射找到 OneBot 能用的群号。

import asyncio
from datetime import datetime
from pathlib import Path

from ..entity.group_session import GroupRef
from .db import connect, create_table

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS group_ref (
    group_umo TEXT NOT NULL PRIMARY KEY,
    platform_id TEXT NOT NULL,
    adapter TEXT NOT NULL,
    group_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


class GroupRefStore:
    """群身份映射表。启动读进内存，只有新群第一次出现才写库。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = asyncio.Lock()
        self._refs: dict[str, GroupRef] = {}
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._setup()
        self._load()

    def _setup(self) -> None:
        """首次启动时建表。"""
        conn = connect(self.db_path)
        try:
            create_table(conn, CREATE_TABLE_SQL)
        finally:
            conn.close()

    def _load(self) -> None:
        """把已保存的群身份读进内存。"""
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT group_umo, platform_id, adapter, group_id FROM group_ref"
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            ref = GroupRef(str(row[0]), str(row[1]), str(row[2]), str(row[3]))
            self._refs[ref.umo] = ref

    def get(self, umo: str) -> GroupRef | None:
        """按群会话 ID 取路由字段，没有返回 None。"""
        return self._refs.get(str(umo or ""))

    def all(self) -> list[GroupRef]:
        """全部已知群身份，给页面拉取和迁移用。"""
        return list(self._refs.values())

    async def remember(self, ref: GroupRef) -> None:
        """记住一个群。相同内容不重复写库，避免每条消息都打 SQLite。"""
        # 空键或没有原始群号都不能拿去做协议调用
        if not ref.umo or not ref.group_id:
            return
        existing = self._refs.get(ref.umo)
        # 平台和原始群号都没变，热路径直接返回
        if existing == ref:
            return
        async with self._lock:
            await asyncio.to_thread(self._save_sync, ref)
            self._refs[ref.umo] = ref

    def remember_sync(self, ref: GroupRef) -> None:
        """迁移和启动阶段用的同步写入。"""
        self._save_sync(ref)
        self._refs[ref.umo] = ref

    def _save_sync(self, ref: GroupRef) -> None:
        """同步写一条群身份映射。"""
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO group_ref(group_umo, platform_id, adapter, group_id, "
                "updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(group_umo) DO UPDATE SET "
                "platform_id = excluded.platform_id, adapter = excluded.adapter, "
                "group_id = excluded.group_id, updated_at = excluded.updated_at",
                (ref.umo, ref.platform_id, ref.adapter, ref.group_id, stamp),
            )
            conn.commit()
        finally:
            conn.close()
