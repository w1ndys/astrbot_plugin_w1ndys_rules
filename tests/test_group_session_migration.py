# 群会话 ID：入口解析、存量群号迁移、验证平台隔离和会话名称展示。

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
PARENT = str(ROOT.parent)
if PARENT not in sys.path:
    sys.path.insert(0, PARENT)

from astrbot_plugin_w1ndys_rules.business.group_session import (
    build_group_umo,
    is_group_umo,
    resolve_group_ref,
)
from astrbot_plugin_w1ndys_rules.business.forbidden_action import _raw_group_id
from astrbot_plugin_w1ndys_rules.data.group_migration import migrate_legacy_group_keys
from astrbot_plugin_w1ndys_rules.data.blacklist_store import BlacklistStore
from astrbot_plugin_w1ndys_rules.data.forbidden_mute_store import ForbiddenMuteStore
from astrbot_plugin_w1ndys_rules.data.group_name_store import GroupNameStore
from astrbot_plugin_w1ndys_rules.data.group_ref_store import GroupRefStore
from astrbot_plugin_w1ndys_rules.data.invite_store import InviteStore
from astrbot_plugin_w1ndys_rules.data.keyword_store import KeywordStore
from astrbot_plugin_w1ndys_rules.data.setting_store import SettingStore
from astrbot_plugin_w1ndys_rules.data.verify_store import VerifyStore
from astrbot_plugin_w1ndys_rules.data.welcome_store import WelcomeStore
from astrbot_plugin_w1ndys_rules.data.whitelist_store import WhitelistStore

UMO = "snowluma:GroupMessage:1127665319"


class FakeSession:
    """模拟宿主 MessageSession，session_id 可被 unique_session 改写成成员级。"""

    def __init__(self, platform_name, message_type, session_id) -> None:
        self.platform_name = platform_name
        self.message_type = message_type
        self.session_id = session_id

    def __str__(self) -> str:
        return f"{self.platform_name}:{self.message_type}:{self.session_id}"


class FakeEvent:
    """只提供群身份解析需要的字段。"""

    def __init__(self, platform_id, group_id, session_id) -> None:
        self.platform_id = platform_id
        self.adapter = "aiocqhttp"
        self.group_id = group_id
        self.session = FakeSession(platform_id, "GroupMessage", session_id)

    def get_platform_id(self) -> str:
        return self.platform_id

    def get_platform_name(self) -> str:
        return self.adapter

    def get_group_id(self) -> str:
        return self.group_id


class GroupSessionTest(unittest.TestCase):
    """群键只用原始群号构造，不被成员级会话改写。"""

    def test_resolve_ignores_rewritten_session_id(self) -> None:
        event = FakeEvent("snowluma", "1127665319", "member-42")
        ref = resolve_group_ref(event)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.umo, UMO)
        self.assertEqual(ref.group_id, "1127665319")
        self.assertEqual(ref.platform_id, "snowluma")

    def test_missing_platform_returns_none(self) -> None:
        event = FakeEvent("", "1127665319", "1127665319")
        self.assertIsNone(resolve_group_ref(event))

    def test_build_and_detect(self) -> None:
        self.assertEqual(build_group_umo("snowluma", "112"), "snowluma:GroupMessage:112")
        self.assertTrue(is_group_umo(UMO))
        self.assertFalse(is_group_umo("1127665319"))

    def test_protocol_action_uses_raw_group_id(self) -> None:
        event = FakeEvent("snowluma", "1127665319", "member-42")
        self.assertEqual(_raw_group_id(event, UMO), "1127665319")


class LegacyMigrationTest(unittest.IsolatedAsyncioTestCase):
    """旧数字群号迁到 snowluma UMO，重复执行不重复迁。"""

    async def test_migrates_tables_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rules.db"
            keywords = KeywordStore(db_path)
            welcome = WelcomeStore(db_path)
            whitelist = WhitelistStore(db_path)
            blacklist = BlacklistStore(db_path)
            mutes = ForbiddenMuteStore(db_path)
            invite = InviteStore(db_path)
            verify = VerifyStore(db_path)
            group_names = GroupNameStore(db_path)
            settings = SettingStore(db_path)
            await keywords.upsert("1127665319", "你好", "你好呀")
            await welcome.set_content("1127665319", "欢迎")
            await whitelist.add("1127665319", "42")
            await whitelist.add("global", "43")
            await blacklist.add("1127665319", "44")
            await mutes.mark("1127665319", "45")
            await invite.record("1127665319", "42", "99", "invite")
            await verify.put("1127665319", "42", "123456")
            await group_names.upsert("1127665319", "测试群")
            await settings.set_value("keyword_groups", ["1127665319"])
            migrated = migrate_legacy_group_keys(db_path)
            self.assertEqual({ref.umo for ref in migrated}, {UMO})
            new_keywords = KeywordStore(db_path)
            new_welcome = WelcomeStore(db_path)
            new_whitelist = WhitelistStore(db_path)
            new_blacklist = BlacklistStore(db_path)
            new_mutes = ForbiddenMuteStore(db_path)
            new_invite = InviteStore(db_path)
            new_verify = VerifyStore(db_path)
            new_names = GroupNameStore(db_path)
            new_settings = SettingStore(db_path)
            self.assertEqual(new_keywords.find_reply(UMO, "你好"), "你好呀")
            self.assertEqual(new_welcome.get_content(UMO), "欢迎")
            self.assertTrue(new_whitelist.is_in(UMO, "42"))
            self.assertTrue(new_whitelist.is_in("global", "43"))
            self.assertTrue(new_blacklist.is_blocked(UMO, "44"))
            self.assertTrue(new_mutes.has(UMO, "45"))
            self.assertIsNotNone(new_invite.get_edge(UMO, "42"))
            self.assertEqual(new_verify.get_code(UMO, "42"), "123456")
            self.assertEqual(new_names.as_map(), {UMO: "测试群"})
            self.assertEqual(
                new_settings.load_dict()["keyword_groups"], [UMO]
            )
            self.assertEqual(migrate_legacy_group_keys(db_path), [])


class GroupRefStoreTest(unittest.IsolatedAsyncioTestCase):
    """群身份映射能跨重启取回原始群号。"""

    async def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rules.db"
            store = GroupRefStore(db_path)
            ref = SimpleNamespace(
                umo=UMO, platform_id="snowluma", adapter="aiocqhttp",
                group_id="1127665319",
            )
            await store.remember(ref)
            reloaded = GroupRefStore(db_path)
            saved = reloaded.get(UMO)
            self.assertEqual(saved.group_id, "1127665319")
            self.assertEqual(saved.platform_id, "snowluma")


class VerifyPlatformScopeTest(unittest.IsolatedAsyncioTestCase):
    """私聊交码按平台过滤，其他平台的 pending 不参与匹配。"""

    async def test_filters_other_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = VerifyStore(Path(tmp) / "rules.db")
            await store.put(UMO, "42", "123456", "snowluma")
            self.assertEqual(store.list_by_user("42", "other"), [])
            rows = store.list_by_user("42", "snowluma")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], UMO)


if __name__ == "__main__":
    unittest.main()
