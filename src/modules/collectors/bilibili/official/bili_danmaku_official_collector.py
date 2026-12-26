"""
BiliDanmakuOfficialCollector —— Bilibili 官方弹幕采集器

- 继承 ``BaseCollector``（流型感知者，世界→系统入口，主动推事件）
- 默认 emit ``room.message.*`` 语义域事件（danmaku/gift/super_chat/guard/enter/like）
  与 ``room.state.watched_count`` 状态事件（观看数统计推送）
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Dict, Optional, cast

from pydantic import Field

import json

from src.modules.collectors.base import BaseCollector
from src.modules.config.schemas.base import BaseConfig
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.core import CoreErrorPayload
from src.modules.events.payloads.room import (
    GiftInfo,
    GuardInfo,
    LikeInfo,
    RoomMessagePayload,
    RoomMessageUser,
    SuperChatInfo,
)
from src.modules.events.payloads.room_state import RoomStateWatchedPayload
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.collectors.bilibili.official.bili_types import (
    BiliBaseMessage,
    BiliMessageType,
    BiliMessageTypeConfig,
    DanmakuMessage,
    EnterMessage,
    GiftMessage,
    GuardMessage,
    LikeMessage,
    SuperChatMessage,
    WatchedChangeMessage,
)
from src.modules.types.currency import CURRENCY_GOLD, CURRENCY_SILVER, RMB_TO_GOLD_COIN
from src.modules.types.guard_levels import DEFAULT_GUARD_NAME, GUARD_LEVEL_NAMES

from .client.websocket_client import BiliWebSocketClient

# 本采集器服务的平台标识（身份键组成部分，装配期常量——所有 payload 统一盖章，
# 不是发布方逐条手填的配置项）
_PLATFORM = "bilibili"


class BiliDanmakuOfficialCollector(BaseCollector):
    """Bilibili 官方弹幕采集器

    使用官方 WebSocket API 实时接收弹幕/SC/礼物/上舰/进房/观看数事件，emit
    ``room.message.*`` 语义域事件与 ``room.state.watched_count`` 状态事件
    （默认）；``collect()`` 由 BaseCollector 后台任务消费。
    """

    name = "bili_danmaku_official"
    description = "通过 Bilibili 官方开放平台 WebSocket API 采集弹幕/SC/礼物/进房事件"

    class ConfigSchema(BaseConfig):
        """Bilibili官方弹幕采集器配置

        凭证字段默认空串（=未配置）：采集器配置段必须可默认构造，
        物化机制按注册表为文件缺的段补默认值；未配置凭证的连接
        在运行期失败暴露，而非加载期拒绝整个配置文件。
        """

        id_code: str = Field("", title="主播身份码", description="B站开放平台的主播身份码")
        app_id: str = Field("", title="应用 ID", description="B站开放平台的应用 ID")
        access_key: str = Field("", title="访问密钥", description="B站开放平台的访问密钥")
        access_key_secret: str = Field("", title="访问密钥 Secret", description="B站开放平台的访问密钥 Secret")
        api_host: str = Field(
            default="https://live-open.biliapi.com",
            title="API 主机",
            description="B站开放平台服务地址",
            json_schema_extra={"x-ui-advanced": True},
        )
        message_cache_size: int = Field(
            default=1000,
            title="消息缓存上限",
            description="本地保留的最近消息条数（用于去重）",
            ge=1,
            json_schema_extra={"x-ui-advanced": True},
        )
        context_tags: Optional[list] = Field(
            default=None,
            title="上下文标签",
            description="弹幕消息附带的上下文标签",
            json_schema_extra={"x-ui-advanced": True},
        )
        # 是否 emit 语义域事件（默认 True）
        emit_semantic_events: bool = Field(
            default=True,
            title="发语义事件",
            description="是否向系统发出弹幕/SC/礼物等标准事件（关闭后主播感知不到直播动态）",
            json_schema_extra={"x-ui-advanced": True},
        )
        app_heartbeat_reopen: bool = Field(
            default=True,
            title="心跳失效自动重开",
            description="应用心跳报会话级失效（心跳过期/GameId 错误）时自动 end 并重开会话；关闭后只节流告警",
            json_schema_extra={"x-ui-advanced": True},
        )

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        event_bus: Optional[EventBus] = None,
    ) -> None:
        """初始化 BiliDanmakuOfficialCollector

        Args:
            config: 配置字典
            event_bus: 事件总线实例（可选）
        """
        super().__init__(event_bus=event_bus)
        self.config = config or {}
        self.logger = get_logger(self.__class__.__name__)

        self.typed_config = self.ConfigSchema.from_dict(self.config)
        self.id_code = self.typed_config.id_code
        self.app_id = self.typed_config.app_id
        self.access_key = self.typed_config.access_key
        self.access_key_secret = self.typed_config.access_key_secret
        self.api_host = self.typed_config.api_host
        self._emit_semantic_events = self.typed_config.emit_semantic_events

        self.message_type_config = BiliMessageTypeConfig(self.config)

        self.websocket_client: Optional[BiliWebSocketClient] = None

        # context_tags 处理（Schema 已把 context_tags 定为 Optional[list]，非列表在配置加载期即被拒）
        self.context_tags: Optional[list] = self.typed_config.context_tags
        if not self.context_tags:
            self.logger.info("'context_tags' 为空，将获取所有上下文。")
            self.context_tags = None
        else:
            self.logger.info(f"将获取具有以下标签的上下文: {self.context_tags}")

    async def _on_start(self) -> None:
        """开后台任务消费 collect()（内部 emit room.message.*）。"""
        await self._start_collect_task()
        self.logger.debug("BiliDanmakuOfficialCollector 后台采集任务已启动")

    async def _on_stop(self) -> None:
        """取消后台采集任务。"""
        await self._stop_collect_task()
        self.logger.debug("BiliDanmakuOfficialCollector 后台采集任务已停止")

    async def cleanup(self) -> None:
        """清理资源"""
        if self.websocket_client:
            try:
                self.logger.info("关闭WebSocket客户端...")
                await self.websocket_client.close()
                self.logger.info("WebSocket客户端已成功关闭")
            except Exception as e:
                self.logger.error(f"关闭WebSocket客户端时发生异常: {e}")
            finally:
                self.websocket_client = None

        self.logger.info("BiliDanmakuOfficialCollector 已清理")

    async def collect(self) -> AsyncIterator[RoomMessagePayload]:
        """采集弹幕数据（流式）；同时 emit room.message.* 语义域事件"""
        message_queue: asyncio.Queue = asyncio.Queue()

        self.websocket_client = BiliWebSocketClient(
            id_code=self.id_code,
            app_id=self.app_id,
            access_key=self.access_key,
            access_key_secret=self.access_key_secret,
            api_host=self.api_host,
            start_error_callback=self._emit_start_error_alert,
            reopen_on_session_expired=self.typed_config.app_heartbeat_reopen,
        )

        self.logger.info("开始采集 Bilibili 官方弹幕数据...")

        ws_task = asyncio.create_task(self._run_websocket(message_queue))

        try:
            # 循环由取消驱动退出（stop 取消后台任务）或收到队列结束信号
            while True:
                try:
                    payload = await asyncio.wait_for(message_queue.get(), timeout=1.0)
                    if payload is None:
                        self.logger.info("收到结束信号，停止数据采集")
                        break
                    yield payload
                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    self.logger.exception(f"从队列获取消息时出错: {e}")
                    break

        except asyncio.CancelledError:
            self.logger.info("采集被取消")
        except Exception as e:
            self.logger.exception(f"数据采集出错: {e}")
        finally:
            ws_task.cancel()
            try:
                await ws_task
            except asyncio.CancelledError:
                pass
            self.logger.info("Bilibili 官方弹幕采集已停止")

    async def _run_websocket(self, message_queue: asyncio.Queue) -> None:
        """运行WebSocket连接并将消息放入队列"""
        try:
            await self.websocket_client.run(self._handle_message_from_bili, message_queue)
        except Exception as e:
            self.logger.exception(f"WebSocket运行出错: {e}")
        finally:
            await message_queue.put(None)

    async def _emit_start_error_alert(self, message: str) -> None:
        """app/start 失败显性化：经事件总线发 core.error，WebUI 告警可见

        重试为无限指数退避，不终止启动——告警只补可见性，不做流程分支。
        """
        self.logger.error(message)
        await self.emit_event(
            CoreEvents.CORE_ERROR,
            CoreErrorPayload(message=message, data={"collector": self.name}),
        )

    async def _handle_message_from_bili(self, message_data: Dict[str, Any], message_queue: asyncio.Queue) -> None:
        """处理从 Bilibili 接收到的消息"""
        try:
            cmd = message_data.get("cmd", "")

            if not self.message_type_config.should_handle(cmd):
                return

            # 房间统计类状态推送：无发送者/内容，不属行为流——独立 emit
            # room.state.*，不进消息队列（collect() 消费面只承载行为流载荷）
            if cmd == BiliMessageType.WATCHED_CHANGE.value:
                await self._handle_watched_change(message_data)
                return

            # should_handle 的 cmd 集合与 _create_message_from_dict 的映射集合一致
            # （WATCHED_CHANGE 已在上方先行处理），此处必得消息对象；解析失败
            # 以异常表达，由下方 except 兜底
            bili_message = cast(BiliBaseMessage, self._create_message_from_dict(message_data))
            payload = self._create_payload(bili_message)

            # emit 语义域事件 room.message.*（受配置门控；扇出与兜底统一走基类深入口）
            if payload is not None and self._emit_semantic_events:
                await self.publish_room_message(payload)

            if payload is not None:
                self.logger.debug(f"消息已处理: {payload.content[:50]}...")
                await message_queue.put(payload)

        except Exception as e:
            # f-string 插值先行完成，异常文本中的花括号不会再被日志层二次 format
            self.logger.error(f"处理消息时出错: {e}")
            self.logger.debug(f"失败消息数据: cmd={message_data.get('cmd')}")

    async def _handle_watched_change(self, message_data: Dict[str, Any]) -> None:
        """处理观看数状态推送：emit ``room.state.watched_count``（受语义事件门控）。"""
        if not self._emit_semantic_events:
            return
        if not isinstance(message_data.get("data"), dict):
            # 畸形推送（缺 data 段）直接跳过：状态覆写不可逆，不用默认值 0 冒充观测
            self.logger.debug("观看数消息缺 data 段，跳过")
            return
        try:
            watched_msg = WatchedChangeMessage.from_dict(message_data)
        except Exception as exc:
            self.logger.warning(f"观看数消息解析失败，丢弃: {exc}")
            return
        self.logger.debug(f"[观看数] {watched_msg.watched_show or watched_msg.watched_count}")
        await self.emit_event(
            CoreEvents.ROOM_STATE_WATCHED_COUNT,
            RoomStateWatchedPayload(
                platform=_PLATFORM,
                audience_total=watched_msg.watched_count,
            ),
        )

    def _create_message_from_dict(self, data: Dict[str, Any]) -> Optional[BiliBaseMessage]:
        """从字典创建对应的消息对象"""
        cmd = data.get("cmd", "")

        if cmd == BiliMessageType.DANMAKU.value:
            return DanmakuMessage.from_dict(data)
        elif cmd == BiliMessageType.ENTER.value:
            return EnterMessage.from_dict(data)
        elif cmd == BiliMessageType.GIFT.value:
            return GiftMessage.from_dict(data)
        elif cmd == BiliMessageType.GUARD.value:
            return GuardMessage.from_dict(data)
        elif cmd == BiliMessageType.SUPER_CHAT.value:
            return SuperChatMessage.from_dict(data)
        elif cmd == BiliMessageType.LIKE.value:
            return LikeMessage.from_dict(data)
        else:
            return None

    def _create_payload(self, bili_msg: BiliBaseMessage) -> Optional[RoomMessagePayload]:
        """从 B 站消息构造 room.message.* 事件载荷。

        场次归属（live_session_id）由事件总线的场次盖章拦截器统一注入，
        采集器不感知"当前是哪一场"；平台归属（platform）是本采集器的
        装配期常量，逐条盖章。
        """
        user_id = str(getattr(bili_msg, "open_id", None) or "")
        user_name = str(getattr(bili_msg, "uname", None) or "unknown")
        if not user_id:
            # 身份键缺失即告警并丢弃：落库列 user_id NOT NULL，兜底值会让
            # 多个无 id 用户退化成同一行、身份互相混淆——宁缺毋滥
            self.logger.warning(
                f"B 站消息缺失 open_id，丢弃（防多用户退化混淆）: cmd={bili_msg.cmd}, uname={user_name!r}"
            )
            return None
        timestamp_ms = int(bili_msg.timestamp * 1000) if bili_msg.timestamp else now_ms()
        # 开放平台只给 open_id（账号 uid 已废弃、恒为 0），并且 open_id 可能按应用划分：
        # 标明 ID 种类与发出它的应用，记录器才能把它和账号 uid 区分开、换应用时不混淆
        # 六类消息模型（弹幕/进房/礼物/SC/上舰/点赞）都有 uface 字段（头像图床 URL）
        user = RoomMessageUser(
            id=user_id,
            name=user_name,
            id_kind="open",
            open_app_id=self.app_id,
            avatar_url=str(getattr(bili_msg, "uface", "") or ""),
        )

        if isinstance(bili_msg, DanmakuMessage):
            self.logger.debug(f"[弹幕] {bili_msg.uname}: {bili_msg.msg}")
            return RoomMessagePayload(
                message_type="danmaku",
                platform=_PLATFORM,
                user=user,
                content=bili_msg.msg,
                message_id=bili_msg.msg_id,
                timestamp_ms=timestamp_ms,
            )

        if isinstance(bili_msg, EnterMessage):
            self.logger.debug(f"[进入] {bili_msg.uname} 进入了直播间")
            return RoomMessagePayload(
                message_type="enter",
                platform=_PLATFORM,
                user=user,
                content="",
                timestamp_ms=timestamp_ms,
            )

        if isinstance(bili_msg, LikeMessage):
            # like_count 是官方对单一用户最近 2 秒的点赞聚合值（0 次推送无意义，丢弃）
            if bili_msg.like_count <= 0:
                self.logger.debug(f"[点赞] {bili_msg.uname} 聚合次数为 0，跳过")
                return None
            self.logger.debug(f"[点赞] {bili_msg.uname} 点赞 x{bili_msg.like_count}")
            return RoomMessagePayload(
                message_type="like",
                platform=_PLATFORM,
                user=user,
                content="",
                like=LikeInfo(
                    like_num=bili_msg.like_count,
                    fans_medal_level=bili_msg.fans_medal_level,
                    fans_medal_name=bili_msg.fans_medal_name,
                    msg_id=bili_msg.msg_id,
                ),
                timestamp_ms=timestamp_ms,
            )

        if isinstance(bili_msg, GiftMessage):
            # 数量规则遗留：B 站连击消息的推送模式（每条都推 vs 只推终结）未实测，
            # 暂维持 max(gift_num, combo_count)；combo_id 已结构化，具备后续按
            # 连击归并的去重条件。raw_data 落全量原始消息供实测后修正规则。
            actual_num = max(bili_msg.gift_num, bili_msg.combo_info.combo_count)
            gift_name = bili_msg.gift_name or "礼物"
            currency = CURRENCY_GOLD if bili_msg.paid else CURRENCY_SILVER
            self.logger.debug(f"[礼物] {bili_msg.uname} 送出了 {actual_num} 个 {gift_name}")
            return RoomMessagePayload(
                message_type="gift",
                platform=_PLATFORM,
                user=user,
                content="",
                # 顶层补传礼物 msg_id，供规划器渲染 [id:...] 并在回执链精确反查回复目标
                message_id=bili_msg.msg_id,
                gift=GiftInfo(
                    name=gift_name,
                    count=actual_num,
                    gift_id=bili_msg.gift_id,
                    unit_price=bili_msg.price,
                    total_price=bili_msg.price * actual_num,
                    paid_price=bili_msg.r_price * actual_num,
                    currency=currency,
                    combo_id=bili_msg.combo_info.combo_id,
                    combo_count=bili_msg.combo_info.combo_count,
                    combo_gift=bili_msg.combo_gift,
                    blind_gift_id=bili_msg.blind_gift.blind_gift_id,
                    guard_level=bili_msg.guard_level,
                    fans_medal_level=bili_msg.fans_medal_level,
                    fans_medal_name=bili_msg.fans_medal_name,
                    msg_id=bili_msg.msg_id,
                    raw_data=json.dumps(bili_msg.raw_data, ensure_ascii=False) if bili_msg.raw_data else "",
                ),
                timestamp_ms=timestamp_ms,
            )

        if isinstance(bili_msg, SuperChatMessage):
            self.logger.debug(f"[SC] {bili_msg.uname}: {bili_msg.message}")
            sc_message_id = str(bili_msg.message_id) if bili_msg.message_id else ""
            return RoomMessagePayload(
                message_type="super_chat",
                platform=_PLATFORM,
                user=user,
                content=bili_msg.message,
                # 顶层补传醒目留言 message_id，供规划器渲染 [id:...] 并在回执链精确反查回复目标
                message_id=sc_message_id,
                sc=SuperChatInfo(
                    total_price=bili_msg.rmb * RMB_TO_GOLD_COIN,
                    currency=CURRENCY_GOLD,
                    start_time=bili_msg.start_time,
                    end_time=bili_msg.end_time,
                    guard_level=bili_msg.guard_level,
                    fans_medal_level=bili_msg.fans_medal_level,
                    fans_medal_name=bili_msg.fans_medal_name,
                    message_id=sc_message_id,
                    raw_data=json.dumps(bili_msg.raw_data, ensure_ascii=False) if bili_msg.raw_data else "",
                ),
                timestamp_ms=timestamp_ms,
            )

        if isinstance(bili_msg, GuardMessage):
            guard_name = GUARD_LEVEL_NAMES.get(bili_msg.guard_level, DEFAULT_GUARD_NAME)
            self.logger.debug(f"[上舰] {bili_msg.uname} 开通了{guard_name}")
            return RoomMessagePayload(
                message_type="guard",
                platform=_PLATFORM,
                user=user,
                content=f"{bili_msg.uname} 开通了{guard_name}",
                # 顶层补传上舰 msg_id，供规划器渲染 [id:...] 并在回执链精确反查回复目标
                message_id=bili_msg.msg_id,
                guard=GuardInfo(
                    guard_level=bili_msg.guard_level,
                    guard_num=bili_msg.guard_num,
                    guard_unit=bili_msg.guard_unit,
                    total_price=bili_msg.price,
                    currency=CURRENCY_GOLD,
                    fans_medal_level=bili_msg.fans_medal_level,
                    fans_medal_name=bili_msg.fans_medal_name,
                    msg_id=bili_msg.msg_id,
                    raw_data=json.dumps(bili_msg.raw_data, ensure_ascii=False) if bili_msg.raw_data else "",
                ),
                timestamp_ms=timestamp_ms,
            )

        # 其余未识别类型：无对应 room.message.* 事件
        self.logger.debug(f"消息类型无对应 room.message.* 事件，跳过: {type(bili_msg).__name__}")
        return None
