# 实体层：一个群在插件内的稳定身份。
# 群键统一用 AstrBot 规范群会话 ID（UMO），原始群号留给 OneBot 协议调用。

from dataclasses import dataclass


@dataclass(frozen=True)
class GroupRef:
    """一个群的路由字段和规范 UMO。"""

    umo: str
    platform_id: str
    adapter: str
    group_id: str
