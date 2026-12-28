"""
StorageRecorder —— 直播间消息流落库器

与 EventHistoryRecorder 同类（订阅事件→处理），但写目标不同：
- EventHistoryRecorder → 事件历史服务（dashboard 用）
- StorageRecorder       → SQLite 业务表（live chat 行业标准数据平面）

## 职责
- 订阅 ``room.message.#``（MQTT 风格通配），按 payload.message_type 分发。
  观众交往消息（弹幕/礼物/SC/上舰/进房/点赞）在判场次之前先经 ``PrivacyService`` 处理遗忘命令、撤回短语与不记录名单：
  - 非模拟弹幕命中遗忘命令 → 立即进不记录名单、记宽限删除请求、遮名，本条弹幕不落库（开播前后同样生效）
  - 非模拟弹幕命中撤回短语且有待执行删除 → 移出名单、清删除请求，本条弹幕照常落库
  - 命中不记录名单 → 不建观众、不计统计；弹幕与上舰文本行不落库，礼物/SC/上舰购买表只存金额、类型、时刻；
    进房/点赞明细不落、来访记账不发生
  - 其余消息照常归属场次、解析观众身份并落库（正式场首笔交往事件同步计入 ``viewers.sessions_count``——
    弹幕、进房、点赞都触发同一条来访链；进房/点赞明细落 ``viewer_visits`` / ``viewer_likes``，
    弹幕/礼物/SC/上舰落原有明细表）
- 订阅 ``streamer.speech`` 业务事件（主播发言），先将本场遮名集合中的昵称替换为"一位观众"，
  携带 ``utterance_id`` 与 ``memory_refs`` 写入 ``live_chat``（sender_role="assistant"，message_type="speak"）。
- 订阅 ``tts.utterance.dropped``（播放队列确知未送达观众面前的句子），按 ``utterance_id`` 写 ``dropped_at_ms``；
  未命中台词行时记告警并统计本场缺失次数，在下播日志输出供观测。
- 订阅 ``live.ended``：输出本场没送达标记未命中次数、清空本场内存遮名集合，并在未交由主播下播整理托管时触发到期清理。
- 订阅 ``game.*``（milestone / attention_required / error），写入 game_events 表。
- 订阅 ``game.place.noted``（记住、忘掉、走近、离开一个记住的地点），写成 game_events 里 ``place_*`` 类型的行，
  只给下播整理认地点用。
- 订阅 ``task.changed``，委派型任务的受理与终态写成 game_events 里 ``delegation_*`` 类型的行（发起方、
  发起方原话、终态摘要、时刻，按任务号配对）：下播整理拿它核对"她说做好了"，续播时据此认领重启前没了结的委派。
- 启动时把库里还挂着受理的委派一律记成被打断（上一个进程留下的，不会再有终态）：续播、直接开新场、
  手动收尾残留场都一样，下播整理不会把它们当成还在做。委派记录只由本落库器写，主播侧只读。
- 游戏 Agent 代发的"停了没交付"上报（``report_kind=undelivered``）不落成游戏事件行：同一件事委派记录里
  已有终态行，固定的那句落成阶段汇报会越积越多、进记忆检索污染回忆。
- 写入异常降级：单条失败 try/except 记 error 日志，不抛出、不影响主循环。
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from src.modules.config.storage_schemas import ViewerIdentityConfig
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.game import GameSelfObservedPayload
from src.modules.events.payloads.game_place import GamePlacePayload
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.events.payloads.room import RoomMessagePayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.events.payloads.utterance import UtteranceDroppedPayload
from src.modules.logging import get_logger
from src.modules.storage.game_player_recorder import GamePlayerRecorder
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.evidence import format_self_observation
from src.modules.storage.repos import ChatRepo, EventRepo, GamePlayerRepo, ViewerRepo
from src.modules.storage.repos.events import INVENTORY_OBSERVED_EVENT, TASK_SUCCEEDED_EVENT
from src.modules.storage.retention import RetentionService
from src.modules.storage.task_summary import format_task_summary
from src.modules.tools.tasks import TASK_SUCCEEDED, ENDED_EXECUTION_STATES, owner_agent_of
from src.modules.utils.time_utils import now_ms

if TYPE_CHECKING:
    from src.modules.events.event_bus import EventBus
    from src.modules.session.manager import LiveSessionManager


logger = get_logger("StorageRecorder")


_ROOM_MESSAGE_WILDCARD = CoreEvents.ROOM_MESSAGE_WILDCARD
_GAME_EVENT_WILDCARD = "game.*"
# 观众交往消息：进隐私入口（遗忘命令/撤回短语/不记录名单）与观众身份解析
_VIEWER_MESSAGE_TYPES = frozenset({"danmaku", "gift", "super_chat", "guard", "enter", "like"})
_DAY_MS = 86_400_000
# 启动收尾给上一个进程留下、没了结的委派记的终态摘要（下播整理核对时读到）
_INTERRUPTED_DELEGATION_SUMMARY = "重启前在做，被打断了，做到哪不确定"
# provider 型任务终态成功落库时的短窗去重时长（毫秒）与去重表容量上限
_PROVIDER_SUCCESS_DEDUP_MS = 10_000
_PROVIDER_DEDUP_CACHE_MAX = 64
# TaskRecords 在调用方未提供 summary 时自动合成的占位前缀，不算有效行为事实
_SYNTHETIC_STATUS_PREFIX = "状态变化 "
# 非游戏 Agent 归属名单：其 provider 异步任务不属于游戏内行为事实，不写入 game_events
_NON_GAME_AGENT_OWNERS = frozenset({"streamer"})


class StorageRecorder:
    """直播间行为流落库器。"""

    def __init__(
        self,
        event_bus: "EventBus",
        chat_repo: ChatRepo,
        viewer_repo: ViewerRepo,
        event_repo: EventRepo,
        *,
        session_manager: Optional["LiveSessionManager"] = None,
        name_match_window_ms: Optional[int] = None,
        privacy: Optional[PrivacyService] = None,
        retention: Optional[RetentionService] = None,
        cleanup_on_live_ended: bool = True,
        game_player_repo: Optional[GamePlayerRepo] = None,
    ) -> None:
        self.event_bus = event_bus
        self.chat_repo = chat_repo
        self.viewer_repo = viewer_repo
        self.event_repo = event_repo
        self._session_manager = session_manager
        self._name_match_window_ms = (
            name_match_window_ms
            if name_match_window_ms is not None
            else ViewerIdentityConfig().name_match_window_days * _DAY_MS
        )
        self._privacy = privacy
        self._retention = retention
        self._cleanup_on_live_ended = cleanup_on_live_ended
        # 游戏里的人：游戏公屏、她在游戏公屏说的话、玩家互动落玩家表与游戏公屏表（随本落库器一起起停）
        # 游戏里的人：不记录名单里的玩家再出现也不记，名单查询走隐私服务
        self._game_players = (
            GamePlayerRecorder(event_bus, game_player_repo, privacy) if game_player_repo is not None else None
        )
        self._game_player_repo = game_player_repo
        self._dropped_miss_count = 0
        self._subscriptions: dict[str, Callable] = {}
        self._started = False
        # 在写的用户可见文本处理数：主播 Agent 的下播收尾要等最后几句台词与观众消息
        # 落库之后再清遮名、执行删除（见 wait_writes_idle）。事件回调都在同一个事件
        # 循环里跑，计数不需要加锁
        self._writes_in_flight = 0
        self._writes_idle = asyncio.Event()
        self._writes_idle.set()
        # provider 型终态成功事件短窗去重表：(场次主键, 游戏名, 行为摘要) -> 最近写入时刻（毫秒）
        self._recent_provider_success: dict[tuple[int, str, str, str], int] = {}

    def set_cleanup_on_live_ended(self, enabled: bool) -> None:
        """由主播 Agent 接管下播清理时置 False。

        接管后本类不在 ``live.ended`` 里清遮名、也不跑到期清理——主播 Agent
        还要等道别那一轮落库、队尾台词播完、本场整理跑完，才调 ``finish_stream_end``；
        没人接管（没有主播 Agent，或它在启动时就已停止）时保持原行为。
        """
        self._cleanup_on_live_ended = enabled

    async def wait_writes_idle(self, *, timeout_ms: int = 15_000) -> bool:
        """等当前在写的观众消息与主播台词落库；全部写完返回 True，等满上限返回 False。

        下播收尾用的时序口：清遮名与执行删除必须排在最后几句台词写库之后，否则
        道别句里的观众昵称会漏出、整理也会读到已删的观众。只等"已经在写"的处理，
        不拦之后新到的事件（那时场次已经结算，事件归属不到场次、不会再写）。
        """
        if self._writes_in_flight == 0:
            return True
        try:
            await asyncio.wait_for(self._writes_idle.wait(), timeout=max(1, int(timeout_ms)) / 1000)
        except asyncio.TimeoutError:
            logger.warning(
                f"等下播写库落完超时（{timeout_ms} 毫秒，仍有 {self._writes_in_flight} 个处理在写），照常继续清理"
            )
            return False
        return True

    async def finish_stream_end(self, *, clear_masks: bool = True) -> None:
        """下播收尾：先执行保留期与到期待删观众的清理，最后清空本场遮名集合。

        由主播 Agent 在道别、队尾与下播整理都结束后调用（遮名要留到最后一句台词写库）；
        没有主播 Agent 接管时由 ``_on_live_ended`` 自己调。``clear_masks=False`` 用于
        道别期间已经开了新场次的情形：旧场次照样跑清理，但新场次刚记下的遮名不能被抹掉。
        """
        if self._retention is not None:
            await self._retention.run_cleanup(after_stream_end=True)
        if self._privacy is not None and clear_masks:
            self._privacy.clear_session_masks()

    def _tracked(self, handler: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        """把写库回调包一层在写计数：收尾等库时能知道还有没有处理在写。"""

        async def _wrapped(event_name: str, payload: Any, source: str) -> None:
            self._writes_in_flight += 1
            self._writes_idle.clear()
            try:
                await handler(event_name, payload, source)
            finally:
                self._writes_in_flight = max(0, self._writes_in_flight - 1)
                if self._writes_in_flight == 0:
                    self._writes_idle.set()

        return _wrapped

    async def start(self) -> None:
        """订阅行为流、发言、丢弃、游戏与下播事件。"""
        if self._started:
            logger.debug("StorageRecorder 已启动，跳过重复订阅")
            return
        handler = self._tracked(self._on_room_message)
        self.event_bus.on(
            _ROOM_MESSAGE_WILDCARD,
            handler,
            model_class=RoomMessagePayload,
        )
        self._subscriptions[_ROOM_MESSAGE_WILDCARD] = handler

        speech_handler = self._tracked(self._on_streamer_speech)
        self.event_bus.on(
            CoreEvents.STREAMER_SPEECH,
            speech_handler,
            model_class=StreamerSpeechPayload,
        )
        self._subscriptions[CoreEvents.STREAMER_SPEECH] = speech_handler

        dropped_handler = self._on_utterance_dropped
        self.event_bus.on(
            CoreEvents.TTS_UTTERANCE_DROPPED,
            dropped_handler,
            model_class=UtteranceDroppedPayload,
        )
        self._subscriptions[CoreEvents.TTS_UTTERANCE_DROPPED] = dropped_handler

        game_handler = self._on_game_event
        self.event_bus.on(
            _GAME_EVENT_WILDCARD,
            game_handler,
            model_class=GamePayload,
        )
        self._subscriptions[_GAME_EVENT_WILDCARD] = game_handler

        # 地点动静是三层名，单层 game.* 接不住：显式订阅，落成 place_* 类型的游戏事件行
        place_handler = self._on_place_noted
        self.event_bus.on(
            CoreEvents.GAME_PLACE_NOTED,
            place_handler,
            model_class=GamePlacePayload,
        )
        self._subscriptions[CoreEvents.GAME_PLACE_NOTED] = place_handler

        # 跨维度事件是三层身体事件，单层 game.* 接不住：显式订阅写入 game_events（event_type="dimension_changed"），
        # 让去下界/末地等真实跨维度经历能进入场次概览并作为下播整理证源
        dimension_handler = self._on_dimension_changed
        self.event_bus.on(
            CoreEvents.GAME_BODY_DIMENSION_CHANGED,
            dimension_handler,
            model_class=BodyEventPayload,
        )
        self._subscriptions[CoreEvents.GAME_BODY_DIMENSION_CHANGED] = dimension_handler

        # 物品交付事实（往他人容器存物 / 朝玩家扔出物品）：三层身体事件，单层 game.* 接不住，
        # 显式订阅并落 game_events（event_type="item_delivery"），供场内回执校验与下播核对作证
        others_things_handler = self._on_others_things_touched
        self.event_bus.on(
            CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
            others_things_handler,
            model_class=BodyEventPayload,
        )
        self._subscriptions[CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED] = others_things_handler

        items_tossed_handler = self._on_items_tossed
        self.event_bus.on(
            CoreEvents.GAME_BODY_ITEMS_TOSSED,
            items_tossed_handler,
            model_class=BodyEventPayload,
        )
        self._subscriptions[CoreEvents.GAME_BODY_ITEMS_TOSSED] = items_tossed_handler
        self_observed_handler = self._on_self_observed
        self.event_bus.on(
            CoreEvents.GAME_SELF_OBSERVED,
            self_observed_handler,
            model_class=GameSelfObservedPayload,
        )
        self._subscriptions[CoreEvents.GAME_SELF_OBSERVED] = self_observed_handler

        # 委派记录：受理与终态各落一行，进度变化（running / 等定夺）不落
        task_handler = self._on_task_changed
        self.event_bus.on(
            CoreEvents.TASK_CHANGED,
            task_handler,
            model_class=TaskChangedPayload,
        )
        self._subscriptions[CoreEvents.TASK_CHANGED] = task_handler

        ended_handler = self._on_live_ended
        self.event_bus.on(
            CoreEvents.LIVE_ENDED,
            ended_handler,
            model_class=LiveEndedPayload,
        )
        self._subscriptions[CoreEvents.LIVE_ENDED] = ended_handler

        if self._game_players is not None:
            await self._game_players.start()

        await self._settle_interrupted_delegations()

        self._started = True
        logger.info(
            f"StorageRecorder 已订阅 {_ROOM_MESSAGE_WILDCARD}"
            f" + {CoreEvents.STREAMER_SPEECH}"
            f" + {CoreEvents.TTS_UTTERANCE_DROPPED}"
            f" + {_GAME_EVENT_WILDCARD}"
            f" + {CoreEvents.GAME_PLACE_NOTED}"
            f" + {CoreEvents.GAME_BODY_DIMENSION_CHANGED}"
            f" + {CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED}"
            f" + {CoreEvents.GAME_BODY_ITEMS_TOSSED}"
            f" + {CoreEvents.TASK_CHANGED}"
            f" + {CoreEvents.LIVE_ENDED}"
        )

    async def stop(self) -> None:
        """取消订阅。"""
        for event_name, handler in list(self._subscriptions.items()):
            try:
                self.event_bus.off(event_name, handler)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"取消订阅 {event_name} 失败: {exc}")
        self._subscriptions.clear()
        if self._game_players is not None:
            await self._game_players.stop()
        self._started = False
        logger.info("StorageRecorder 已停止")

    _SILVER_CURRENCIES = frozenset({"bilibili_silver_coin"})

    @staticmethod
    def _is_paid_currency(currency: str) -> bool:
        """币种是否计付费：银瓜子（免费礼物）与空币种（调试数据）不计。"""
        return bool(currency) and currency not in StorageRecorder._SILVER_CURRENCIES

    async def _on_room_message(
        self,
        event_name: str,
        payload: RoomMessagePayload,
        source: str,
    ) -> None:
        """room.message.* 通配回调：先过隐私入口，再归属场次写入对应明细表。"""
        try:
            msg_type = payload.message_type

            # 隐私入口排在判场次之前：开播前、下播后发的"忘了我"与撤回短语同样立即生效
            if msg_type in _VIEWER_MESSAGE_TYPES and self._privacy is not None:
                disposition = await self._privacy.process_incoming_viewer_message(
                    platform=payload.platform,
                    id_kind=payload.user.id_kind,
                    external_id=payload.user.id,
                    open_app_id=payload.user.open_app_id,
                    user_name=payload.user.name,
                    message_type=msg_type,
                    content=payload.content or "",
                    message_id=payload.message_id or None,
                    simulated=payload.simulated,
                    timestamp_ms=payload.timestamp_ms,
                )
                if disposition == "forget_command":
                    return
                if disposition == "forget_listed":
                    await self._persist_forgotten_viewer_payment(payload)
                    return

            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(
                    f"{_ROOM_MESSAGE_WILDCARD} 事件无法归属场次（未开启显式场次），跳过落库（message_type={msg_type}）"
                )
                return
            viewer_id = await self._resolve_viewer(payload) if msg_type in _VIEWER_MESSAGE_TYPES else None
            id_kind = payload.user.id_kind if msg_type in _VIEWER_MESSAGE_TYPES else ""
            if msg_type == "danmaku":
                await self.chat_repo.insert_live_chat(
                    live_session_id=live_pk,
                    timestamp_ms=payload.timestamp_ms,
                    platform=payload.platform,
                    sender_role="viewer",
                    sender_id=payload.user.id,
                    sender_name=payload.user.name,
                    content=payload.content or "",
                    message_type=msg_type,
                    message_id=payload.message_id or None,
                    simulated=payload.simulated,
                    viewer_id=viewer_id,
                    id_kind=id_kind,
                )
                if viewer_id is not None:
                    await self.viewer_repo.record_message(
                        viewer_id=viewer_id,
                        timestamp_ms=payload.timestamp_ms,
                        live_session_id=live_pk,
                        simulated=payload.simulated,
                    )
                return
            if msg_type == "gift":
                gift = payload.gift
                if gift is None:
                    logger.debug("gift 事件 payload.gift 为空，跳过（采集器层补字段）")
                    return
                await self.chat_repo.insert_gift(
                    live_session_id=live_pk,
                    timestamp_ms=payload.timestamp_ms,
                    platform=payload.platform,
                    user_id=payload.user.id,
                    user_name=payload.user.name,
                    gift_name=gift.name,
                    quantity=int(gift.count),
                    gift_id=gift.gift_id,
                    unit_price=gift.unit_price,
                    total_price=gift.total_price,
                    paid_price=gift.paid_price,
                    currency=gift.currency,
                    guard_level=gift.guard_level,
                    fans_medal_level=gift.fans_medal_level,
                    fans_medal_name=gift.fans_medal_name,
                    combo_id=gift.combo_id,
                    combo_count=gift.combo_count,
                    combo_gift=gift.combo_gift,
                    blind_gift_id=gift.blind_gift_id,
                    msg_id=gift.msg_id,
                    raw_data=gift.raw_data or None,
                    simulated=payload.simulated,
                    viewer_id=viewer_id,
                    id_kind=id_kind,
                )
                if viewer_id is None:
                    return
                await self.viewer_repo.record_gift(viewer_id=viewer_id, timestamp_ms=payload.timestamp_ms)
                if self._is_paid_currency(gift.currency):
                    await self.viewer_repo.record_paid(
                        viewer_id=viewer_id, amount=gift.total_price, timestamp_ms=payload.timestamp_ms
                    )
                return
            if msg_type == "super_chat":
                sc = payload.sc
                if sc is None:
                    logger.debug("super_chat 事件 payload.sc 为空，跳过")
                    return
                await self.chat_repo.insert_super_chat(
                    live_session_id=live_pk,
                    timestamp_ms=payload.timestamp_ms,
                    platform=payload.platform,
                    user_id=payload.user.id,
                    user_name=payload.user.name,
                    message=payload.content or "",
                    total_price=sc.total_price,
                    currency=sc.currency,
                    start_time=sc.start_time,
                    end_time=sc.end_time,
                    guard_level=sc.guard_level,
                    fans_medal_level=sc.fans_medal_level,
                    fans_medal_name=sc.fans_medal_name,
                    message_id=sc.message_id,
                    raw_data=sc.raw_data or None,
                    simulated=payload.simulated,
                    viewer_id=viewer_id,
                    id_kind=id_kind,
                )
                if viewer_id is not None and self._is_paid_currency(sc.currency):
                    await self.viewer_repo.record_paid(
                        viewer_id=viewer_id, amount=sc.total_price, timestamp_ms=payload.timestamp_ms
                    )
                return
            if msg_type == "guard":
                guard = payload.guard
                if guard is not None:
                    await self.chat_repo.insert_guard(
                        live_session_id=live_pk,
                        timestamp_ms=payload.timestamp_ms,
                        platform=payload.platform,
                        user_id=payload.user.id,
                        user_name=payload.user.name,
                        guard_level=guard.guard_level,
                        guard_num=guard.guard_num,
                        guard_unit=guard.guard_unit,
                        total_price=guard.total_price,
                        currency=guard.currency,
                        fans_medal_level=guard.fans_medal_level,
                        fans_medal_name=guard.fans_medal_name,
                        msg_id=guard.msg_id,
                        raw_data=guard.raw_data or None,
                        simulated=payload.simulated,
                        viewer_id=viewer_id,
                        id_kind=id_kind,
                    )
                    if viewer_id is not None and self._is_paid_currency(guard.currency):
                        await self.viewer_repo.record_paid(
                            viewer_id=viewer_id, amount=guard.total_price, timestamp_ms=payload.timestamp_ms
                        )
                else:
                    logger.debug("guard 事件 payload.guard 为空，仅落 live_chat 文本行")
                await self.chat_repo.insert_live_chat(
                    live_session_id=live_pk,
                    timestamp_ms=payload.timestamp_ms,
                    platform=payload.platform,
                    sender_role="viewer",
                    sender_id=payload.user.id,
                    sender_name=payload.user.name,
                    content=payload.content or "",
                    message_type=msg_type,
                    message_id=payload.message_id or None,
                    simulated=payload.simulated,
                    viewer_id=viewer_id,
                    id_kind=id_kind,
                )
                return
            if msg_type == "partner_speech":
                await self.chat_repo.insert_live_chat(
                    live_session_id=live_pk,
                    timestamp_ms=payload.timestamp_ms,
                    platform=payload.platform,
                    sender_role="partner",
                    sender_id=payload.user.id,
                    sender_name=payload.user.name,
                    content=payload.content or "",
                    message_type=msg_type,
                    message_id=payload.message_id or None,
                    simulated=payload.simulated,
                )
                return
            if msg_type == "enter":
                # 每次进房一行、不去重：重连与真实往返的区分留给查询层按时间窗合并
                if viewer_id is not None:
                    await self.viewer_repo.record_visit(
                        viewer_id=viewer_id,
                        timestamp_ms=payload.timestamp_ms,
                        live_session_id=live_pk,
                        simulated=payload.simulated,
                    )
                else:
                    logger.debug(f"enter 事件观众身份解析失败，进房明细不落、来访不计（live_session_id={live_pk}）")
                return
            if msg_type == "like":
                like = payload.like
                if like is None:
                    logger.debug("like 事件 payload.like 为空，跳过（采集器层补字段）")
                    return
                if viewer_id is not None:
                    await self.viewer_repo.record_like(
                        viewer_id=viewer_id,
                        like_num=like.like_num,
                        timestamp_ms=payload.timestamp_ms,
                        live_session_id=live_pk,
                        simulated=payload.simulated,
                    )
                else:
                    logger.debug(f"like 事件观众身份解析失败，点赞明细不落、计数不计（live_session_id={live_pk}）")
                return
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入失败（event={event_name}, message_type={getattr(payload, 'message_type', '?')}, "
                f"simulated={getattr(payload, 'simulated', '?')}): {exc}",
                exc=True,
            )

    async def _persist_forgotten_viewer_payment(self, payload: RoomMessagePayload) -> None:
        """不记录名单观众：弹幕与身份不落库，付费三表只存金额、类型与时刻。"""
        msg_type = payload.message_type
        if msg_type == "danmaku":
            return
        live_pk = await self._resolve_live_pk(payload.live_session_id)
        if live_pk is None:
            return
        if msg_type == "gift" and payload.gift is not None:
            gift = payload.gift
            await self.chat_repo.insert_gift(
                live_session_id=live_pk,
                timestamp_ms=payload.timestamp_ms,
                platform=payload.platform,
                user_id="",
                user_name="",
                gift_name=gift.name,
                quantity=int(gift.count),
                gift_id=gift.gift_id,
                unit_price=gift.unit_price,
                total_price=gift.total_price,
                paid_price=gift.paid_price,
                currency=gift.currency,
                raw_data=None,
                simulated=payload.simulated,
                viewer_id=None,
                id_kind="",
            )
            return
        if msg_type == "super_chat" and payload.sc is not None:
            sc = payload.sc
            await self.chat_repo.insert_super_chat(
                live_session_id=live_pk,
                timestamp_ms=payload.timestamp_ms,
                platform=payload.platform,
                user_id="",
                user_name="",
                message="",
                total_price=sc.total_price,
                currency=sc.currency,
                start_time=sc.start_time,
                end_time=sc.end_time,
                raw_data=None,
                simulated=payload.simulated,
                viewer_id=None,
                id_kind="",
            )
            return
        if msg_type == "guard" and payload.guard is not None:
            guard = payload.guard
            await self.chat_repo.insert_guard(
                live_session_id=live_pk,
                timestamp_ms=payload.timestamp_ms,
                platform=payload.platform,
                user_id="",
                user_name="",
                guard_level=guard.guard_level,
                guard_num=guard.guard_num,
                guard_unit=guard.guard_unit,
                total_price=guard.total_price,
                currency=guard.currency,
                raw_data=None,
                simulated=payload.simulated,
                viewer_id=None,
                id_kind="",
            )

    async def _on_streamer_speech(
        self,
        event_name: str,
        payload: StreamerSpeechPayload,
        source: str,
    ) -> None:
        """``streamer.speech`` 回调：遮名后写入 live_chat（带 utterance_id 与 memory_refs）。"""
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(
                    f"{CoreEvents.STREAMER_SPEECH} 事件无法归属场次（未开启显式场次或未盖章），"
                    f"跳过落库（utterance_id={payload.utterance_id}）",
                )
                return
            masked_text = self._privacy.mask_speech(payload.text) if self._privacy is not None else payload.text
            memory_refs_json = json.dumps(payload.memory_refs, ensure_ascii=False) if payload.memory_refs else None
            reply_player_id = await self._reply_player_id(payload)
            await self.chat_repo.insert_live_chat(
                live_session_id=live_pk,
                timestamp_ms=payload.timestamp_ms,
                platform=self._speech_platform(),
                sender_role="assistant",
                sender_name="主播",
                content=masked_text,
                message_type="speak",
                reply_to_message_id=payload.reply_to_message_id or None,
                simulated=False,
                utterance_id=payload.utterance_id or None,
                memory_refs=memory_refs_json,
                emotion=payload.emotion or None,
                emotion_intensity=payload.emotion_intensity,
                reply_player_id=reply_player_id,
            )
            if payload.target_user_id:
                viewer_id = await self.viewer_repo.find_viewer_id(
                    platform=self._speech_platform(), external_id=payload.target_user_id
                )
                if viewer_id is None:
                    logger.debug(f"被回复的观众未建档，跳过被回复计数（target_user_id={payload.target_user_id}）")
                else:
                    viewer = await self.viewer_repo.get_viewer(viewer_id=viewer_id)
                    if viewer is not None and viewer.forget_requested_at_ms is not None:
                        logger.debug(f"被回复的观众处于宽限删除期，跳过被回复计数（viewer_id={viewer_id}）")
                    else:
                        await self.viewer_repo.record_replied(viewer_id=viewer_id, timestamp_ms=payload.timestamp_ms)
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入主播发言失败（event={event_name}, "
                f"utterance_id={getattr(payload, 'utterance_id', '?')}）：{exc}",
                exc=True,
            )

    async def _reply_player_id(self, payload: StreamerSpeechPayload) -> Optional[int]:
        """这句台词在回应的游戏玩家：本回合只有他一位开口时发言事件带着他的 UUID，按玩家表认出主键。

        玩家表里还没有他（落库器还没写到、或已被删除）时不记，读失败也只记日志：台词照常落库。
        """
        if not payload.reply_player_uuid or self._game_player_repo is None:
            return None
        try:
            player = await self._game_player_repo.find_player(
                game=payload.reply_player_game, uuid=payload.reply_player_uuid
            )
        except Exception as exc:  # noqa: BLE001 - 认不出回应对象不挡台词落库
            logger.warning(f"认台词在回应哪位玩家失败，这句不记对象: {exc}", exc=exc)
            return None
        return player.id if player is not None else None

    async def _on_utterance_dropped(
        self,
        event_name: str,
        payload: UtteranceDroppedPayload,
        source: str,
    ) -> None:
        """``tts.utterance.dropped`` 回调：按 utterance_id 标记台词没送达。"""
        try:
            updated = await self.chat_repo.mark_utterance_dropped(
                utterance_id=payload.utterance_id,
                dropped_at_ms=payload.timestamp_ms,
            )
            if not updated and payload.reason == "segment_interrupted":
                # 杂谈档一段话拆成几句连播，后半句只在播放队列里有编号、没有独立台词行：
                # 插断作废时找不到行是预期的，整段按说过一半保留在开头那句的台词行里
                logger.debug(f"插断作废的段落后半句没有独立台词行: utterance_id={payload.utterance_id}")
            elif not updated:
                self._dropped_miss_count += 1
                logger.warning(
                    f"没送达标记找不到台词行（按已说过保留）: utterance_id={payload.utterance_id}, "
                    f"reason={payload.reason}, 本场累计未命中={self._dropped_miss_count}"
                )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                f"StorageRecorder 写入没送达标记失败（utterance_id={payload.utterance_id}）: {exc}",
                exc=True,
            )

    async def _on_live_ended(
        self,
        event_name: str,
        payload: LiveEndedPayload,
        source: str,
    ) -> None:
        """``live.ended`` 回调：输出本场生产计数；没被主播 Agent 接管时执行下播清理。

        主播 Agent 在运行时接管（``set_cleanup_on_live_ended(False)``）：它要等道别那一轮
        落库、队尾台词播完、本场整理跑完才调 ``finish_stream_end``，这里只记生产计数，
        不提前清遮名、也不提前删除观众——否则道别句里的昵称会漏出、整理会读到已删的观众。
        """
        try:
            miss_count = self._dropped_miss_count
            self._dropped_miss_count = 0
            logger.info(f"场次 #{payload.live_session_id} 收播写入统计: 没送达标记找不到台词行次数={miss_count}")
            if not self._cleanup_on_live_ended:
                logger.debug(f"场次 #{payload.live_session_id} 的下播清理由主播 Agent 接管，记录器不在此清理")
                return
            await self.finish_stream_end()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"StorageRecorder 下播收尾失败（session={payload.live_session_id}）: {exc}", exc=True)

    async def _on_game_event(
        self,
        event_name: str,
        payload: GamePayload,
        source: str,
    ) -> None:
        """``game.*`` 通配回调：游戏里程碑/安全阀/异常写入 game_events 表。"""
        if payload.event_type == "report" and payload.report_kind == "undelivered":
            # 停了没交付：委派记录里已有这件委派的终态行；固定那句落成阶段汇报会越积越多、污染回忆
            return
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(f"game.* 事件无法归属场次，跳过落库（event_type={payload.event_type}）")
                return
            await self.event_repo.insert_game_event(
                live_session_id=live_pk,
                game=payload.game,
                event_type=payload.event_type,
                message=payload.message,
                scene=payload.scene or None,
                timestamp_ms=payload.timestamp_ms,
                save_id=payload.save_id,
                save_name=payload.save_name,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入游戏事件失败（event={event_name}, "
                f"event_type={getattr(payload, 'event_type', '?')}）：{exc}",
                exc=True,
            )

    async def _on_self_observed(
        self,
        event_name: str,
        payload: GameSelfObservedPayload,
        source: str,
    ) -> None:
        """``game.self.observed`` 回调：把背包与主手读数落成下播核验可读的证据行。"""
        message = format_self_observation(inventory=payload.inventory, mainhand=payload.held)
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(f"{event_name} 无法归属场次，跳过自身读数落库")
                return
            await self.event_repo.insert_game_event(
                live_session_id=live_pk,
                game=payload.game,
                event_type=INVENTORY_OBSERVED_EVENT,
                message=message,
                timestamp_ms=payload.timestamp_ms,
                save_id=payload.save_id,
                save_name=payload.save_name,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(f"StorageRecorder 写入自身读数失败（event={event_name}）：{exc}", exc=True)

    async def _settle_interrupted_delegations(self) -> None:
        """启动收尾：库里还挂着受理的委派都是上一个进程留下的，一律记成被打断。

        收尾失败只记日志：不挡落库器启动，这些委派留到下次启动再收。
        """
        current = now_ms()
        try:
            settled = await self.event_repo.settle_interrupted_delegations(
                text=_INTERRUPTED_DELEGATION_SUMMARY, timestamp_ms=current, accepted_before_ms=current
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(f"StorageRecorder 启动收尾没了结的委派失败：{exc}", exc=True)
            return
        if settled:
            names = "、".join(f"{record.task_id}（场次 {record.live_session_id}）" for record in settled)
            logger.info(f"启动收尾：上一个进程留下 {len(settled)} 件没了结的委派，记成被打断：{names}")

    @staticmethod
    def _format_provider_success_message(payload: TaskChangedPayload) -> str:
        """提取 provider 型终态成功任务的紧凑行为事实摘要；无有效内容或仅为占位状态文案时返回空串。"""
        snapshot = payload.snapshot if isinstance(payload.snapshot, dict) else {}
        raw_summary = " ".join(str(payload.summary or "").split())
        if raw_summary.startswith(_SYNTHETIC_STATUS_PREFIX):
            raw_summary = ""
        if not raw_summary:
            result_obj = snapshot.get("result")
            if isinstance(result_obj, dict):
                raw_summary = " ".join(str(result_obj.get("summary") or "").split())
        purpose = " ".join(str(snapshot.get("purpose") or "").split())
        return format_task_summary(raw_summary, purpose)

    @staticmethod
    def _extract_snapshot_save(snapshot: Any) -> tuple[str, str]:
        """从任务快照中尽力读取存档编号与显示名（缺省返回空串）。"""
        if not isinstance(snapshot, dict):
            return "", ""
        save_id = str(snapshot.get("save_id") or "").strip()
        save_name = str(snapshot.get("save_name") or "").strip()
        if not save_id and isinstance(snapshot.get("world"), dict):
            world = snapshot["world"]
            save_id = str(world.get("id") or "").strip()
            save_name = str(world.get("name") or "").strip()
        return save_id, save_name

    async def _persist_provider_task_success(self, payload: TaskChangedPayload) -> None:
        """将 provider 型异步/单步任务的真实成功终态经去重降噪落入 game_events（event_type=task_succeeded）。

        触发条件：``task.changed`` 收到 ``source='provider'`` 且 ``status='succeeded'`` 的非告警事件。
        执行顺序：提取有效行为摘要 -> 归属所属游戏 Agent 与场次 -> 短窗去重 -> 写入 ``game_events``，
        补齐单步成功行为的事实源，使下播核验与场次概览不再偏重失败里程碑。
        """
        message = self._format_provider_success_message(payload)
        if not message:
            return
        game = owner_agent_of(
            source=payload.source,
            initiator=payload.initiator,
            executor=payload.executor,
        ).strip()
        if not game or game.lower() in _NON_GAME_AGENT_OWNERS:
            return
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(f"provider 终态成功事件无法归属场次，跳过落库（task_id={payload.task_id}）")
                return
            ts = int(payload.timestamp_ms or 0)
            save_id, save_name = self._extract_snapshot_save(payload.snapshot)
            dedup_key = (live_pk, game, save_id, message)
            prev_ts = self._recent_provider_success.get(dedup_key)
            if prev_ts is not None and abs(ts - prev_ts) <= _PROVIDER_SUCCESS_DEDUP_MS:
                return
            if len(self._recent_provider_success) >= _PROVIDER_DEDUP_CACHE_MAX:
                self._recent_provider_success.clear()
            await self.event_repo.insert_game_event(
                live_session_id=live_pk,
                game=game,
                event_type=TASK_SUCCEEDED_EVENT,
                message=message,
                scene=payload.task_id or None,
                timestamp_ms=ts,
                save_id=save_id,
                save_name=save_name,
            )
            self._recent_provider_success[dedup_key] = ts
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入 provider 任务成功事件失败（task_id={payload.task_id}）：{exc}",
                exc=True,
            )

    async def _on_task_changed(
        self,
        event_name: str,
        payload: TaskChangedPayload,
        source: str,
    ) -> None:
        """``task.changed`` 回调：委派型任务落 ``delegation_*`` 记录，provider 型终态成功落 ``task_succeeded`` 事实行。

        受理行正文只存发起方自己的原话（受理时快照里的 own_words）：委派记录的全文附着来源对话，里面有
        观众昵称、弹幕原话与玩家游戏公屏原话，落库后删观众、删玩家只换得掉名字、换不掉原话。终态行正文
        是终态摘要；每行都记发起方。停滞提醒、running 与等定夺这类过程变化不落。
        """
        if payload.alert:
            return
        if payload.source == "provider":
            if payload.status == TASK_SUCCEEDED:
                await self._persist_provider_task_success(payload)
            return
        if payload.source != "agent":
            return
        if payload.status in ("accepted", "queued"):
            # 区分受理在做与入待办排队，续播恢复据此保留排队状态而不把待办提前激活为在做
            kind, text = payload.status, str((payload.snapshot or {}).get("own_words") or "")
        elif payload.status in ENDED_EXECUTION_STATES:
            kind, text = payload.status, payload.summary
        else:
            return
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(f"委派记录无法归属场次，跳过落库（task_id={payload.task_id}, status={payload.status}）")
                return
            await self.event_repo.insert_delegation_event(
                live_session_id=live_pk,
                game=payload.executor,
                task_id=payload.task_id,
                kind=kind,
                text=text,
                timestamp_ms=payload.timestamp_ms,
                initiator=payload.initiator,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入委派记录失败（task_id={payload.task_id}, status={payload.status}）：{exc}",
                exc=True,
            )

    async def _on_place_noted(
        self,
        event_name: str,
        payload: GamePlacePayload,
        source: str,
    ) -> None:
        """``game.place.noted`` 回调：地点动静写入 game_events（类型 ``place_<种类>``）。"""
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug(f"地点动静无法归属场次，跳过落库（kind={payload.kind}）")
                return
            await self.event_repo.insert_place_mark(
                live_session_id=live_pk,
                game=payload.game,
                kind=payload.kind,
                place=payload.place,
                distance=payload.distance,
                timestamp_ms=payload.timestamp_ms,
                save_id=payload.save_id,
                save_name=payload.save_name,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(f"StorageRecorder 写入地点动静失败（kind={getattr(payload, 'kind', '?')}）：{exc}", exc=True)

    async def _on_dimension_changed(
        self,
        event_name: str,
        payload: BodyEventPayload,
        source: str,
    ) -> None:
        """``game.body.dimension_changed`` 回调：跨维度迁移写入 game_events（event_type="dimension_changed"）。"""
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug("跨维度事件无法归属场次，跳过落库")
                return
            message = (payload.summary or "").strip() or "换了个维度"
            await self.event_repo.insert_game_event(
                live_session_id=live_pk,
                game=payload.game,
                event_type="dimension_changed",
                message=message,
                scene=None,
                timestamp_ms=payload.occurred_at_ms or payload.timestamp_ms,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入跨维度事件失败（event={event_name}, game={getattr(payload, 'game', '?')}）：{exc}",
                exc=True,
            )

    @staticmethod
    def _extract_others_things_action(details: Any) -> str:
        """提取动了他人容器/方块事件的动作类型，兼容顶层 action 与嵌套 others_things.action。"""
        if not isinstance(details, dict):
            return ""
        action = str(details.get("action") or "").strip().lower()
        if action:
            return action
        nested = details.get("others_things")
        if isinstance(nested, dict):
            return str(nested.get("action") or "").strip().lower()
        return ""

    async def _on_others_things_touched(
        self,
        event_name: str,
        payload: BodyEventPayload,
        source: str,
    ) -> None:
        """``game.body.others_things_touched`` 回调：仅存入他人容器（action=stored）落库为物品交付事实。"""
        # 仅当角色往他人容器存入物品时构成交付事实；取物、破块或改动一律不写 item_delivery
        if self._extract_others_things_action(payload.details) != "stored":
            return
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug("容器存入交付事件无法归属场次，跳过落库")
                return
            message = (payload.summary or "").strip() or "往他人容器存入了物品"
            await self.event_repo.insert_game_event(
                live_session_id=live_pk,
                game=payload.game,
                event_type="item_delivery",
                message=message,
                scene=None,
                timestamp_ms=payload.occurred_at_ms or payload.timestamp_ms,
                save_id=payload.save_id,
                save_name=payload.save_name,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入容器交付事件失败（event={event_name}, game={getattr(payload, 'game', '?')}）：{exc}",
                exc=True,
            )

    async def _on_items_tossed(
        self,
        event_name: str,
        payload: BodyEventPayload,
        source: str,
    ) -> None:
        """``game.body.items_tossed`` 回调：角色扔出物品落库为 game_events 的 item_delivery 交付事实。"""
        try:
            live_pk = await self._resolve_live_pk(payload.live_session_id)
            if live_pk is None:
                logger.debug("扔物交付事件无法归属场次，跳过落库")
                return
            message = (payload.summary or "").strip() or "扔出了物品"
            await self.event_repo.insert_game_event(
                live_session_id=live_pk,
                game=payload.game,
                event_type="item_delivery",
                message=message,
                scene=None,
                timestamp_ms=payload.occurred_at_ms or payload.timestamp_ms,
                save_id=payload.save_id,
                save_name=payload.save_name,
            )
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.error(
                f"StorageRecorder 写入扔物交付事件失败（event={event_name}, game={getattr(payload, 'game', '?')}）：{exc}",
                exc=True,
            )

    async def _resolve_viewer(self, payload: RoomMessagePayload) -> Optional[int]:
        try:
            result = await self.viewer_repo.resolve_viewer(
                platform=payload.platform,
                id_kind=payload.user.id_kind,
                external_id=payload.user.id,
                open_app_id=payload.user.open_app_id,
                user_name=payload.user.name,
                timestamp_ms=payload.timestamp_ms,
                simulated=payload.simulated,
                name_match_window_ms=self._name_match_window_ms,
                avatar_url=payload.user.avatar_url,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                f"观众身份解析失败，本条明细不带观众 ID、不计观众统计（{payload.platform}/{payload.user.id_kind}:"
                f"{payload.user.id}）：{exc}",
                exc=True,
            )
            return None
        if result.outcome == "linked_by_name":
            logger.info(
                f"新出现的观众 ID 按昵称关联到老观众（{payload.platform}/{payload.user.id_kind}:{payload.user.id}"
                f" → viewer {result.viewer_id}，昵称 {payload.user.name!r}）"
            )
        elif result.outcome == "pending":
            logger.info(
                f"新观众与老观众同名但超出关联时限或候选不唯一，已建档待人工确认（viewer {result.viewer_id}"
                f"，建议并入 viewer {result.candidate_id}，昵称 {payload.user.name!r}）"
            )
        return result.viewer_id

    def _speech_platform(self) -> str:
        if self._session_manager is None:
            return ""
        return getattr(self._session_manager, "platform", "") or ""

    async def _resolve_live_pk(self, stamped_pk: int = 0) -> Optional[int]:
        if stamped_pk and stamped_pk > 0:
            return stamped_pk
        if self._session_manager is None:
            return None
        try:
            return await self._session_manager.resolve_attribution_pk()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"场次归属解析失败，明细行跳过落库: {exc}")
            return None


__all__ = ["StorageRecorder"]
