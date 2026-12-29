# WebUI 群名只读 AstrBot umo_aliases，不再有插件自存和拉取接口。

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PARENT = str(ROOT.parent)
if PARENT not in sys.path:
    sys.path.insert(0, PARENT)


def install_astrbot_stubs() -> None:
    """安装最小 AstrBot 模块，让单元测试可以导入插件入口。"""
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    star = types.ModuleType("astrbot.api.star")

    class IdentityFilter:
        """把装饰器替换成不改变函数的测试装饰器。"""

        def event_message_type(self, _message_type):
            return lambda function: function

        def llm_tool(self, **_kwargs):
            return lambda function: function

    class Star:
        """测试用插件基类。"""

    class StarTools:
        @staticmethod
        def get_data_dir() -> str:
            return "."

    class Logger:
        def info(self, *_args, **_kwargs) -> None:
            return

        def debug(self, *_args, **_kwargs) -> None:
            return

        def warning(self, *_args, **_kwargs) -> None:
            return

        def error(self, *_args, **_kwargs) -> None:
            return

        def exception(self, *_args, **_kwargs) -> None:
            return

    event.AstrMessageEvent = object
    event.filter = IdentityFilter()
    star.Context = object
    star.Star = Star
    star.StarTools = StarTools
    api.logger = Logger()
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event
    sys.modules["astrbot.api.star"] = star


install_astrbot_stubs()

from astrbot_plugin_w1ndys_rules.entity.constants import PLUGIN_NAME
from astrbot_plugin_w1ndys_rules.main import RulesPlugin


class FakeContext:
    """只记录注册的 WebAPI 路由。"""

    def __init__(self) -> None:
        self.routes = []

    def register_web_api(self, path, handler, methods, desc) -> None:
        self.routes.append((path, handler, methods, desc))


class GroupNameEntryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.plugin = RulesPlugin.__new__(RulesPlugin)
        self.plugin.context = FakeContext()
        self.plugin.settings = {}

    def test_register_only_list_route(self) -> None:
        self.plugin._register_group_name_pages()
        paths = [item[0] for item in self.plugin.context.routes]
        prefix = f"/{PLUGIN_NAME}/group-name/"
        self.assertEqual(paths, [prefix + "list"])

    async def test_list_uses_host_session_aliases(self) -> None:
        class Alias:
            def __init__(self, umo, user_alias, auto_name) -> None:
                self.umo = umo
                self.user_alias = user_alias
                self.auto_name = auto_name

        class FakeDb:
            async def get_umo_aliases(self, _umos):
                return [
                    Alias("snowluma:GroupMessage:1", "", "宿主群名"),
                    Alias("snowluma:GroupMessage:2", "我的别名", "宿主群名二"),
                    Alias("snowluma:FriendMessage:3", "", "私聊"),
                ]

        self.plugin.context.get_db = lambda: FakeDb()
        self.plugin.settings = {
            "keyword_groups": ["snowluma:GroupMessage:9"],
        }
        items = await self.plugin._group_name_items()
        self.assertEqual(
            items,
            [
                {"group_id": "snowluma:GroupMessage:1", "group_name": "宿主群名"},
                {"group_id": "snowluma:GroupMessage:2", "group_name": "我的别名"},
                {"group_id": "snowluma:GroupMessage:9", "group_name": "snowluma:GroupMessage:9"},
            ],
        )

    async def test_list_falls_back_to_full_umo_without_db(self) -> None:
        self.plugin.settings = {
            "keyword_groups": ["snowluma:GroupMessage:9"],
        }
        items = await self.plugin._group_name_items()
        self.assertEqual(
            items,
            [
                {"group_id": "snowluma:GroupMessage:9", "group_name": "snowluma:GroupMessage:9"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
