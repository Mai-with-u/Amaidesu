"""点赞消息类型"""

from typing import Any, Dict

from pydantic import Field

from src.modules.collectors.bilibili.official.bili_types.base import BiliBaseMessage


class LikeMessage(BiliBaseMessage):
    """点赞消息 - LIVE_OPEN_PLATFORM_LIKE

    单一用户最近 2 秒的点赞聚合为一次推送（官方口径），``like_count`` 是那次
    聚合的点赞次数；``msg_id`` 只在参考 JSON 出现（字段表未列），按可选接收。
    """

    room_id: int = Field(default=0)
    uface: str = Field(default="")
    uname: str = Field(default="")
    open_id: str = Field(default="")
    union_id: str = Field(default="")
    timestamp: int = Field(default=0)
    like_text: str = Field(default="")
    like_count: int = Field(default=0)
    fans_medal_level: int = Field(default=0)
    fans_medal_name: str = Field(default="")
    msg_id: str = Field(default="")

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LikeMessage":
        """从字典创建点赞消息对象"""
        msg_data = data.get("data", {})
        return cls(
            cmd=data.get("cmd", ""),
            raw_data=data,
            room_id=msg_data.get("room_id", 0),
            uface=msg_data.get("uface", ""),
            uname=msg_data.get("uname", ""),
            open_id=msg_data.get("open_id", ""),
            union_id=msg_data.get("union_id", ""),
            timestamp=msg_data.get("timestamp", 0),
            like_text=msg_data.get("like_text", ""),
            like_count=msg_data.get("like_count", 0),
            fans_medal_level=msg_data.get("fans_medal_level", 0),
            fans_medal_name=msg_data.get("fans_medal_name", ""),
            msg_id=msg_data.get("msg_id", ""),
        )
