# 入口层：向 AstrBot 注册群消息监听、关键词/违禁配置工具，以及违禁词测试页。
#
# 群员命中关键词由代码直接回复，不经过模型；回复完拦住事件，
# 模型不会再在后面补一句。关键词增删改查只走插件 Pages。


# 违禁词测试只走插件 Pages，不经 QQ，也不撤回、禁言、发飞书。
#
# 匹配用的是 AstrBot 解析出来的纯文本 event.message_str，不是 OneBot 原始
# raw_message。旧机器人比的是 raw_message，带 @ 或图片的消息会带上 CQ 码，
# 这里改为只比文本段，行为和旧机器人不完全一样。
#
# 陷阱：AstrBot 在唤醒检查阶段会把唤醒前缀从 message_str 开头剥掉，
# 所以「卷卷关键词测试」到这里时已经是「关键词测试」。关键词本身不能以
# 唤醒前缀开头，否则永远匹配不到（business/keyword_admin.py 里已经拦下）。
#
# 本层只做「取群号 → 交给业务层 → 把文本返回」，判断与落库都在 business/。

import asyncio
import base64
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .business.admin_command import handle_admin_command
from .business.blacklist_admin import (
    REJECT_MESSAGE as BLACKLIST_REJECT,
)
from .business.blacklist_admin import (
    add_user,
    delete_user,
    list_users,
)
from .business.debug_payload import inspect_payload
from .business.env_notice import missing_packages, notice_text
from .business.forbidden_action import call_result
from .business.forbidden_backfill import (
    backfill_group,
    backfill_message,
    pending_backfill_groups,
)
from .business.forbidden_forward import resolve_audit_text
from .business.forbidden_handle import handle_forbidden_message
from .business.forbidden_image import (
    inspect_uploaded_image,
    message_has_image,
    plan_image_test,
)
from .business.forbidden_judge import (
    complete_yes_no,
    plan_forbidden_test,
    test_result_payload,
)
from .business.forbidden_log_page import get_log, list_logs
from .business.forbidden_trigger_page import (
    list_triggers,
    remove_trigger,
    save_trigger,
)
from .business.group_card import handle_group_card
from .business.group_session import build_group_umo, is_group_umo, resolve_group_ref
from .business.group_name_page import (
    pull_group_names,
    save_group_names,
)
from .business.invite_query import show_downline, show_upline
from .business.invite_record import record_join
from .business.invite_tree import list_edges_page, search_trees
from .business.keyword_page import list_keywords, remove_keyword, save_keyword
from .business.keyword_reply import pick_reply
from .business.settings_page import get_settings, save_settings
from .business.verify_action import (
    mute_user,
    recall_message_id,
    send_private_plain,
    send_verify_prompt,
    unmute_user,
)
from .business.verify_admin import pass_user, reject_user, scan_users
from .business.verify_handle import PASS_REPLY, handle_verify_private
from .business.verify_join import start_pending
from .business.verify_leave import drop_pending, is_group_decrease
from .business.verify_remind import send_due_remind
from .business.verify_unmute import is_admin_unmute
from .business.welcome_page import list_welcomes, remove_welcome, save_welcome
from .business.welcome_send import is_group_increase, pick_welcome
from .business.whitelist import (
    add_blacklist,
    add_whitelist,
    pardon_forbidden_mute,
    remove_blacklist,
    remove_whitelist,
)
from .data.blacklist_store import BlacklistStore
from .data.forbidden_log_store import ForbiddenLogStore
from .data.forbidden_mute_store import ForbiddenMuteStore
from .data.forbidden_store import ForbiddenStore
from .data.group_name_store import GroupNameStore
from .data.group_migration import migrate_legacy_group_keys
from .data.group_ref_store import GroupRefStore
from .data.invite_store import InviteStore
from .data.keyword_store import KeywordStore
from .data.setting_store import SettingStore
from .data.verify_store import VerifyStore
from .data.welcome_store import WelcomeStore
from .data.whitelist_store import WhitelistStore
from .entity.constants import (
    BLACKLIST_GLOBAL_SCOPE,
    BLACKLIST_LIST_LIMIT,
    DB_FILE_NAME,
    ENV_NOTICE_MAX_TRIES,
    ENV_NOTICE_WAIT_SECONDS,
    IMAGE_TEST_MAX_BYTES,
    PLUGIN_NAME,
    VERIFY_JOIN_MUTE_SECONDS,
    VERIFY_REMIND_TICK_SECONDS,
)
from .entity.group_session import GroupRef


class RulesPlugin(Star):
    """AstrBot 群规插件。关键词、违禁词、欢迎语和入群验证由本插件处理。"""

    def __init__(self, context: Context, config=None) -> None:
        super().__init__(context)
        # 群名单和全局欢迎语走 WebUI；本群覆盖文案、触发词进数据库。


        self.config = config
        db_path = Path(StarTools.get_data_dir()) / DB_FILE_NAME
        # 旧库先按群号迁移到 snowluma 群会话 ID，后续各表启动读到的就是新键
        migrated = migrate_legacy_group_keys(db_path)
        self.group_refs = GroupRefStore(db_path)
        for ref in migrated:
            self.group_refs.remember_sync(ref)
        # 有旧数据迁出时打一条汇总，方便部署后核对
        if migrated:
            logger.info("[群管] 已把 %s 个旧群号迁成会话 ID", len(migrated))
        self.keywords = KeywordStore(db_path)
        self.forbidden = ForbiddenStore(db_path)
        self.forbidden_logs = ForbiddenLogStore(db_path)
        self.verify = VerifyStore(db_path)
        self.invite = InviteStore(db_path)
        # 升级后第一次启动会清掉旧的审批入群记录，有删除才提示
        if self.invite.dropped_approved:
            logger.info(
                "[群管] 清掉 %s 条审批入群邀请记录", self.invite.dropped_approved
            )
        self.blacklist = BlacklistStore(db_path)
        self.whitelist = WhitelistStore(db_path)
        self.welcome = WelcomeStore(db_path)
        self.group_names = GroupNameStore(db_path)
        self.forbidden_mutes = ForbiddenMuteStore(db_path)
        # 配置改存库：空表才从 schema 导入一次，之后热路径只读 self.settings
        self.setting_store = SettingStore(db_path)
        self.setting_store.import_if_empty(get_settings(config))
        # 首次从 schema 导入的旧名单也要迁成群会话 ID，再读内存快照
        extra = migrate_legacy_group_keys(db_path)
        for ref in extra:
            self.group_refs.remember_sync(ref)
        self.settings = self.setting_store.load_dict()
        # 提醒循环没有真实事件，发群消息要用这里记下的 OneBot。
        self._onebot = None
        # 多平台时按平台实例 ID 记住各自的 OneBot 客户端
        self._bots: dict[str, object] = {}
        self._remind_task = None
        # 环境提醒任务：缺依赖时等平台起来再私聊管理员。
        self._env_notice_task = None
        self._start_remind_loop()
        self._register_forbidden_page()
        self._register_keyword_pages()
        self._register_welcome_pages()
        self._register_trigger_pages()
        self._register_log_pages()
        self._register_settings_pages()
        self._register_group_name_pages()
        self._register_invite_pages()
        logger.info("[群管] 群规业务库已载入内存：%s", db_path)

    def _start_remind_loop(self) -> None:
        """在当前事件循环挂一条扫 pending 的任务。没有循环就先不挂。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 测试或过早加载时还没有事件循环，先不挂
            return
        self._remind_task = loop.create_task(self._remind_loop())

    async def _remind_loop(self) -> None:
        """约每 20 秒扫一次到期 pending。热重载时由 terminate 取消。"""
        while True:
            await asyncio.sleep(VERIFY_REMIND_TICK_SECONDS)
            try:
                await self._tick_reminds()
            except asyncio.CancelledError:
                # 热重载要停循环，不能吞掉取消
                raise
            except Exception:  # noqa: BLE001 - 单次扫失败不能把循环打死
                # 这一拍出错，下一拍再扫，避免一人坏数据停掉全部提醒
                logger.exception("[群管] 扫验证提醒失败")
                continue

    async def _tick_reminds(self, now_ts: int = 0) -> None:
        """扫到期的人，发新码并撤回上一条。没有 bot 就等下次事件再记。"""
        # 测试可以传入固定时间；线上用当前 unix 秒
        if now_ts <= 0:
            now_ts = int(time.time())
        for group_key, user_id in self.verify.list_due(now_ts):
            raw_group, bot = self._reminder_target(group_key)
            # 找不到平台客户端或原始群号就没法发提醒
            if bot is None or not raw_group:
                continue
            event = _BotEvent(bot, raw_group)
            try:
                await send_due_remind(
                    self.verify, event, group_key, user_id, now_ts
                )
            except Exception:  # noqa: BLE001 - 一个人失败不影响别人
                # 这个人这一拍跳过，其余到期的人继续发
                logger.exception("[群管] 给 %s/%s 发验证提醒失败", group_key, user_id)
                continue

    def _remember_bot(self, event: object) -> None:
        """把当前事件上的 OneBot 留下来给提醒循环用。"""
        bot = getattr(event, "bot", None)
        # 残缺事件没有 bot，不能覆盖已记下的
        if bot is None:
            return
        self._onebot = bot
        # 按平台实例记一份，多适配器时提醒和回补要各找各的客户端
        platform_id = _event_text(event, "get_platform_id")
        if platform_id:
            bots = getattr(self, "_bots", None)
            # 旧测试桩没建字典时补一个
            if bots is None:
                self._bots = {}
                bots = self._bots
            bots[platform_id] = bot

    async def _remember_group(self, event: object) -> GroupRef | None:
        """解析并记住群会话身份，给后台提醒和日志回补留原始群号。"""
        ref = resolve_group_ref(event)
        # 测试桩没有平台标识或宿主会话，交给入口回退原始群号
        if ref is None:
            return None
        store = getattr(self, "group_refs", None)
        # 旧测试桩没建映射表时只返回解析结果
        if store is not None:
            await store.remember(ref)
        return ref

    def _raw_group_of(self, group_key: str) -> str:
        """按群会话 ID 取原始群号，找不到返回空串。"""
        store = getattr(self, "group_refs", None)
        # 旧测试桩没有映射表
        if store is None:
            return ""
        ref = store.get(group_key)
        # 没记录过这个群就没有原始群号
        if ref is None:
            return ""
        return ref.group_id

    def _bot_for_platform(self, platform_id: str) -> object | None:
        """按平台实例 ID 找 OneBot 客户端，找不到回退最近记下的那个。"""
        bots = getattr(self, "_bots", None) or {}
        # 群事件已经见过这个平台，直接用记下的客户端
        if platform_id and bots.get(platform_id) is not None:
            return bots[platform_id]
        manager = getattr(getattr(self, "context", None), "platform_manager", None)
        insts = getattr(manager, "platform_insts", None) or []
        for platform in insts:
            meta_getter = getattr(platform, "meta", None)
            meta = meta_getter() if callable(meta_getter) else getattr(platform, "metadata", None)
            # 平台实例 ID 对不上就不是这个客户端
            if str(getattr(meta, "id", "") or "") != platform_id:
                continue
            client = _onebot_client_of(platform)
            # 这个平台不是 OneBot，换下一个
            if client is None:
                return None
            self._bots = bots
            bots[platform_id] = client
            self._onebot = client
            return client
        return getattr(self, "_onebot", None)

    def _reminder_target(self, group_key: str) -> tuple[str, object | None]:
        """给到期群找 OneBot 客户端和原始群号。"""
        store = getattr(self, "group_refs", None)
        ref = store.get(group_key) if store is not None else None
        # 有映射就按平台找客户端，原始群号用映射里的
        if ref is not None:
            return ref.group_id, self._bot_for_platform(ref.platform_id)
        # 旧测试桩或还没映射的旧行：数字键当原始群号用，客户端回退最近记下的
        if group_key.isdigit():
            return group_key, getattr(self, "_onebot", None)
        return "", None

    def _ensure_onebot(self) -> object:
        """已记下的优先；没有就从平台适配器取，给 Pages 拉取用。"""
        bot = self._onebot
        # 群消息已经记过，直接用
        if bot is not None:
            return bot
        bot = self._onebot_from_context()
        # 适配器也没有，Pages 只能报还没 bot
        if bot is None:
            return None
        self._onebot = bot
        return bot

    def _onebot_from_context(self) -> object:
        """从已加载的平台实例里找能调 OneBot 的客户端。"""
        manager = getattr(self.context, "platform_manager", None)
        insts = getattr(manager, "platform_insts", None)
        # 旧 AstrBot 或还没挂平台
        if not insts:
            return None
        for platform in insts:
            client = _onebot_client_of(platform)
            # 第一个能调的就用，多 QQ 适配器不挑
            if client is not None:
                return client
        return None


    async def initialize(self) -> None:
        """插件激活时体检视觉依赖。缺东西就私聊管理员，只提醒不自动装。"""
        missing = missing_packages()
        # 依赖齐全，不用打扰管理员
        if not missing:
            return
        admins = _admin_ids(self.context)
        # 没有可私聊的管理员（默认占位不是 QQ 号）就只留日志
        if not admins:
            logger.warning("[群管] 视觉依赖缺 %s，但没有可私聊的管理员", missing)
            return
        text = notice_text(missing)
        # 插件加载时平台适配器还没起来，挂任务等它，别把加载堵住
        loop = asyncio.get_running_loop()
        self._env_notice_task = loop.create_task(self._send_env_notice(admins, text))

    async def _send_env_notice(self, admins: list, text: str) -> None:
        """等平台适配器起来后私聊每位管理员。等不到就记日志放弃。"""
        for _ in range(ENV_NOTICE_MAX_TRIES):
            bot = self._onebot_from_context()
            # 平台还没起来，隔一会儿再看
            if bot is None:
                await asyncio.sleep(ENV_NOTICE_WAIT_SECONDS)
                continue
            event = _BotEvent(bot)
            for admin in admins:
                await send_private_plain(event, admin, text)
            return
        logger.warning("[群管] 等不到平台适配器，视觉依赖提醒没发出去")

    async def _cancel_background_task(self, task) -> None:
        """取消一个后台任务并等它停。没挂上就什么都不做。"""
        # 还没挂任务
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return

    async def terminate(self) -> None:
        """热重载或卸载时取消提醒循环和环境提醒任务，避免旧任务继续发。"""
        await self._cancel_background_task(self._remind_task)
        await self._cancel_background_task(self._env_notice_task)

    def _register_forbidden_page(self) -> None:
        """注册违禁词和图片检测的 WebUI 测试接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/forbidden/test",
            self.page_forbidden_test,
            ["POST"],
            "违禁词测试",
        )
        register(
            f"/{PLUGIN_NAME}/forbidden/image-test",
            self.page_forbidden_image_test,
            ["POST"],
            "图片检测测试",
        )

    async def page_forbidden_test(self):
        """WebUI 测试：触发词门槛 + 当前提供商判断。不发 QQ，不处置。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出 text
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        kind = str(payload.get("kind") or "text")
        text = str(payload.get("text") or "")
        # 二维码试跑只认解码层，不认描述
        if kind == "qr":
            plan = plan_image_test(
                self.settings, text, bool(payload.get("qr_found")), self.forbidden
            )
        # 图片转写过触发词再送模型
        elif kind == "transcript":
            plan = plan_image_test(self.settings, text, False, self.forbidden)
        else:
            plan = plan_forbidden_test(self.settings, self.forbidden, text)
        # 没到模型这一步，直接把原因回给页面
        if plan.status != "ready":
            return json_response(test_result_payload(plan, "skip"))
        provider = await self._using_provider()
        # 没配对话模型就测不了
        if provider is None:
            return json_response(
                {
                    "status": "fail",
                    "trigger": plan.trigger,
                    "message": "当前没有可用的对话提供商。",
                    "reason": "",
                }
            )
        judged = await complete_yes_no(provider, plan.system, plan.user)
        return json_response(
            test_result_payload(plan, judged.verdict, judged.reason)
        )

    async def page_forbidden_image_test(self):
        """WebUI 图片检测测试：上传字节过本机二维码和 OCR。不处置、不写日志。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出 image_base64
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        # 请求体里的 qr_found 一律不用：结论只认本机解码
        data = _decode_image_base64(payload.get("image_base64"))
        # 坏 base64 或解码后超 8MB 都不启动引擎，按坏请求回给页面
        if data is None:
            return error_response(
                "image_base64 不是合法 base64，或解码后超过 8MB",
                status_code=400,
            )
        result = await inspect_uploaded_image(
            self.settings,
            self.forbidden,
            data,
            get_provider=self._using_provider,
        )
        return json_response(result)

    def _register_keyword_pages(self) -> None:
        """注册关键词表接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/keyword/list",
            self.page_keyword_list,
            ["POST"],
            "关键词列表",
        )
        register(
            f"/{PLUGIN_NAME}/keyword/save",
            self.page_keyword_save,
            ["POST"],
            "保存关键词",
        )
        register(
            f"/{PLUGIN_NAME}/keyword/delete",
            self.page_keyword_delete,
            ["POST"],
            "删除关键词",
        )

    async def page_keyword_list(self):
        """WebUI：按群号过滤后分页列出关键词。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出筛选条件
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        return json_response(list_keywords(self.keywords, payload))

    async def page_keyword_save(self):
        """WebUI：写入或覆盖一条关键词。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出要保存的字段
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await save_keyword(self.context, self.keywords, payload)
        # 校验失败用 400，页面直接展示原因
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    async def page_keyword_delete(self):
        """WebUI：删除一条关键词。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出主键
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await remove_keyword(self.keywords, payload)
        # 没这条或字段空用 400
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    def _register_welcome_pages(self) -> None:
        """注册欢迎语表接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/welcome/list",
            self.page_welcome_list,
            ["POST"],
            "欢迎语列表",
        )
        register(
            f"/{PLUGIN_NAME}/welcome/save",
            self.page_welcome_save,
            ["POST"],
            "保存欢迎语",
        )
        register(
            f"/{PLUGIN_NAME}/welcome/delete",
            self.page_welcome_delete,
            ["POST"],
            "删除欢迎语",
        )

    async def page_welcome_list(self):
        """Pages：按群号过滤后分页列出欢迎语覆盖。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出筛选条件
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        return json_response(list_welcomes(self.welcome, payload))

    async def page_welcome_save(self):
        """Pages：写入或覆盖一条欢迎语。空文案关闭本群。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出要保存的字段
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await save_welcome(self.welcome, payload)
        # 校验失败用 400，页面直接展示原因
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    async def page_welcome_delete(self):
        """Pages：删除本群独立配置，改回继承全局。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出主键
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await remove_welcome(self.welcome, payload)
        # 没这行或字段空用 400
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    def _register_trigger_pages(self) -> None:
        """注册违禁触发词表接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/forbidden-trigger/list",
            self.page_trigger_list,
            ["POST"],
            "违禁触发词列表",
        )
        register(
            f"/{PLUGIN_NAME}/forbidden-trigger/save",
            self.page_trigger_save,
            ["POST"],
            "保存违禁触发词",
        )
        register(
            f"/{PLUGIN_NAME}/forbidden-trigger/delete",
            self.page_trigger_delete,
            ["POST"],
            "删除违禁触发词",
        )

    async def page_trigger_list(self):
        """WebUI：分页列出全局触发词。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出筛选条件
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        return json_response(list_triggers(self.forbidden, payload))

    async def page_trigger_save(self):
        """WebUI：新增或修改一条全局触发词。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出要保存的字段
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await save_trigger(self.forbidden, payload)
        # 校验失败用 400，页面直接展示原因
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    async def page_trigger_delete(self):
        """WebUI：删除一条全局触发词。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出主键
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await remove_trigger(self.forbidden, payload)
        # 没这条或字段空用 400
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    def _register_log_pages(self) -> None:
        """注册违禁日志和名单接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/forbidden-log/list",
            self.page_forbidden_log_list,
            ["POST"],
            "违禁日志列表",
        )
        register(
            f"/{PLUGIN_NAME}/forbidden-log/get",
            self.page_forbidden_log_get,
            ["POST"],
            "违禁日志详情",
        )

        register(
            f"/{PLUGIN_NAME}/forbidden-log/backfill-nicknames",
            self.page_forbidden_log_backfill,
            ["POST"],
            "回补违禁日志群昵称",
        )
        register(
            f"/{PLUGIN_NAME}/whitelist/add",
            self.page_whitelist_add,
            ["POST"],
            "加入白名单",
        )
        register(
            f"/{PLUGIN_NAME}/whitelist/remove",
            self.page_whitelist_remove,
            ["POST"],
            "移出白名单",
        )
        register(
            f"/{PLUGIN_NAME}/blacklist/add",
            self.page_blacklist_add,
            ["POST"],
            "加入黑名单",
        )
        register(
            f"/{PLUGIN_NAME}/blacklist/remove",
            self.page_blacklist_remove,
            ["POST"],
            "移出黑名单",
        )

    async def page_forbidden_log_list(self):
        """WebUI：按群、成员、原因过滤后分页列出日志。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出筛选条件
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        return json_response(
            list_logs(
                self.forbidden_logs,
                payload,
                whitelist=self.whitelist,
                blacklist=self.blacklist,
            )
        )

    async def page_forbidden_log_get(self):
        """WebUI：按 id 取一条原文。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出 id
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, result = get_log(
            self.forbidden_logs,
            payload,
            whitelist=self.whitelist,
            blacklist=self.blacklist,
        )
        # 没有这条用 404
        if not ok:
            return error_response(str(result), status_code=404)
        return json_response(result)

    async def page_forbidden_log_backfill(self):
        """WebUI：把空群昵称按当前群成员资料补一次。不在插件启动时跑。"""
        from astrbot.api.web import error_response, json_response

        groups = pending_backfill_groups(self.forbidden_logs)
        # 没有空昵称日志，不必碰 OneBot
        if not groups:
            return json_response(
                {"message": backfill_message(0, []), "updated": 0, "failed": []}
            )
        bot = self._ensure_onebot()
        # 没有 OneBot 整次失败，已有日志保持原样
        if bot is None:
            return error_response(
                "还没有 OneBot，等机器人进过群后再拉。", status_code=400
            )
        updated, failed = await self._backfill_groups(bot, groups)
        return json_response(
            {
                "message": backfill_message(updated, failed),
                "updated": updated,
                "failed": failed,
            }
        )

    async def _backfill_groups(self, bot: object, groups: list) -> tuple:
        """逐群拉成员资料再回补。某一群失败只记下来，其余群继续。"""
        updated = 0
        failed = []
        for group_key in groups:
            store = getattr(self, "group_refs", None)
            ref = store.get(group_key) if store is not None else None
            # 会话 ID 有映射就能拿到原始群号，旧数字键当原始群号兜底
            raw_group = ref.group_id if ref is not None else group_key
            number = _group_number(raw_group)
            # 群号不是数字，协议端拉不了这一群
            if number is None:
                failed.append(
                    {"group_id": group_key, "reason": "找不到这个群的原始群号。"}
                )
                continue
            target_bot = bot
            # 多平台时按会话所属平台选客户端
            if ref is not None:
                target_bot = self._bot_for_platform(ref.platform_id) or bot
            # 平台客户端都没有就没法拉成员
            if target_bot is None:
                failed.append(
                    {"group_id": group_key, "reason": "没有可用的 OneBot 客户端。"}
                )
                continue
            raw = await call_result(
                _BotEvent(target_bot), "get_group_member_list", group_id=number
            )
            # 这一群拉不到，成员昵称保持空，继续下一群
            if raw is None:
                failed.append(
                    {"group_id": group_key, "reason": "群成员资料拉取失败。"}
                )
                continue
            updated += await backfill_group(self.forbidden_logs, group_key, raw)
        return updated, failed

    async def page_whitelist_add(self):
        """WebUI：把日志行上的人加入本群或全局白名单。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出群号和 QQ
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, result = await add_whitelist(self.whitelist, self.blacklist, payload)
        # 号码不合法或范围不对用 400，页面直接展示原因
        if not ok:
            return error_response(str(result), status_code=400)
        return json_response(result)

    async def page_whitelist_remove(self):
        """WebUI：把日志行上的人移出本群或全局白名单。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出群号和 QQ
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, result = await remove_whitelist(self.whitelist, self.blacklist, payload)
        # 本来就不在这一张名单里用 400
        if not ok:
            return error_response(str(result), status_code=400)
        return json_response(result)

    async def page_blacklist_add(self):
        """WebUI：把日志行上的人加入本群或全局黑名单。拉黑不踢人。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出群号和 QQ
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, result = await add_blacklist(self.whitelist, self.blacklist, payload)
        # 号码不合法或范围不对用 400，页面直接展示原因
        if not ok:
            return error_response(str(result), status_code=400)
        return json_response(result)

    async def page_blacklist_remove(self):
        """WebUI：把日志行上的人移出本群或全局黑名单。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出群号和 QQ
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, result = await remove_blacklist(self.whitelist, self.blacklist, payload)
        # 本来就不在这一张名单里用 400
        if not ok:
            return error_response(str(result), status_code=400)
        return json_response(result)

    def _register_settings_pages(self) -> None:
        """注册全局配置接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/settings/get",
            self.page_settings_get,
            ["POST"],
            "读取非密钥全局配置",
        )
        register(
            f"/{PLUGIN_NAME}/settings/save",
            self.page_settings_save,
            ["POST"],
            "写回非密钥全局配置",
        )

    async def page_settings_get(self):
        """WebUI：读当前配置。值来自 rules.db 的 plugin_setting。"""
        from astrbot.api.web import json_response

        return json_response(self.settings)

    async def page_settings_save(self):
        """WebUI：把带上的字段写回 plugin_setting。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就写不回去
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await save_settings(self.setting_store, payload)
        # 校验失败用 400
        if not ok:
            return error_response(message, status_code=400)
        # 保存成功后热路径立刻按新值跑
        self.settings = self.setting_store.load_dict()
        return json_response({"message": message})

    def _register_group_name_pages(self) -> None:
        """注册群名映射接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/group-name/list",
            self.page_group_name_list,
            ["POST"],
            "读取群名映射",
        )
        register(
            f"/{PLUGIN_NAME}/group-name/pull",
            self.page_group_name_pull,
            ["POST"],
            "从 OneBot 拉取群名",
        )
        register(
            f"/{PLUGIN_NAME}/group-name/save",
            self.page_group_name_save,
            ["POST"],
            "保存群名映射",
        )

    async def page_group_name_list(self):
        """WebUI：合并宿主会话名称和插件保存的群名，键是群会话 ID。"""
        from astrbot.api.web import json_response

        items = await self._group_name_items()
        return json_response({"items": items})

    async def page_group_name_pull(self):
        """WebUI：调一次 get_group_list，不写库。"""
        from astrbot.api.web import error_response, json_response

        ok, result = await self._pull_group_names()
        # 没 bot 或协议失败用 400，页面展示原因
        if not ok:
            return error_response(str(result), status_code=400)
        return json_response(result)

    async def page_group_name_save(self):
        """WebUI：把草稿 upsert 进映射表。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就写不回去
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, message = await save_group_names(self.group_names, payload)
        # 校验失败用 400
        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    async def _pull_group_names(self) -> tuple:
        """遍历 OneBot 平台实例拉群列表，把群号换成各平台的群会话 ID。"""
        targets = self._onebot_platform_targets()
        # 适配器也没有，页面只能等机器人上线
        if not targets:
            return False, "还没有 OneBot，等机器人进过群后再拉。"
        items = []
        any_ok = False
        for platform_id, bot in targets:
            raw = await call_result(_BotEvent(bot), "get_group_list")
            # 一个平台失败不影响其他平台
            if raw is None:
                continue
            any_ok = True
            result = pull_group_names(raw)
            for item in result.get("items", []):
                umo = build_group_umo(platform_id, str(item.get("group_id") or ""))
                items.append({"group_id": umo, "group_name": item.get("group_name", "")})
        # 所有平台都拉不到就报失败
        if not any_ok:
            return False, "拉取群列表失败。"
        return True, {"items": items}

    def _onebot_platform_targets(self) -> list[tuple[str, object]]:
        """列出所有能调 OneBot 的平台实例及其实例 ID。"""
        targets = []
        manager = getattr(getattr(self, "context", None), "platform_manager", None)
        insts = getattr(manager, "platform_insts", None) or []
        for platform in insts:
            client = _onebot_client_of(platform)
            # 不是 OneBot 的平台不拉群列表
            if client is None:
                continue
            meta_getter = getattr(platform, "meta", None)
            meta = meta_getter() if callable(meta_getter) else getattr(platform, "metadata", None)
            platform_id = str(getattr(meta, "id", "") or "snowluma")
            # 页面拉取成功后也记下客户端，后续回补可直接复用
            if getattr(self, "_onebot", None) is None:
                self._onebot = client
            targets.append((platform_id, client))
        # 旧测试桩只挂了 _onebot，没有平台实例列表
        if not targets and getattr(self, "_onebot", None) is not None:
            targets.append(("snowluma", self._onebot))
        return targets

    async def _group_name_items(self) -> list[dict]:
        """群会话 ID 到展示名：宿主别名优先，插件保存名兜底。"""
        saved = self.group_names.as_map()
        names: dict[str, str] = {}
        aliases = await self._host_umo_aliases()
        for umo, alias in aliases.items():
            # 只展示群会话，私聊会话不混进群配置页
            if not is_group_umo(umo):
                continue
            names[umo] = alias
        for umo in self._configured_group_keys():
            names.setdefault(umo, saved.get(umo, ""))
        for umo, saved_name in saved.items():
            # 已保存但宿主没别名的群也要列出来
            if umo not in names or not names[umo]:
                names[umo] = saved_name
        return [
            {"group_id": umo, "group_name": names.get(umo) or ""}
            for umo in sorted(names)
        ]

    async def _host_umo_aliases(self) -> dict[str, str]:
        """读 AstrBot umo_aliases，失败只回退空表，不影响页面打开。"""
        context = getattr(self, "context", None)
        get_db = getattr(context, "get_db", None)
        # 旧宿主或测试桩没有会话别名库
        if not callable(get_db):
            return {}
        try:
            aliases = await get_db().get_umo_aliases(None)
        except Exception:  # noqa: BLE001 - 名称只用于展示
            return {}
        result = {}
        for alias in aliases or []:
            umo = str(getattr(alias, "umo", "") or "")
            # 空会话串对不上任何群
            if not umo:
                continue
            user_alias = str(getattr(alias, "user_alias", "") or "").strip()
            auto_name = str(getattr(alias, "auto_name", "") or "").strip()
            result[umo] = user_alias or auto_name or umo
        return result

    def _configured_group_keys(self) -> list[str]:
        """当前配置名单里出现过的群会话 ID。"""
        keys = []
        settings = getattr(self, "settings", None) or {}
        for key in (
            "keyword_groups",
            "forbidden_groups",
            "welcome_groups",
            "verify_groups",
            "invite_groups",
            "forbidden_block_group_card_groups",
        ):
            value = settings.get(key)
            # 不是列表就当没有配置
            if isinstance(value, list):
                keys.extend(str(item).strip() for item in value if str(item).strip())
        return keys

    def _register_invite_pages(self) -> None:
        """注册邀请树查询接口。旧 AstrBot 没有这套 API 就跳过。"""
        register = getattr(self.context, "register_web_api", None)
        # 没这个方法说明当前 AstrBot 还不支持插件 Pages
        if not callable(register):
            return
        register(
            f"/{PLUGIN_NAME}/invite/tree",
            self.page_invite_tree,
            ["POST"],
            "按 QQ 号查邀请树",
        )
        register(
            f"/{PLUGIN_NAME}/invite/list",
            self.page_invite_list,
            ["POST"],
            "全部邀请记录",
        )

    async def page_invite_tree(self):
        """WebUI：输入 QQ 号，跨群返回他所在的邀请树。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出 QQ 号
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        ok, result = search_trees(self.invite, payload.get("user_id"))
        # 号码不合法用 400，页面直接展示原因
        if not ok:
            return error_response(str(result), status_code=400)
        return json_response(result)

    async def page_invite_list(self):
        """WebUI：全部邀请记录分页。"""
        from astrbot.api.web import error_response, json_response, request

        payload = await request.json(default={})
        # 不是对象就取不出过滤条件
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        return json_response(list_edges_page(self.invite, payload))

    async def _using_provider(self):
        """取当前对话提供商。测试页没有群会话，不传 umo。"""
        getter = getattr(self.context, "get_using_provider_async", None)
        # 老版本没有异步接口
        if not callable(getter):
            return None
        try:
            return await getter()
        except Exception:  # noqa: BLE001 - 提供商插件异常类型不固定，页面只需返回不可用
            # 提供商没配好时测试页报失败，不要把插件打挂
            return None

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent):
        """群消息：群名片拦截、管理命令、违禁词、关键词。命中后都要停 LLM。"""
        self._remember_bot(event)
        ref = await self._remember_group(event)
        # 业务只认规范群会话 ID，测试桩缺平台字段时回退旧群号
        group_key = ref.umo if ref is not None else _group_id_of(event)
        # 拿不到群身份就不是群消息，交给别的处理器
        if not group_key:
            return
        text = await resolve_audit_text(event, event.message_str or "")

        # 纯图没有正文，单独记下，方便对照漏检
        if message_has_image(event):
            logger.debug(
                "[群管] 群消息带图 群号=%s 发言人=%s 字数=%s",
                group_key,
                _sender_id_of(event),
                len(text),
            )
        handled, reply = await handle_group_card(
            self.settings,
            event,
            group_key,
            log_store=self.forbidden_logs,
            whitelist=getattr(self, "whitelist", None),
            blacklist=getattr(self, "blacklist", None),
            mute_store=getattr(self, "forbidden_mutes", None),
        )
        # 当前群在 WebUI 名单里时，群名片直接违规，没有正文也要拦
        if handled:
            # 提醒留空就只处置，不在群里再说话
            if reply:
                yield event.plain_result(reply)
            _stop_llm(event)
            return
        # 斜杠开头的是别的插件或默认前缀指令，不拿来当关键词或本插件命令
        if text.startswith("/"):
            return
        if text:
            handled, reply = await handle_admin_command(
                self.welcome,
                event,
                group_key,
                text,
            )
            # 管理命令无论有没有回包都要停 LLM，避免带前缀时模型再接一句
            if handled:
                # 管理员有文案；群员误发静默
                if reply:
                    yield event.plain_result(reply)
                _stop_llm(event)
                return
        handled, reply = await handle_forbidden_message(
            self.settings,
            self.forbidden,
            event,
            group_key,
            text,
            self._using_provider,
            log_store=self.forbidden_logs,
            whitelist=getattr(self, "whitelist", None),
            blacklist=getattr(self, "blacklist", None),
            mute_store=getattr(self, "forbidden_mutes", None),
        )

        # 模型判定「是」后已经撤回/禁言/飞书。待验证的人发广告也要先走这里。
        if handled:
            # 提醒留空就只处置，不在群里再说话
            if reply:
                yield event.plain_result(reply)
            _stop_llm(event)
            return
        # 入群验证只认私聊交码，群消息不再当交码
        reply = pick_reply(self.keywords, self.settings, group_key, text)

        # 没命中就静默放过，让消息继续走后面的流程
        if not reply:
            return
        yield event.plain_result(reply)
        # 回完拦住后续 LLM，避免模型又接一句
        _stop_llm(event)


    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def on_private_verify(self, event: AstrMessageEvent):
        """私聊交码。不是待验证就放过，让别的插件和模型继续。"""
        self._remember_bot(event)
        text = event.message_str or ""
        platform_id = _event_text(event, "get_platform_id")
        handled, reply, passed_group = await handle_verify_private(
            self.verify,
            event,
            _sender_id_of(event),
            text,
            platform_id=platform_id,
            raw_group_lookup=self._raw_group_of,
        )
        # 这个人没有 pending，不当验证私聊
        if not handled:
            return
        # 通过且这一群有欢迎语时，私聊只发欢迎语
        if passed_group:
            welcome = _welcome_text(self, passed_group)
            if welcome:
                reply = welcome
        if reply:
            yield event.plain_result(reply)
        _stop_llm(event)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_increase(self, event: AstrMessageEvent):
        """群成员增加：入群不发欢迎语，只在开了验证时发说明。空通知也要停 LLM。"""
        self._remember_bot(event)
        ref = await self._remember_group(event)
        group_key = ref.umo if ref is not None else _group_id_of(event)
        # 拿不到群身份就不是群通知
        if not group_key:
            return
        # 普通群消息、退群、禁言都不走入群文案
        if not is_group_increase(event):
            return
        # 入群通知没有文本，不拦住的话模型可能对空事件乱回
        _stop_llm(event)
        user_id = _sender_id_of(event)
        # WebUI 名单里才写邀请边；拿不到邀请人由业务层决定不记
        await record_join(
            self.invite,
            self.settings,
            event,
            group_key,
            user_id,
            _self_id_of(event),
        )
        verify = await start_pending(
            self.verify,
            self.settings,
            group_key,
            user_id,
            _self_id_of(event),
            platform_id=ref.platform_id if ref is not None else "",
        )
        # 开了验证就只禁言和发验证码，欢迎语等通过后私聊
        if verify:
            await mute_user(event, group_key, user_id, VERIFY_JOIN_MUTE_SECONDS)
            mid = await send_verify_prompt(event, user_id, verify)
            # 没拿到消息 ID 也先让人去私聊交码
            if not mid:
                return
            await self.verify.set_prompt_message_id(group_key, user_id, mid)
            return
        # 没开验证也不往群里发欢迎语
        return

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_decrease(self, event: AstrMessageEvent):
        """群成员减少：有 pending 就删行。空通知也要停 LLM。"""
        ref = await self._remember_group(event)
        group_key = ref.umo if ref is not None else _group_id_of(event)
        # 拿不到群身份就不是群通知
        if not group_key:
            return
        # 入群、普通消息、禁言都不走退群清理
        if not is_group_decrease(event):
            return
        # 退群通知没有文本，不拦住的话模型可能对空事件乱回
        _stop_llm(event)
        user_id = _sender_id_of(event)
        prompt_id = self.verify.get_prompt_message_id(group_key, user_id)
        dropped = await drop_pending(self.verify, group_key, user_id)
        # 本来就没有 pending，没有提示可撤
        if not dropped:
            return
        await recall_message_id(event, prompt_id)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_unmute(self, event: AstrMessageEvent):
        """其他管理员解禁：待验证的人视为通过。空通知也要停 LLM。"""
        ref = await self._remember_group(event)
        group_key = ref.umo if ref is not None else _group_id_of(event)
        # 拿不到群身份就不是群通知
        if not group_key:
            return
        # 机器人自己解禁、到期、新禁言都不算通过
        if not is_admin_unmute(event, _self_id_of(event)):
            return
        # 解禁通知没有文本，不拦住的话模型可能对空事件乱回
        _stop_llm(event)
        user_id = _sender_id_of(event)
        prompt_id = self.verify.get_prompt_message_id(group_key, user_id)
        dropped = await drop_pending(self.verify, group_key, user_id)
        # 有 pending 才算验证通过：先撤回入群提示，再发这一群的欢迎语，最后报通过
        if dropped:
            await recall_message_id(event, prompt_id)
            welcome = _welcome_text(self, group_key)
            # 管理员在群里解禁，欢迎语也发回这个群，不进私聊
            if welcome:
                yield _join_at_text(event, user_id, welcome)
            yield event.plain_result(PASS_REPLY)


        notice = await pardon_forbidden_mute(
            getattr(self, "whitelist", None),
            getattr(self, "blacklist", None),
            getattr(self, "forbidden_mutes", None),
            group_key,
            user_id,
        )
        # 没有违禁禁言标记就不说话，避免把普通解禁当成加白
        if notice:
            yield event.plain_result(notice)

    @filter.llm_tool(name="blacklist_add")
    async def tool_blacklist_add(
        self, event: AstrMessageEvent, user_id: str
    ) -> str:
        """把一个人加入本群黑名单。只在管理员明确要求拉黑时调用。不踢人。
        写操作直接执行。最终回复如实转达工具结果。

            user_id(string): 要拉黑的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda group_id: add_user(self.blacklist, event, group_id, user_id),
        )

    @filter.llm_tool(name="blacklist_delete")
    async def tool_blacklist_delete(
        self, event: AstrMessageEvent, user_id: str
    ) -> str:
        """从本群黑名单移除一个人。不踢人，也不改群员身份。

        Args:
            user_id(string): 要移除的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda group_id: delete_user(
                self.blacklist, event, group_id, user_id
            ),
        )

    @filter.llm_tool(name="blacklist_list")
    async def tool_blacklist_list(self, event: AstrMessageEvent) -> str:
        """列出本群黑名单。超过 30 人会发合并转发。结果必须如实转达。"""
        return await _with_group(
            event,
            lambda group_id: _reply_blacklist(event, self.blacklist, group_id),
        )

    @filter.llm_tool(name="global_blacklist_add")
    async def tool_global_blacklist_add(
        self, event: AstrMessageEvent, user_id: str
    ) -> str:
        """把一个人加入全局黑名单。只在管理员明确要求全局拉黑时调用。不踢人。

        Args:
            user_id(string): 要拉黑的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda _gid: add_user(
                self.blacklist, event, BLACKLIST_GLOBAL_SCOPE, user_id
            ),
        )

    @filter.llm_tool(name="global_blacklist_delete")
    async def tool_global_blacklist_delete(
        self, event: AstrMessageEvent, user_id: str
    ) -> str:
        """从全局黑名单移除一个人。只删全局名单，不改各群名单。

        Args:
            user_id(string): 要移除的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda _gid: delete_user(
                self.blacklist, event, BLACKLIST_GLOBAL_SCOPE, user_id
            ),
        )

    @filter.llm_tool(name="global_blacklist_list")
    async def tool_global_blacklist_list(self, event: AstrMessageEvent) -> str:
        """列出全局黑名单。超过 30 人会发合并转发。结果必须如实转达。"""
        return await _with_group(
            event,
            lambda _gid: _reply_blacklist(
                event, self.blacklist, BLACKLIST_GLOBAL_SCOPE
            ),
        )

    @filter.llm_tool(name="verify_pass")
    async def tool_verify_pass(self, event: AstrMessageEvent, user_id: str) -> str:
        """通过本群某个人的入群验证并解禁。只在管理员明确要求通过时调用。不踢人。
        写操作直接执行。最终回复如实转达工具结果。

        Args:
            user_id(string): 要通过的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda group_id: _verify_pass(self, self.verify, event, group_id, user_id),
        )

    @filter.llm_tool(name="verify_reject")
    async def tool_verify_reject(self, event: AstrMessageEvent, user_id: str) -> str:
        """关掉本群某个人的入群验证。只关 pending，不踢人。
        写操作直接执行。最终回复如实转达工具结果。

        Args:
            user_id(string): 要拒绝的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda group_id: _verify_reject(self.verify, event, group_id, user_id),
        )

    @filter.llm_tool(name="verify_scan")
    async def tool_verify_scan(self, event: AstrMessageEvent) -> str:
        """扫描本群待验证的人，并在群里 @ 提醒。结果必须如实转达。不踢人。"""
        return await _with_group(
            event,
            lambda group_id: _verify_scan(self.verify, event, group_id),
        )

    @filter.llm_tool(name="invite_upline")
    async def tool_invite_upline(self, event: AstrMessageEvent, user_id: str) -> str:
        """查询本群某个人的上线链，从他往上追到没有邀请记录为止。结果必须如实转达。

        Args:
            user_id(string): 要查的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda group_id: show_upline(self.invite, event, group_id, user_id),
        )

    @filter.llm_tool(name="invite_downline")
    async def tool_invite_downline(self, event: AstrMessageEvent, user_id: str) -> str:
        """查询本群某个人的整条下线，含间接邀请。结果必须如实转达。

        Args:
            user_id(string): 要查的 QQ 号，只填数字
        """
        return await _with_group(
            event,
            lambda group_id: show_downline(self.invite, event, group_id, user_id),
        )

    @filter.llm_tool(name="inspect_message_payload")
    async def tool_inspect_message_payload(
        self,
        event: AstrMessageEvent,
        message_id: str = "",
        sender: str = "",
        keyword: str = "",
    ) -> str:
        """查看指定群消息的原始 OneBot payload，管理员 debug 用。
        引用了某条消息就看那条。
        没引用时去拉群历史：可按发送人（QQ 号或昵称）或消息里的字来找，例如「刚才张三发的那条」。
        最近一页找不到就继续往前翻。没说是谁、也没给关键词时，看上一条。
        只在管理员明确要求查看原始消息、卡片或 payload 时调用。
        工具会把全文私聊发给管理员。最终回复不要把 JSON 贴到群里，只转达工具返回的那一句。

        Args:
            message_id(string): 可选。引用消息时可留空。只填数字消息 ID
            sender(string): 可选。刚才谁发的，QQ 号或群名片/昵称
            keyword(string): 可选。消息或卡片里包含的字
        """
        return await _with_group(
            event,
            lambda group_id: inspect_payload(
                event, group_id, message_id, sender, keyword
            ),
        )


def _group_number(group_id: str):
    """群号转 int 给协议端。不是数字就给 None，调用方把这一群算失败。"""
    try:
        return int(group_id)
    except (TypeError, ValueError):
        return None


class _BotEvent:
    """提醒循环没有真实 AstrBot 事件，只借用记下的 OneBot 和原始群号。"""

    def __init__(self, bot: object, group_id: str = "") -> None:
        self.bot = bot
        self.group_id = group_id

    def get_group_id(self) -> str:
        """返回这一拍要操作的原始群号。"""
        return self.group_id


def _onebot_client_of(platform: object) -> object:
    """适配器上能 call_action 的客户端。没有就 None。"""
    getter = getattr(platform, "get_client", None)
    # 官方 aiocqhttp 用 get_client 交出 CQHttp
    if callable(getter):
        client = getter()
        # 和群事件上的 event.bot 同一套
        if _can_call_action(client):
            return client
    bot = getattr(platform, "bot", None)
    # 有的适配器把客户端挂在 .bot
    if _can_call_action(bot):
        return bot
    return None


def _can_call_action(bot: object) -> bool:
    """和 call_result 认的是同一套 bot.api.call_action。"""
    # 没有客户端就调不了
    if bot is None:
        return False
    api = getattr(bot, "api", None)
    chat = getattr(api, "call_action", None)
    return callable(chat)


def _admin_ids(context: object) -> list:
    """从 AstrBot 全局配置取管理员 QQ。默认占位（astrbot 这类）不算。"""
    getter = getattr(context, "get_config", None)
    # 老版本没有 get_config 就没人可发
    if not callable(getter):
        return []
    try:
        config = getter()
    except Exception:  # noqa: BLE001 - 读配置失败当成没配
        return []
    raw = config.get("admins_id") if hasattr(config, "get") else None
    # 配置里可能只写了一个字符串
    if isinstance(raw, str):
        raw = [raw]
    # 没有这一项或类型不对就没人可发
    if not isinstance(raw, (list, tuple)):
        return []
    result = []
    for item in raw:
        text = str(item).strip()
        # 纯数字才是 QQ 号，默认的 astrbot 这种占位发不出去
        if text.isdigit():
            result.append(text)
    return result



ONLY_IN_GROUP = "这个功能只能在群里用。"


def _welcome_text(plugin: object, group_id: str) -> str:
    """取这一群当前欢迎语。没挂存储或没开就空串。"""
    welcome = getattr(plugin, "welcome", None)
    # 旧测试桩没有欢迎语存储，不能把通过流程打挂
    if welcome is None:
        return ""
    return pick_welcome(welcome, getattr(plugin, "settings", None), group_id)


async def _verify_pass(
    plugin: object, store: VerifyStore, event: object, group_id: str, user_id: str
) -> str:
    """管理员通过后解禁、撤回提示、群里 @。没通过就不调 OneBot。"""
    clean = user_id.strip()
    prompt_id = ""
    # 号码合法才去取提示 ID，乱码交给 pass_user 回报
    if clean.isdigit():
        prompt_id = store.get_prompt_message_id(group_id, clean)
    message, unmute = await pass_user(store, event, group_id, user_id)
    # 没删到 pending 不解禁，避免解错人
    if unmute:
        await unmute_user(event, group_id, unmute)
        await recall_message_id(event, prompt_id)
        welcome = _welcome_text(plugin, group_id)
        # 工具通过的群事件不能用 yield 发私聊
        if welcome:
            await send_private_plain(event, unmute, welcome)
        await send_verify_prompt(event, unmute, PASS_REPLY)
    return message


async def _verify_reject(
    store: VerifyStore, event: object, group_id: str, user_id: str
) -> str:
    """管理员拒绝后撤回入群提示。没删到 pending 不调 OneBot。"""
    clean = user_id.strip()
    prompt_id = ""
    # 号码合法才去取提示 ID，乱码交给 reject_user 回报
    if clean.isdigit():
        prompt_id = store.get_prompt_message_id(group_id, clean)
    message, dropped = await reject_user(store, event, group_id, user_id)
    # 没删到 pending 不撤回，避免撤错消息
    if dropped:
        await recall_message_id(event, prompt_id)
    return message


async def _verify_scan(store: VerifyStore, event: object, group_id: str) -> str:
    """列出本群 pending，有人就在群里 @。"""
    text, ids = scan_users(store, event, group_id)
    # 没人、非管理员都不发 @
    if ids:
        await _send_verify_mentions(event, ids)
    return text


async def _send_verify_mentions(event: object, user_ids: list[str]) -> None:
    """在群里 @ 待验证的人。没有 send 就跳过。"""
    sender = getattr(event, "send", None)
    # 测试桩或残缺事件发不出去
    if not callable(sender):
        return
    from astrbot.api.message_components import At, Plain

    chain: list = []
    for uid in user_ids:
        chain.append(At(qq=uid))
    chain.append(Plain("\n请尽快私聊我发送包含验证码的消息。"))
    await sender(event.chain_result(chain))


def _join_at_text(event: object, user_id: str, text: str):
    """入群欢迎语用 @ 开头。没有 QQ 就只发正文。"""
    # 有入群 QQ 号就先 @，和旧 GroupWelcome 一样
    if user_id:
        from astrbot.api.message_components import At, Plain

        return event.chain_result([At(qq=user_id), Plain("\n" + text)])
    return event.plain_result(text)


async def _with_group(event: object, handler) -> str:
    """配置类工具只能在群里用。handler 拿群会话 ID，可以同步或异步。"""
    group_key = _group_key_of(event)
    # 私聊没有群身份，规则没有生效的群
    if not group_key:
        return ONLY_IN_GROUP
    result = handler(group_key)
    # 查询类工具直接返回字符串，写操作返回协程
    if isinstance(result, str):
        return result
    return await result


def _group_id_of(event: object) -> str:
    """从事件里取群号。私聊没有群号，返回空串。"""
    getter = getattr(event, "get_group_id", None)
    # 取不到就按私聊处理，调用方会拒绝
    if getter is None:
        return ""
    value = getter()
    # 空值统一成空串，省得调用方再判一次 None
    if not value:
        return ""
    return str(value)


def _group_key_of(event: object) -> str:
    """业务用的群键：真实事件用规范群 UMO，测试桩缺平台字段时回退群号。"""
    ref = resolve_group_ref(event)
    # 能解析出规范 UMO 就统一用它
    if ref is not None:
        return ref.umo
    return _group_id_of(event)


def _event_text(event: object, method_name: str) -> str:
    """安全读取事件上的标识字段，异常或缺失当空串。"""
    getter = getattr(event, method_name, None)
    # 测试桩或残缺事件没有这个方法
    if not callable(getter):
        return ""
    try:
        value = getter()
    except (TypeError, ValueError):
        return ""
    return str(value or "").strip()


def _sender_id_of(event: object) -> str:
    """从事件里取发言人/入群人 QQ 号。没有就空串。"""
    getter = getattr(event, "get_sender_id", None)
    # 残缺事件没有这个方法
    if getter is None:
        return ""
    value = getter()
    # 空值统一成空串
    if not value:
        return ""
    return str(value)


def _self_id_of(event: object) -> str:
    """机器人自己的 QQ。没有就空串，入群验证无法跳过自己。"""
    getter = getattr(event, "get_self_id", None)
    # 残缺事件没有这个方法
    if getter is None:
        return ""
    value = getter()
    # 空值统一成空串
    if not value:
        return ""
    return str(value)


async def _reply_blacklist(event: object, store: BlacklistStore, group_id: str) -> str:
    """名单不超过上限时把全文交给模型；超过就发合并转发。"""
    text = list_users(store, event, group_id)
    # 非管理员只回报拒绝，不查人数也不发消息
    if text == BLACKLIST_REJECT:
        return text
    ids = store.list_user_ids(group_id)
    # 空名单和短名单都让模型原样转述
    if len(ids) <= BLACKLIST_LIST_LIMIT:
        return text
    await _send_forward_text(event, text)
    # 全局名单和本群名单用同一句式
    if group_id == BLACKLIST_GLOBAL_SCOPE:
        name = "全局黑名单"
    else:
        name = "本群黑名单"
    return f"已用合并消息发出{name}，共 {len(ids)} 人。"


async def _send_forward_text(event: object, text: str) -> None:
    """把整份名单塞进一条合并转发。"""
    from astrbot.api.message_components import Node, Plain

    getter = getattr(event, "get_self_id", None)
    # 读不到机器人 QQ 时用 0，合并转发仍能发出
    if getter is None:
        uin = "0"
    else:
        uin = str(getter() or "0")
    node = Node(uin=uin, name=PLUGIN_NAME, content=[Plain(text)])
    await event.send(event.chain_result([node]))


def _stop_llm(event: object) -> None:
    """拦住后续 LLM。要回的内容已经回过了，不要让模型再跟一句。"""
    stop = getattr(event, "stop_event", None)
    # 老版本 AstrBot 没有 stop_event，拦不住时就只发自己的回复
    if callable(stop):
        stop()


def _decode_image_base64(raw: object) -> bytes | None:
    """入口：请求体里的 image_base64 收成图片字节。没图、坏 base64、超 8MB 都返回 None。"""
    text = str(raw or "")
    # 没传图片就不解码，调用方按 400 回
    if not text:
        return None
    # 页面用 FileReader 会给 data:image/png;base64,xxx，本机只取逗号后面的载荷
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    try:
        data = base64.b64decode(text, validate=True)
    except Exception:  # noqa: BLE001 - 坏 base64 当坏请求，不启动引擎
        return None
    # 解码后超限的大图不喂识别器，交回调用方按 400 处理
    if len(data) > IMAGE_TEST_MAX_BYTES:
        return None
    return data
