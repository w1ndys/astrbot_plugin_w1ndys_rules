# 业务层：从宿主事件解析规范群会话 ID，不截取已被 unique_session 改写的会话串。

from ..entity.group_session import GroupRef


def resolve_group_ref(event: object) -> GroupRef | None:
    """用平台实例 ID 和适配器原始群号构造稳定的群 UMO，缺字段返回 None。"""
    platform_id = _event_text(event, "get_platform_id")
    adapter = _event_text(event, "get_platform_name")
    group_id = _event_text(event, "get_group_id")
    # 三个身份字段缺一个都构造不出可路由的群会话
    if not platform_id or not group_id:
        return None
    session = getattr(event, "session", None)
    message_type = getattr(session, "message_type", None)
    # 测试桩或残缺事件没有宿主会话对象，交给入口回退原始群号
    if session is None or message_type is None:
        return None
    try:
        # 复刻宿主 MessageSession 格式，但 session_id 固定用原始群号
        built = type(session)(
            platform_name=platform_id,
            message_type=message_type,
            session_id=group_id,
        )
    except (TypeError, ValueError):
        return None
    umo = str(built or "").strip()
    # 空会话串对不上任何配置和表
    if not umo:
        return None
    return GroupRef(umo=umo, platform_id=platform_id, adapter=adapter, group_id=group_id)


def build_group_umo(platform_id: str, group_id: str) -> str:
    """没有真实事件时按 AstrBot 固定格式拼群 UMO，例如 snowluma:GroupMessage:群号。"""
    return f"{platform_id}:GroupMessage:{group_id}"


def is_group_umo(value: object) -> bool:
    """判断一个存储键是不是群会话 ID。"""
    return ":GroupMessage:" in str(value or "")


def _event_text(event: object, method_name: str) -> str:
    """安全调用事件上的标识读取方法，异常或缺失当空串。"""
    getter = getattr(event, method_name, None)
    # 残缺事件没有这个方法
    if not callable(getter):
        return ""
    try:
        value = getter()
    except (TypeError, ValueError):
        return ""
    return str(value or "").strip()
