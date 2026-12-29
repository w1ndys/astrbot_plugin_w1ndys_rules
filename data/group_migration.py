# 数据层：把旧版按数字群号存的数据一次性迁成群会话 ID。
# 旧插件只跑 OneBot，统一迁到 snowluma:GroupMessage:群号；已经是会话 ID 的行跳过。

import json
from pathlib import Path

from ..entity.constants import SETTING_LIST_KEYS
from ..entity.group_session import GroupRef
from .db import connect

LEGACY_PLATFORM_ID = "snowluma"
LEGACY_ADAPTER = "aiocqhttp"

# 旧库所有按群隔离的表。值为该表除 group_id 外的其余列，迁移时原样搬过去。
_GROUP_TABLES = {
    "keyword_reply": ("keyword", "reply"),
    "welcome_text": ("content",),
    "forbidden_item": ("kind", "content"),
    "forbidden_mute": ("user_id", "created_at"),
    "whitelist": ("user_id", "created_at"),
    "blacklist": ("user_id", "created_at"),
    "invite_edge": ("user_id", "inviter_id", "sub_type", "created_at"),
    "verify_pending": (
        "user_id",
        "code",
        "created_at",
        "prompt_message_id",
        "next_remind_at",
        "remind_count",
    ),
    "group_name": ("group_name",),
}

# 这两张表用固定键表示全局名单，不能当成群号迁移。
_GLOBAL_SCOPE_TABLES = {"whitelist", "blacklist", "forbidden_item"}


def migrate_legacy_group_keys(db_path: Path) -> list[GroupRef]:
    """把数字群号改成规范群 UMO，返回迁出的群身份给映射表使用。"""
    # 全新安装时数据目录和库文件都还不存在，先建目录再连库
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        tables = _existing_tables(conn)
        migrated = set()
        for table, columns in _GROUP_TABLES.items():
            # 新装还没有这张表就不用迁
            if table not in tables:
                continue
            keys = _legacy_keys(conn, table, table in _GLOBAL_SCOPE_TABLES)
            for old_key in keys:
                umo = _to_umo(old_key)
                _move_rows(conn, table, columns, old_key, umo)
                migrated.add(old_key)
            conn.commit()
        # 违禁日志带自增主键，直接把 group_id 列改成 UMO 即可
        if "forbidden_log" in tables:
            for old_key in _legacy_keys(conn, "forbidden_log", False):
                conn.execute(
                    "UPDATE forbidden_log SET group_id = ? WHERE group_id = ?",
                    (_to_umo(old_key), old_key),
                )
                migrated.add(old_key)
            conn.commit()
        # 功能开关名单存在 plugin_setting 的 JSON 里，单独改
        if "plugin_setting" in tables:
            migrated.update(_migrate_setting_lists(conn))
            conn.commit()
    finally:
        conn.close()
    return [
        GroupRef(_to_umo(key), LEGACY_PLATFORM_ID, LEGACY_ADAPTER, key)
        for key in sorted(migrated)
    ]


def _existing_tables(conn: object) -> set[str]:
    """列出库里已有的表，避免新装第一次启动读不存在的表。"""
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def _legacy_keys(conn: object, table: str, has_global: bool) -> list[str]:
    """找出这一张表里还是旧数字群号的键。"""
    rows = conn.execute(
        f"SELECT DISTINCT group_id FROM {table}"
    ).fetchall()
    keys = []
    for row in rows:
        key = str(row[0] or "").strip()
        # 空键、全局固定键和已经是会话 ID 的行都不动
        if not key or ":" in key:
            continue
        if has_global and key in ("*", "global"):
            continue
        keys.append(key)
    return keys


def _to_umo(group_id: str) -> str:
    """旧数字群号转成约定的 snowluma 群会话 ID。"""
    return f"{LEGACY_PLATFORM_ID}:GroupMessage:{group_id}"


def _move_rows(
    conn: object,
    table: str,
    columns: tuple[str, ...],
    old_key: str,
    new_key: str,
) -> None:
    """把旧键的行搬到新键下；新键已存在就保留新行，再删旧行。"""
    # 很老的库可能缺后来补的列，只搬这张表真实存在的列
    existing = _table_columns(conn, table)
    present = tuple(name for name in columns if name in existing)
    col_list = ", ".join(("group_id",) + present)
    select_list = ", ".join(("?",) + tuple(f'"{name}"' for name in present))
    select_sql = f"SELECT {select_list} FROM {table} WHERE group_id = ?"
    old_rows = conn.execute(select_sql, (new_key,) + (old_key,)).fetchall()
    # 新键下已经有同主键的行时不覆盖，避免丢新数据
    for row in old_rows:
        placeholders = ", ".join("?" for _ in range(len(present) + 1))
        conn.execute(
            f"INSERT OR IGNORE INTO {table} ({col_list}) VALUES ({placeholders})",
            (new_key,) + tuple(row[1:]),
        )
    conn.execute(f"DELETE FROM {table} WHERE group_id = ?", (old_key,))


def _table_columns(conn: object, table: str) -> set[str]:
    """列出表当前有哪些列，迁移时避开不存在的旧列。"""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _migrate_setting_lists(conn: object) -> set[str]:
    """把 plugin_setting 里六份群名单的旧群号换成 UMO。"""
    migrated = set()
    for key in SETTING_LIST_KEYS:
        row = conn.execute(
            "SELECT value FROM plugin_setting WHERE key = ?", (key,)
        ).fetchone()
        # 没有这份名单或值不是 JSON 数组就跳过
        if row is None:
            continue
        try:
            items = json.loads(row[0])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(items, list):
            continue
        changed = False
        result = []
        for item in items:
            text = str(item).strip()
            # 空项丢掉；旧数字群号迁成 UMO，已经是 UMO 的保持原样
            if not text:
                continue
            if ":" in text:
                result.append(text)
                continue
            result.append(_to_umo(text))
            migrated.add(text)
            changed = True
        if changed:
            conn.execute(
                "UPDATE plugin_setting SET value = ? WHERE key = ?",
                (json.dumps(result, ensure_ascii=False), key),
            )
    return migrated
