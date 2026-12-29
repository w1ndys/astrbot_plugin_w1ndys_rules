# 入口层入群欢迎：只处理 group_increase 通知。

import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PARENT = str(ROOT.parent)
# 测试从仓库根的上一级导入包名 astrbot_plugin_w1ndys_rules
if PARENT not in sys.path:
    sys.path.insert(0, PARENT)


def install_astrbot_stubs() -> None:
    """安装最小 AstrBot 模块，让单元测试可以导入插件入口。"""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    star = types.ModuleType("astrbot.api.star")
    components = types.ModuleType("astrbot.api.message_components")

    class IdentityFilter:
        """把 AstrBot 装饰器替换成不改变函数的测试装饰器。"""

        class EventMessageType:
            GROUP_MESSAGE = "group"
            PRIVATE_MESSAGE = "private"

        def event_message_type(self, _message_type):
            """返回原函数。"""
            return lambda function: function

        def llm_tool(self, **_kwargs):
            """返回原函数。"""
            return lambda function: function

    class Star:
        """测试用插件基类。"""

    class StarTools:
        """测试不会调用真实数据目录。"""

        @staticmethod
        def get_data_dir() -> str:
            """返回当前目录作为兜底。"""
            return "."

    class Logger:
        """忽略入口层日志。"""

        def info(self, *_args, **_kwargs) -> None:
            """测试不输出日志。"""
            return

        def debug(self, *_args, **_kwargs) -> None:
            """测试不输出调试日志。"""
            return

        def warning(self, *_args, **_kwargs) -> None:
            """测试不输出告警日志。"""
            return

        def error(self, *_args, **_kwargs) -> None:
            """测试不输出错误日志。"""
            return

    class At:
        """记录 @。"""

        def __init__(self, **kwargs) -> None:
            self.qq = kwargs.get("qq")

    class Node:
        """记录合并转发节点，避免覆盖其它入口测试的桩。"""

        def __init__(self, content, **kwargs) -> None:
            self.content = content
            self.uin = kwargs.get("uin")
            self.name = kwargs.get("name")

    class Plain:
        """记录纯文本。"""

        def __init__(self, text, **_kwargs) -> None:
            self.text = text

    event.AstrMessageEvent = object
    event.filter = IdentityFilter()
    star.Context = object
    star.Star = Star
    star.StarTools = StarTools
    api.logger = Logger()
    components.At = At
    components.Node = Node
    components.Plain = Plain
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event
    sys.modules["astrbot.api.star"] = star
    sys.modules["astrbot.api.message_components"] = components


install_astrbot_stubs()

from astrbot_plugin_w1ndys_rules.data.invite_store import InviteStore
from astrbot_plugin_w1ndys_rules.data.group_ref_store import GroupRefStore
from astrbot_plugin_w1ndys_rules.data.verify_store import VerifyStore
from astrbot_plugin_w1ndys_rules.data.welcome_store import WelcomeStore
from astrbot_plugin_w1ndys_rules.entity.constants import (
    CFG_INVITE_GROUPS,
    CFG_VERIFY_GROUPS,
    CFG_WELCOME_GROUPS,
    CFG_WELCOME_TEXT,
    VERIFY_JOIN_MUTE_SECONDS,
)
from astrbot_plugin_w1ndys_rules.main import RulesPlugin


class FakeApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def call_action(self, action: str, **kwargs):
        self.calls.append((action, kwargs))
        # 发群消息要带回 message_id，后面撤回靠它
        if action == "send_group_msg":
            return {"message_id": 77}
        return {}


class FakeBot:
    def __init__(self) -> None:
        self.api = FakeApi()


class FakeMessage:
    def __init__(self, raw) -> None:
        self.raw_message = raw


class FakeEvent:
    def __init__(self, raw, group_id: str = "123", user_id: str = "10001") -> None:
        self.message_obj = FakeMessage(raw)
        self.group_id = group_id
        self.user_id = user_id
        self.stopped = False
        self.bot = FakeBot()
        self.sent = []

    def get_group_id(self) -> str:
        return self.group_id

    def get_sender_id(self) -> str:
        return self.user_id

    def get_self_id(self) -> str:
        return "999"

    def stop_event(self) -> None:
        self.stopped = True

    def chain_result(self, chain):
        return chain

    def plain_result(self, text: str) -> str:
        return text

    async def send(self, result):
        self.sent.append(result)
        return {"message_id": 77}


class FakeSession:
    """宿主会话对象，unique_session 开启时 session_id 会被改写成成员级。"""

    def __init__(self, platform_name, message_type, session_id) -> None:
        self.platform_name = platform_name
        self.message_type = message_type
        self.session_id = session_id

    def __str__(self) -> str:
        return f"{self.platform_name}:{self.message_type}:{self.session_id}"


class PlatformEvent(FakeEvent):
    """带平台元数据的群入群事件，验证落库用规范群 UMO。"""

    def __init__(self, raw) -> None:
        super().__init__(raw)
        self.session = FakeSession("snowluma", "GroupMessage", "member-10001")

    def get_platform_id(self) -> str:
        return "snowluma"

    def get_platform_name(self) -> str:
        return "aiocqhttp"


async def collect(agen) -> list:
    """收完入口返回值。欢迎改成直接 send 后，入群处理是普通协程。"""
    items = []
    # 没有 yield 就不是异步生成器，async for 会直接报错
    if not hasattr(agen, "__aiter__"):
        await agen
        return items
    async for item in agen:
        items.append(item)
    return items


async def drive_stopped(event, agen) -> list:
    """按 AstrBot 调度器跑：事件已停时，yield 之后不再恢复处理器。"""
    items = []
    # 直接 send 后整段会跑完，禁言和验证码不会被中途截断
    if not hasattr(agen, "__aiter__"):
        await agen
        return items
    async for item in agen:
        items.append(item)
        # 框架看到 stop 就关掉生成器，yield 后面的禁言和验证码不会执行
        if event.stopped:
            await agen.aclose()
            break
    return items


class WelcomeSendEntryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_path = Path(self._tmp.name) / "rules.db"
        self.plugin = RulesPlugin.__new__(RulesPlugin)
        self.plugin.verify = VerifyStore(db_path)
        self.plugin.invite = InviteStore(db_path)
        self.plugin.welcome = WelcomeStore(db_path)
        self.plugin.settings = {}


    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_increase_sends_at_and_text(self) -> None:
        """只开欢迎语时入群也不发群消息，欢迎语等通过后再私聊。"""
        self.plugin.settings = {
            CFG_WELCOME_GROUPS: ["123"],
            CFG_WELCOME_TEXT: "请先看群规",
        }

        event = FakeEvent({"notice_type": "group_increase"})
        yielded = await drive_stopped(event, self.plugin.on_group_increase(event))
        self.assertTrue(event.stopped)
        self.assertEqual(yielded, [])
        self.assertEqual(event.sent, [])

    async def test_increase_off_is_silent(self) -> None:
        event = FakeEvent({"notice_type": "group_increase"})
        sent = await collect(self.plugin.on_group_increase(event))
        self.assertTrue(event.stopped)
        self.assertEqual(sent, [])
        self.assertEqual(event.sent, [])

    async def test_plain_group_message_ignored(self) -> None:
        self.plugin.settings = {CFG_WELCOME_GROUPS: ["123"]}

        event = FakeEvent({"post_type": "message"})
        sent = await collect(self.plugin.on_group_increase(event))
        self.assertFalse(event.stopped)
        self.assertEqual(sent, [])
        self.assertEqual(event.sent, [])

    async def test_increase_without_saved_text_uses_default(self) -> None:
        self.plugin.settings = {CFG_WELCOME_GROUPS: ["123"]}

        event = FakeEvent({"notice_type": "group_increase"})
        yielded = await drive_stopped(event, self.plugin.on_group_increase(event))
        # 没有通过验证就不再发默认句，群里保持安静
        self.assertEqual(yielded, [])
        self.assertEqual(event.sent, [])

    async def test_increase_verify_only_sends_code(self) -> None:
        self.plugin.settings = {CFG_VERIFY_GROUPS: ["123"]}

        event = FakeEvent({"notice_type": "group_increase"})
        sent = await collect(self.plugin.on_group_increase(event))
        code = self.plugin.verify.get_code("123", "10001")
        self.assertTrue(code)
        self.assertEqual(sent, [])
        self.assertEqual(
            self.plugin.verify.get_prompt_message_id("123", "10001"), "77"
        )
        self.assertEqual(
            event.bot.api.calls[0],
            (
                "set_group_ban",
                {
                    "group_id": 123,
                    "user_id": 10001,
                    "duration": VERIFY_JOIN_MUTE_SECONDS,
                },
            ),
        )
        self.assertEqual(event.bot.api.calls[1][0], "send_group_msg")
        self.assertIn(code, str(event.bot.api.calls[1][1]["message"]))
        self.assertIn("私聊", str(event.bot.api.calls[1][1]["message"]))

    async def test_increase_verify_stores_session_id(self) -> None:
        """入群验证按群会话 ID 落库，禁言仍用适配器原始群号。"""
        umo = "snowluma:GroupMessage:123"
        self.plugin.group_refs = GroupRefStore(Path(self._tmp.name) / "refs.db")
        self.plugin.settings = {CFG_VERIFY_GROUPS: [umo]}
        event = PlatformEvent({"notice_type": "group_increase"})
        await collect(self.plugin.on_group_increase(event))
        self.assertTrue(self.plugin.verify.get_code(umo, "10001"))
        self.assertFalse(self.plugin.verify.get_code("123", "10001"))
        self.assertEqual(self.plugin.group_refs.get(umo).group_id, "123")
        self.assertEqual(event.bot.api.calls[0][1]["group_id"], 123)
        self.assertEqual(event.bot.api.calls[1][0], "send_group_msg")
        self.assertEqual(event.bot.api.calls[1][1]["group_id"], 123)

    async def test_increase_welcome_and_verify_are_separate(self) -> None:
        self.plugin.settings = {
            CFG_WELCOME_GROUPS: ["123"],
            CFG_VERIFY_GROUPS: ["123"],
            CFG_WELCOME_TEXT: "请先看群规",
        }

        event = FakeEvent({"notice_type": "group_increase"})
        yielded = await drive_stopped(event, self.plugin.on_group_increase(event))
        code = self.plugin.verify.get_code("123", "10001")
        # 入群不再发欢迎语；调度器在 yield 处停掉时，后面的禁言和验证码仍要发生
        self.assertEqual(yielded, [])
        self.assertEqual(event.sent, [])
        self.assertEqual(
            event.bot.api.calls[0],
            (
                "set_group_ban",
                {
                    "group_id": 123,
                    "user_id": 10001,
                    "duration": VERIFY_JOIN_MUTE_SECONDS,
                },
            ),
        )
        self.assertEqual(event.bot.api.calls[1][0], "send_group_msg")
        prompt = str(event.bot.api.calls[1][1]["message"])
        self.assertIn(code, prompt)
        self.assertNotIn("请先看群规", prompt)
        self.assertTrue(self.plugin.verify.get_prompt_message_id("123", "10001"))

    async def test_decrease_drops_pending_and_recalls(self) -> None:
        await self.plugin.verify.put("123", "10001", "123456")
        await self.plugin.verify.set_prompt_message_id("123", "10001", "77")
        event = FakeEvent({"notice_type": "group_decrease"})
        await self.plugin.on_group_decrease(event)
        self.assertTrue(event.stopped)
        self.assertEqual(self.plugin.verify.get_code("123", "10001"), "")
        self.assertEqual(event.bot.api.calls, [("delete_msg", {"message_id": 77})])

    async def test_decrease_ignores_plain_message(self) -> None:
        await self.plugin.verify.put("123", "10001", "123456")
        event = FakeEvent({"post_type": "message"})
        await self.plugin.on_group_decrease(event)
        self.assertFalse(event.stopped)
        self.assertEqual(self.plugin.verify.get_code("123", "10001"), "123456")

    async def test_admin_unmute_passes_pending(self) -> None:
        await self.plugin.verify.put("123", "10001", "123456")
        event = FakeEvent(
            {
                "notice_type": "group_ban",
                "sub_type": "lift_ban",
                "operator_id": "10086",
            }
        )
        sent = await collect(self.plugin.on_group_unmute(event))
        self.assertTrue(event.stopped)
        self.assertEqual(sent, ["已通过人机验证。"])
        self.assertEqual(self.plugin.verify.get_code("123", "10001"), "")

    async def test_bot_unmute_does_not_pass(self) -> None:
        await self.plugin.verify.put("123", "10001", "123456")
        event = FakeEvent(
            {
                "notice_type": "group_ban",
                "sub_type": "lift_ban",
                "operator_id": "999",
            }
        )
        sent = await collect(self.plugin.on_group_unmute(event))
        self.assertFalse(event.stopped)
        self.assertEqual(sent, [])
        self.assertEqual(self.plugin.verify.get_code("123", "10001"), "123456")

    async def test_increase_records_invite_edge(self) -> None:
        self.plugin.settings = {CFG_INVITE_GROUPS: ["123"]}

        event = FakeEvent(
            {
                "notice_type": "group_increase",
                "sub_type": "invite",
                "operator_id": "10086",
            }
        )
        await collect(self.plugin.on_group_increase(event))
        edge = self.plugin.invite.get_edge("123", "10001")
        self.assertIsNotNone(edge)
        self.assertEqual(edge.inviter_id, "10086")
        self.assertEqual(edge.sub_type, "invite")

    async def test_admin_unmute_sends_welcome_in_group(self) -> None:
        """管理员群内解禁视为通过：群里先发这一群的欢迎语，再报通过句。"""
        self.plugin.settings = {
            CFG_WELCOME_GROUPS: ["123"],
            CFG_VERIFY_GROUPS: ["123"],
            CFG_WELCOME_TEXT: "请先看群规",
        }
        await self.plugin.verify.put("123", "10001", "123456")
        event = FakeEvent(
            {
                "notice_type": "group_ban",
                "sub_type": "lift_ban",
                "operator_id": "10086",
            }
        )
        sent = await collect(self.plugin.on_group_unmute(event))
        self.assertEqual(len(sent), 2)
        # 第一条是 @ 加欢迎语，第二条才是通过句
        self.assertEqual(sent[0][0].qq, "10001")
        self.assertIn("请先看群规", sent[0][1].text)
        self.assertEqual(sent[1], "已通过人机验证。")
        actions = [name for name, _kwargs in event.bot.api.calls]
        self.assertNotIn("send_private_msg", actions)
        self.assertEqual(self.plugin.verify.get_code("123", "10001"), "")
