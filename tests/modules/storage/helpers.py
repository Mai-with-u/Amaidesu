"""存储域测试辅助：构造事件载荷的便利工厂。"""

from __future__ import annotations

from typing import Any, Optional

from src.modules.llm.engine import LLMManager
from src.modules.events.payloads.room import (
    GiftInfo,
    GuardInfo,
    LikeInfo,
    RoomMessagePayload,
    RoomMessageUser,
    SuperChatInfo,
)
from src.modules.utils.time_utils import now_ms

# 测试默认平台标识（B 站链路）
DEFAULT_PLATFORM = "bilibili"


def make_room_message(
    *,
    message_type: str = "danmaku",
    live_session_id: int = 0,
    message_id: str = "",
    platform: str = DEFAULT_PLATFORM,
    user: Optional[RoomMessageUser] = None,
    content: str = "",
    gift_name: str = "小星星",
    gift_count: int = 1,
    unit_price: int = 1000,
    sc_amount: float = 50.0,
    guard_level: int = 3,
    like_num: int = 1,
    simulated: bool = False,
    timestamp_ms: Optional[int] = None,
) -> RoomMessagePayload:
    """构造 ``RoomMessagePayload``：避免测试内重复样板。

    付费消息默认带金额载荷（金瓜子口径：``unit_price`` 标价单价；
    SC 金额 ``sc_amount`` 按元入参、×1000 转金瓜子，与采集器口径一致）。
    ``live_session_id`` 默认 0（未归属），由场次盖章拦截器或测试内显式指定。
    """
    if user is None:
        user = RoomMessageUser(id="tester", name="测试观众")

    common: dict = {
        "live_session_id": live_session_id,
        "message_id": message_id,
        "message_type": message_type,  # type: ignore[arg-type]
        "platform": platform,
        "user": user,
        "content": content,
        "simulated": simulated,
    }
    if timestamp_ms is not None:
        common["timestamp_ms"] = timestamp_ms
    else:
        common["timestamp_ms"] = now_ms()

    if message_type == "gift":
        common["gift"] = GiftInfo(
            name=gift_name,
            count=gift_count,
            unit_price=unit_price,
            total_price=unit_price * gift_count,
            paid_price=unit_price * gift_count,
            currency="bilibili_gold_coin",
        )
    elif message_type == "super_chat":
        common["sc"] = SuperChatInfo(
            total_price=int(sc_amount * 1000),
            currency="bilibili_gold_coin",
        )
    elif message_type == "guard":
        common["guard"] = GuardInfo(
            guard_level=guard_level,
            guard_num=1,
            guard_unit="月",
            total_price=138_000,
            currency="bilibili_gold_coin",
        )
    elif message_type == "like":
        common["like"] = LikeInfo(like_num=like_num)

    return RoomMessagePayload(**common)


async def make_llm_manager(client: Any, *, llm_repo: Any = None, **kwargs: Any) -> LLMManager:
    """走 setup() 公共装配路径的 LLMManager：planner 档位单模型 glm-4.7，
    provider 客户端经 ``client_factory`` 注入入口替换为传入的替身，不触碰任何私有成员。
    """
    config: dict = {
        "llm_providers": [
            {
                "name": "fake",
                "client_type": "openai",
                "base_url": "https://fake.example.com/v1",
                "api_key": "test",
            }
        ],
        "llm_models": [{"name": "glm-4.7", "model_identifier": "glm-4.7", "api_provider": "fake"}],
        "llm_profiles": {
            "planner": {
                "model_list": ["glm-4.7"],
                "selection_strategy": {"name": "sequential"},
            }
        },
    }
    manager = LLMManager(llm_repo=llm_repo, client_factory=lambda _provider_config: client, **kwargs)
    await manager.setup(config)
    return manager


__all__ = ["DEFAULT_PLATFORM", "make_jpeg_bytes", "make_llm_manager", "make_room_message"]


def make_jpeg_bytes(width: int = 4, height: int = 3) -> bytes:
    """用 Pillow 生成一张很小的真 JPEG（默认 4×3 像素），供问题反馈截图的存取用例。"""
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height), color=(120, 40, 200)).save(buffer, format="JPEG")
    return buffer.getvalue()
