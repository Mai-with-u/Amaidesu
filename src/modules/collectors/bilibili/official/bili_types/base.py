"""
B站消息基类

定义所有 B 站消息类型的公共接口。
"""

from __future__ import annotations

from abc import ABC
from enum import Enum
from functools import cached_property
from typing import Any, Dict

from pydantic import BaseModel, ConfigDict

from src.modules.logging import ModuleLogger, get_logger


class BiliMessageType(Enum):
    """B站直播消息命令类型枚举"""

    DANMAKU = "LIVE_OPEN_PLATFORM_DM"
    ENTER = "LIVE_OPEN_PLATFORM_LIVE_ROOM_ENTER"
    GIFT = "LIVE_OPEN_PLATFORM_SEND_GIFT"
    GUARD = "LIVE_OPEN_PLATFORM_GUARD"
    SUPER_CHAT = "LIVE_OPEN_PLATFORM_SUPER_CHAT"
    # 用户行为流：单一用户最近 2 秒的点赞聚合推送一次（官方口径）
    LIKE = "LIVE_OPEN_PLATFORM_LIKE"
    # 房间统计类状态推送（非用户行为）：累计观看人次变化即推
    WATCHED_CHANGE = "LIVE_OPEN_PLATFORM_WATCHED_CHANGE"


class BiliBaseMessage(BaseModel, ABC):
    """
    所有 B 站消息类型的基类

    Attributes:
        cmd: 消息命令类型
        raw_data: 原始消息数据（完整保留）
    """

    model_config = ConfigDict(ignored_types=(cached_property,))

    cmd: str
    raw_data: Dict[str, Any] = {}

    @cached_property
    def logger(self) -> ModuleLogger:
        """获取 logger 实例（延迟初始化）"""
        return get_logger(self.__class__.__name__)
