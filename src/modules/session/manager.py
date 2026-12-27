"""直播场次管理（LiveSessionManager）。

场次 = 一段有开始/结束边界的直播时间段；房间/频道是场次之上的静态属性，
一房多场。本模块是场次的**唯一事实源**：

- 行级写入经 ``SessionRepo`` 的 live_sessions 领域方法（主键 AUTOINCREMENT）；
- 生命周期广播 ``live.started`` / ``live.ended`` 事件；
- 对下游（StorageRecorder / 场次盖章拦截器 / 模拟器 / Dashboard API）暴露
  ``resolve_pk()``——显式场次进行中返回其主键，否则返回 ``None``；归属解析
  另有 ``resolve_attribution_pk()``（场后发言归到最近一场已结束的场次）。

## 显式开启场次才落库

把"开场次"从进程启动的副作用变为**显式业务动作**：

- 进程启动**不**自动开新场次；
- 无显式场次期间 ``resolve_pk()`` 返回 ``None``——下游 StorageRecorder 等落库
  路径据此跳过；事件总线分发、WebUI 显示、Agent 决策链路照常工作（消息仅
  在内存流转，不写入 live_chat / gifts / super_chats）；
- 显式场次由手动开关或模拟器开启；结束时若无任何明细行则整行丢弃
  （空场次不留行）；
- 场次可删除（级联清明细），调试产生的场次随手清理。

## 中断残留场次：待决，不自动收尾

进程未正常退出（崩溃 / kill / 断电）会在库里留下未结算的"进行中"场次行。
启动期把它们标为**待决残留**（``pending_residual_pks``），不补结束时间也不
广播事件——收尾还是续播交用户拍板（WebUI 弹窗），无人拍板就一直保持待决：

- **续播**（``resume_session``）：把该行接回为本进程的进行中场次（纯内存
  操作，行本来就是未结算态），广播 ``live.started(resumed=True)``——归属
  解析、落库、主播对话历史全部接上，同一场直播不被切断；
- **收尾**（``discard_residual``）：沿用旧版自动收尾的语义补结束时间为最后活动时刻，
  不广播事件（主播本进程从未在播这一场，不触发道别与收播整理）；
- **开新场**（``open_session``）：待决残留自动收尾——用户用行动投了
  "不续播"的票，残留行不该一直挂着。

数据库零新增结构：待决态 = ``ended_at_ms IS NULL`` 的行 + 本进程内存中
``_active_pk`` 尚未认领它，检测用现成的未结算查询。

## 场后发言归到最近一场已结束的场次

一场直播结束到下一场开播之间，主播仍会说话（收播道别），观众仍会进房。
这些发言与消息属于刚结束的那一场，不属于"没有场次"——落库路径若一律按
"无进行中场次"跳过，它们在统计里凭空消失，事后也无从复盘上一场实际说了什么。

归属解析因此分两问：

- ``resolve_pk()``：显式场次**进行中**返回其主键，否则 ``None``——活跃语义，
  供需要"当下这一场"的调用方使用（对话记忆作用域、心跳统计落哪一行、
  模拟器世界窗口）；
- ``resolve_attribution_pk()``：进行中场次优先；没有进行中场次时回退**最近
  一场已结束的场次**；一场都没结束过则 ``None``（第一次开播前没有可归属的
  场次，保持 0 是合理的，不硬造）。

## 场次类型在开场时声明

每场开启时必须声明类型：正式（面向真实观众）或彩排（模拟、回放、调试）。
类型随 ``live.started`` / ``live.ended`` 广播，订阅方据此分流——主播记忆
只读同类场次的回顾，对外同步只认正式场。进行中的场次不改类型；已结算的
场次可经 ``set_session_kind`` 更正（存量回填判错时人手改）。

跨场次记忆由主播 Agent 的场次档案 / 观众画像承载（收播时整理），本模块不参与启动期补写。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, Callable, List, Literal, Optional

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload, WrapupStatePayload
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

from src.modules.storage.models.sessions import LiveSessionListItem
from src.modules.storage.repos import ChatRepo, SessionRepo
from src.modules.types.session_kind import SESSION_KIND_REHEARSAL, SessionKind

if TYPE_CHECKING:
    from src.modules.events.event_bus import EventBus

logger = get_logger("LiveSessionManager")

# 更正场次类型的三种结果：已改 / 类型本来就是目标值（未动任何数据）/ 不能改（进行中或不存在）
KindCorrectionOutcome = Literal["changed", "unchanged", "blocked"]

# 星期名，索引与 ``datetime.weekday()`` 对齐（0=周一）
_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def default_session_title(started_at_ms: int) -> str:
    """按开播时刻生成默认场次标题（``YYYY-MM-DD 周X HH:mm``，本地时区）。

    开播时人还没给这一场起名，标题先放开播时刻：标题与开播时刻同源，页面
    拿同一个式子一比就知道"这还是默认标题"。前端有同名同格式的函数，格式
    两边必须一致，否则页面认不出默认标题。
    """
    local = datetime.fromtimestamp(started_at_ms / 1000)
    return (
        f"{local.year:04d}-{local.month:02d}-{local.day:02d} "
        f"{_WEEKDAY_NAMES[local.weekday()]} "
        f"{local.hour:02d}:{local.minute:02d}"
    )


class LiveSessionManager:
    """直播场次管理器：开启/结束/删除场次 + 场次归属解析。

    不变量：
    - 至多一个显式进行中场次（开启新场次前自动结束旧场次）；
    - 场次类型开场时声明，进行中不改；
    - 空显式场次在结算时整行丢弃；
    - 无显式场次期间 ``resolve_pk()`` 返回 ``None``，不创建任何兜底行；
    - ``resolve_attribution_pk()`` 在没有进行中场次时回退最近一场已结束的
      场次（整行丢弃的空场次不在其列），一场都没有才返回 ``None``；
    - 待决残留场次不归属 ``resolve_pk`` / ``resolve_attribution_pk``（不落库），
      续播或收尾后退出待决。
    """

    def __init__(
        self,
        session_repo: SessionRepo,
        chat_repo: ChatRepo,
        event_bus: "EventBus",
        *,
        platform: str = "unknown",
        room_id: str = "",
        clock: Callable[[], int] = now_ms,
        attribution_blocked_provider: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._sessions = session_repo
        self._chat = chat_repo
        self._event_bus = event_bus
        self._platform = platform
        self._room_id = room_id
        self._clock = clock
        self._active_pk: Optional[int] = None
        self._active_source: str = ""
        self._active_kind: Optional[SessionKind] = None
        # 准备下播中的场次主键（None = 不在准备下播）：只对当前进行中场次成立，
        # 场次结束（含被顶替、删除前自动结束）时随 _reset_active 清零
        self._wrapup_pk: Optional[int] = None
        # 候场倒计时中（不建正式场次，但已提前开始预热与预同步）：归属解析必须
        # 返回 None，否则候场期间早到的弹幕/进房会被回退写进上一场已结束的场次。
        # 候场状态由 PreliveCoordinator 独家持有（attribution_blocked 谓词），
        # 本管理器只经装配点注入的谓词查询，不自己持有写权。
        self._attribution_blocked_provider: Callable[[], bool] = (
            attribution_blocked_provider if attribution_blocked_provider is not None else (lambda: False)
        )
        self._lock = asyncio.Lock()
        # 待决残留：上次进程未正常退出留下的未结算场次，等用户拍板续播或收尾。
        # 生命周期：start() 检测填入 → resume_session/discard_residual/open_session
        # （自动收尾）逐个移出；行被 delete_session 删除时同步移除
        self._pending_residual_pks: List[int] = []
        # 启动期前置挂接续播场次后暂存的 live.started(resumed=True) 载荷：
        # 先在启动极早期认领 active_pk 保证流程单/采集器首条事件即归属续播场次，
        # 待全部 Agent/记录器完成订阅后再经 emit_deferred_resume() 广播
        self._deferred_resume_payload: Optional[LiveStartedPayload] = None
        # 归属回退用：最近一场已结束且行留存的场次主键（惰性装载后缓存）
        self._last_ended_pk: Optional[int] = None
        self._last_ended_loaded: bool = False
        # 归属回退被挡住：最近一场已结束的场次行已经不存在（空场次整行丢弃、
        # 或刚结束就要被删）。此时没有安全的归属目标——回退到更早的那场会把
        # 这一场的道别句写进别的场次，宁可不归属（保持 0、不落库）。
        # 下一场开播时解除。
        self._attribution_blocked: bool = False
        # 与 _lock 分开：归属装载/更新不与场次生命周期互锁，避免锁序纠缠
        self._attribution_lock = asyncio.Lock()
        self._started = False

    # -------------------- 生命周期 --------------------

    async def start(self) -> None:
        """启动：检出上次未正常退出的残留场次，标为待决（不自动收尾）。幂等。"""
        if self._started:
            return

        # 待决残留：上次进程未正常退出留下的"进行中"显式场次。不补结束时间、
        # 不广播事件——收播还是续播交用户拍板（WebUI 弹窗）；无人拍板就保持
        # 待决，期间 ``resolve_pk()`` 返回 None，下游落库路径照旧跳过。
        for row in await self._sessions.list_dangling_live_sessions():
            self._pending_residual_pks.append(row.id)
            logger.warning(
                f"检出上次残留的进行中场次，待决（续播或收尾）: id={row.id} title={row.title!r}"
                f" started_at_ms={row.started_at_ms}"
            )
        if not self._pending_residual_pks:
            logger.info("无残留场次")

        # 预热"最近一场已结束的场次"：场后发言的归属回退要用它。启动期先查
        # 一次库，避免第一条场后事件卡在归属解析的库查询上。
        await self._load_last_ended_pk()

        self._started = True
        logger.info(
            "LiveSessionManager 已启动（启动不自动开新场次；显式场次经 open_session 开启；"
            "无场次时消息不落库；残留场次待决经 resume_session / discard_residual 处置）"
        )

    async def stop(self) -> None:
        """停止（进程退出时的关闭由 run_shutdown 显式调 close_session，这里仅复位标记）。"""
        self._started = False

    # -------------------- 显式场次生命周期 --------------------

    async def open_session(
        self,
        *,
        kind: SessionKind,
        title: Optional[str] = None,
        room_id: Optional[str] = None,
        platform: Optional[str] = None,
        source: str = "manual",
    ) -> int:
        """开启一场新直播场次，返回场次主键。

        ``kind`` 没有默认值：每个开场入口都要说清这场是正式还是彩排，
        漏写就是类型错误，不会悄悄落成正式场串进主播记忆。
        已有进行中场次时先自动结束（不变量：至多一个显式进行中场次），
        随后 ``live.started`` 事件广播。

        没给标题（``None`` 或只含空白）时按开播时刻落默认时间名，库里与
        ``live.started`` 载荷带的是同一个值。
        """
        async with self._lock:
            if self._active_pk is not None:
                # 顶替旧场次：标记 superseded，订阅方据此不把它当真下播（主播不道别）
                await self._close_active(reason="开启新场次前自动结束", ended_at_ms=self._clock(), superseded=True)
            # 开新场 = 用户用行动投了"不续播"的票：待决残留自动收尾，不留悬行
            await self._discard_pending_residuals_locked(reason="开启新场次，残留场次自动收尾")
            started = self._clock()
            session_title = title if title and title.strip() else default_session_title(started)
            pk = await self._sessions.insert_live_session(
                stream_id=room_id if room_id is not None else self._room_id,
                platform=platform or self._platform,
                started_at_ms=started,
                title=session_title,
                source=source,
                kind=kind,
            )
            self._active_pk = pk
            self._active_source = source
            self._active_kind = kind
            # 新场开播：上一场留下的"行已不在、暂不做归属"解除——这一场结束
            # 之后，场后发言照旧归它
            self._attribution_blocked = False
            await self._event_bus.emit(
                CoreEvents.LIVE_STARTED,
                LiveStartedPayload(
                    live_session_id=pk,
                    source=source,
                    kind=kind,
                    title=session_title,
                    room_id=room_id if room_id is not None else self._room_id,
                    platform=platform or self._platform,
                    started_at_ms=started,
                ),
                source="LiveSessionManager",
            )
            logger.info(f"场次已开启: id={pk} kind={kind} source={source} title={session_title!r}")
            return pk

    async def close_session(self, *, reason: str = "手动结束") -> bool:
        """结束当前显式场次（含空场次丢弃）。无进行中场次返回 False。"""
        async with self._lock:
            if self._active_pk is None:
                logger.debug("close_session: 无进行中的显式场次，忽略")
                return False
            return await self._close_active(reason=reason, ended_at_ms=self._clock())

    # -------------------- 准备下播 --------------------

    async def start_wrapup(self) -> tuple[bool, str]:
        """进入准备下播：标记当前进行中场次并广播 ``live.wrapup.started``。

        返回（是否成功, 人类可读说明）。无进行中场次拒绝；已处于准备下播时
        幂等成功（不重发事件）。状态只存内存，不落库——场次结束即清零，
        不需要跨进程存活。
        """
        async with self._lock:
            if self._active_pk is None:
                logger.info("start_wrapup: 无进行中的显式场次，拒绝进入准备下播")
                return False, "无进行中的直播场次，不能进入准备下播"
            if self._wrapup_pk == self._active_pk:
                logger.debug(f"start_wrapup: 场次 {self._active_pk} 已处于准备下播中，幂等忽略")
                return True, "本场已处于准备下播中"
            pk = self._active_pk
            self._wrapup_pk = pk
            await self._event_bus.emit(
                CoreEvents.LIVE_WRAPUP_STARTED,
                WrapupStatePayload(live_session_id=pk, action="started"),
                source="LiveSessionManager",
            )
            logger.info(f"场次已进入准备下播: id={pk}")
            return True, "已进入准备下播，等待主播自行收尾后结束场次"

    async def cancel_wrapup(self) -> tuple[bool, str]:
        """取消准备下播：清掉状态位并广播 ``live.wrapup.cancelled``。

        返回（是否成功, 人类可读说明）。无进行中场次拒绝；当前不在准备下播
        时幂等成功（不重发事件）——运营重复点取消不该变成错误。
        """
        async with self._lock:
            if self._active_pk is None:
                logger.info("cancel_wrapup: 无进行中的显式场次，拒绝取消准备下播")
                return False, "无进行中的直播场次，不能取消准备下播"
            if self._wrapup_pk is None or self._wrapup_pk != self._active_pk:
                logger.debug("cancel_wrapup: 当前不在准备下播中，幂等忽略")
                return True, "当前不在准备下播中"
            pk = self._wrapup_pk
            self._wrapup_pk = None
            await self._event_bus.emit(
                CoreEvents.LIVE_WRAPUP_CANCELLED,
                WrapupStatePayload(live_session_id=pk, action="cancelled"),
                source="LiveSessionManager",
            )
            logger.info(f"场次已取消准备下播: id={pk}")
            return True, "已取消准备下播，恢复正常直播"

    # -------------------- 断线续播（待决残留处置） --------------------

    @property
    def pending_residual_pks(self) -> List[int]:
        """待决残留场次主键（上次进程未正常退出留下的未结算场次），等用户拍板。"""
        return list(self._pending_residual_pks)

    async def resume_session(self, live_session_id: int, *, emit_event: bool = True) -> bool:
        """续播待决残留场次：接回为本进程的进行中场次，默认立即广播 ``live.started(resumed=True)``。

        场次行本就是未结算态，接回是纯内存操作（``_active_pk`` 认领）——归属
        解析、落库、主播对话历史全部接上，同一场直播不被切断。已有进行中场次
        时拒绝（不变量：至多一个显式进行中场次）；不是待决残留时返回 False。

        当 ``emit_event=False``（热重启启动前置挂接）时，只立即认领 ``_active_pk``
        并将 ``live.started(resumed=True)`` 载荷暂存，确保流程单加载与采集器拉取的
        首个事件就归属该续播场次；随后所有订阅方就位后由 :meth:`emit_deferred_resume`
        补发该边界事件。
        """
        async with self._lock:
            if live_session_id not in self._pending_residual_pks:
                return False
            if self._active_pk is not None:
                logger.warning(f"续播拒绝: 场次 {live_session_id} 待续播，但已有进行中场次 {self._active_pk}")
                return False
            row = await self._sessions.get_live_session(live_session_id=live_session_id)
            if row is None or row.ended_at_ms is not None:
                # 行已被并发删除或结束：清掉过期待决标记，按不存在处理
                self._pending_residual_pks.remove(live_session_id)
                return False
            self._active_pk = row.id
            self._active_source = row.source or "manual"
            self._active_kind = row.kind
            self._pending_residual_pks.remove(row.id)
            payload = LiveStartedPayload(
                live_session_id=row.id,
                source=self._active_source,
                kind=row.kind,
                title=row.title,
                room_id=row.stream_id,
                platform=row.platform or self._platform,
                started_at_ms=int(row.started_at_ms),
                resumed=True,
            )
            if emit_event:
                self._deferred_resume_payload = None
                await self._event_bus.emit(
                    CoreEvents.LIVE_STARTED,
                    payload,
                    source="LiveSessionManager",
                )
                logger.info(f"场次已续播: id={row.id} title={row.title!r}（中断场接回，live.started 带 resumed=True）")
            else:
                self._deferred_resume_payload = payload
                logger.info(
                    f"热重启续播场次已前置挂接: id={row.id} title={row.title!r}（待订阅方就位后广播 live.started）"
                )
            return True

    async def emit_deferred_resume(self) -> bool:
        """广播启动期前置挂接所暂存的 ``live.started(resumed=True)`` 事件（幂等）。"""
        async with self._lock:
            payload = self._deferred_resume_payload
            self._deferred_resume_payload = None
            if payload is None or self._active_pk != payload.live_session_id:
                return False
            await self._event_bus.emit(
                CoreEvents.LIVE_STARTED,
                payload,
                source="LiveSessionManager",
            )
            logger.info(
                f"热重启续播边界事件已广播: id={payload.live_session_id} title={payload.title!r}（resumed=True）"
            )
            return True

    async def discard_residual(self, live_session_id: int) -> bool:
        """收尾待决残留场次：补结束时间为最后活动时刻，不广播事件。

        主播本进程从未在播这一场，不触发道别与收播整理（与旧版启动时自动收尾
        行为一致）。不是待决残留（已续播/已收尾/行已删）时返回 False。
        """
        async with self._lock:
            return await self._discard_residual_locked(live_session_id=live_session_id, reason="用户选择收尾残留场次")

    async def _discard_residual_locked(self, *, live_session_id: int, reason: str) -> bool:
        """收尾待决残留（调用方持锁或已确认互斥）。"""
        if live_session_id not in self._pending_residual_pks:
            return False
        row = await self._sessions.get_live_session(live_session_id=live_session_id)
        if row is None or row.ended_at_ms is not None:
            self._pending_residual_pks.remove(live_session_id)
            return False
        # 残留没有可重建的真实结束边界，以最后活动时刻封闭
        started_at = int(row.started_at_ms)
        ended = max(int(row.updated_at_ms or started_at), started_at)
        if ended != int(row.updated_at_ms or started_at):
            logger.warning(
                f"残留场次 {live_session_id} 的最后活动时刻早于开播时刻"
                f"（{row.updated_at_ms} < {started_at}，时钟回拨或脏数据），以开播时刻封场"
            )
        await self._sessions.close_live_session(live_session_id=live_session_id, ended_at_ms=ended)
        self._pending_residual_pks.remove(live_session_id)
        # 残留场次已补写结束时刻成为新的已结场次：清空旧缓存以便下次归属查询拿到最新结果
        await self._forget_last_ended()
        logger.warning(
            f"残留场次已收尾: id={live_session_id} title={row.title!r}（ended_at_ms 补为最后活动时刻 {ended}；{reason}）"
        )
        return True

    async def _discard_pending_residuals_locked(self, *, reason: str) -> None:
        """收尾全部待决残留（调用方持锁）。开新场前自动调用：用户开了新场即放弃续播。"""
        for pk in list(self._pending_residual_pks):
            await self._discard_residual_locked(live_session_id=pk, reason=reason)

    async def _close_active(
        self, *, reason: str, ended_at_ms: int, superseded: bool = False, deleted: bool = False
    ) -> bool:
        """结束当前显式场次（调用方持锁）。空场次（无任何明细行）整行丢弃。

        ``deleted`` 由删除路径传 True：这一场结束后紧接着就删行，随 ``live.ended``
        告诉订阅方别再往这一场写东西。事件是后台派发，订阅方（如主播道别要等模型
        好几秒）处理时行多半已删；不带这个标记，道别句会被盖上已删场次的编号写成孤儿行。

        幂等：目标行不存在或已结算（``ended_at_ms`` 非空）时只复位内存态
        并返回 False，不重复结算、不重复广播 ``live.ended``、不误删行——
        进程退出收尾链（``run_shutdown`` 常规结算 + 退出兜底）会对本方法
        发起多次调用，重复路径不得产生二次副作用。
        """
        assert self._active_pk is not None
        pk = self._active_pk
        source = self._active_source or "manual"

        row = await self._sessions.get_live_session(live_session_id=pk)
        if row is None or row.ended_at_ms is not None:
            self._reset_active()
            return False
        kind = row.kind
        in_wrapup = self._wrapup_pk == pk
        started_at = int(row.started_at_ms)
        if ended_at_ms < started_at:
            # 结束早于开播（时钟回拨或开播时刻脏数据）：直写会撞库表 CHECK 约束
            # 使整笔结算失败，钳到开播时刻结算（时长记 0）并留告警供核对
            logger.warning(
                f"场次 {pk} 的结束时刻早于开播时刻（{ended_at_ms} < {started_at}，时钟回拨或脏数据），以开播时刻结算"
            )
            ended_at_ms = started_at
        await self._sessions.close_live_session(live_session_id=pk, ended_at_ms=ended_at_ms)

        details = await self._chat.count_session_details(live_session_id=pk)
        empty_discarded = False
        if details == 0:
            # 空场次不留行：开启后没有任何消息的场次直接删除
            await self._sessions.delete_live_session(live_session_id=pk)
            empty_discarded = True
            logger.info(f"空场次已丢弃: id={pk}（无任何明细行，不保留）")
            # 行已删，不能再当"最近一场已结束的场次"——归属回退到更早的那场
            await self._forget_last_ended()
            self._block_attribution()
        elif deleted:
            # 行马上要删（删场路径）：这一场不能当归属目标——道别句会被盖上
            # 已删场次的编号，在库里留下孤儿行
            await self._forget_last_ended()
            self._block_attribution()
        else:
            # 行留存：它就是"最近一场已结束的场次"，其后到下一场开播之前的
            # 发言与进房消息归它
            await self._remember_last_ended(pk)

        self._reset_active()
        await self._event_bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(
                live_session_id=pk,
                source=source,
                kind=kind,
                reason=reason,
                duration_ms=max(ended_at_ms - started_at, 0),
                empty_discarded=empty_discarded,
                superseded=superseded,
                deleted=deleted,
                in_wrapup=in_wrapup,
                ended_at_ms=ended_at_ms,
            ),
            source="LiveSessionManager",
        )
        logger.info(f"场次已结束: id={pk} reason={reason!r} 明细行={details} 空场次丢弃={empty_discarded}")
        return True

    def _reset_active(self) -> None:
        """清空进行中场次的内存态（结算、关闭与幂等重入路径共用）。"""
        self._active_pk = None
        self._active_source = ""
        self._active_kind = None
        # 准备下播只对进行中场次成立：场次一结束（含被顶替、删场前自动结束）
        # 状态即清零，下一场开播不从上一场继承
        self._wrapup_pk = None

    # -------------------- 删除 --------------------

    async def delete_session(self, live_session_id: int) -> bool:
        """删除场次（级联清明细）。进行中场次先自动结束再删。

        目标行不存在返回 False——注意进行中的空场次在结束阶段即被整行
        丢弃，本方法先探明行存在再结束，避免"结束即删光 → DELETE 落空"
        被误报为不存在。
        """
        async with self._lock:
            row = await self._sessions.get_live_session(live_session_id=live_session_id)
            if row is None:
                return False
            if live_session_id == self._active_pk:
                # 先结束再删行：live.ended 带上"行将被删除"，订阅方据此不再往这一场写东西
                # （主播照常道别，但道别句不落库）、不做收播整理
                await self._close_active(reason="删除场次前自动结束", ended_at_ms=self._clock(), deleted=True)
            await self._sessions.delete_live_session(live_session_id=live_session_id)
            if live_session_id in self._pending_residual_pks:
                # 删掉的正是待决残留：待决标记同步移除，不再出现在续播弹窗里
                self._pending_residual_pks.remove(live_session_id)
            if live_session_id == self._last_ended_pk:
                # 删掉的正是"最近一场已结束的场次"——归属回退到更早的那场
                await self._forget_last_ended()
            logger.info(f"场次已删除: id={live_session_id}（明细级联清除）")
            return True

    # -------------------- 重命名 --------------------

    async def rename_session(self, live_session_id: int, title: Optional[str]) -> bool:
        """改写场次标题（None/空串的清除语义由调用方规范化后传入）。行不存在返回 False。"""
        renamed = await self._sessions.update_live_session_title(
            live_session_id=live_session_id, title=title, updated_at_ms=self._clock()
        )
        if renamed:
            logger.info(f"场次已重命名: id={live_session_id} title={title!r}")
        return renamed

    # -------------------- 备注改写 --------------------

    async def set_session_notes(self, live_session_id: int, notes: Optional[str]) -> bool:
        """改写场次备注（运营者手写；None/空串的清除语义由调用方规范化后传入）。行不存在返回 False。"""
        written = await self._sessions.update_live_session_notes(
            live_session_id=live_session_id, notes=notes, updated_at_ms=self._clock()
        )
        if written:
            logger.info(f"场次备注已改写: id={live_session_id}")
        return written

    # -------------------- 类型更正 --------------------

    async def set_session_kind(self, live_session_id: int, kind: SessionKind) -> KindCorrectionOutcome:
        """更正已结算场次的类型；记忆表联动与改类型在同一个事务里。

        返回三种结果之一：``"changed"``（类型已改，记忆表联动已执行）、
        ``"unchanged"``（类型本来就是目标值，什么都没做）、``"blocked"``
        （进行中或不存在的场次，不能改）。
        进行中的场次不改：开播时主播已按类型读了对应的上场回顾、对外同步
        也已按类型决定推不推，中途改类型会让这一场前后两半分到两条记忆线。
        改成彩排时删掉本场档案与承诺、清空整理进度，免得彩排时说的话进了正式的记忆表；
        改成正式场时，把迁移期标成「已整理」其实从没整理过的场次放回待整理队列。
        """
        if live_session_id == self._active_pk:
            logger.info(f"场次 {live_session_id} 进行中，不更正类型")
            return "blocked"
        result = await self._sessions.set_live_session_kind_with_memory_sync(
            live_session_id=live_session_id, kind=kind, updated_at_ms=self._clock()
        )
        if result["unchanged"]:
            return "unchanged"
        if not result["changed"]:
            return "blocked"
        logger.info(f"场次类型已更正: id={live_session_id} kind={kind}")
        if kind == SESSION_KIND_REHEARSAL and (result["memory_removed"] or result["reopened"]):
            logger.info(
                f"场次 {live_session_id} 改为彩排，已清掉记忆表痕迹 {result['memory_removed']} 条、"
                f"放回未了结 {result['reopened']} 条"
            )
        if result["requeued"]:
            logger.info(f"场次 {live_session_id} 改为正式场，已排回待整理队列")
        return "changed"

    # -------------------- 场次归属解析 --------------------

    async def resolve_pk(self) -> Optional[int]:
        """解析"当前场次"主键：显式场次进行中返回其主键，否则返回 ``None``。

        下游（StorageRecorder 写明细 / 场次盖章拦截器 / 模拟器世界窗口）统一
        经此归属，不再各自维护场次语义。返回 ``None`` 时表示无进行中场次
        ——落库路径据此跳过，事件分发链路照常运行。
        """
        return self._active_pk

    async def resolve_attribution_pk(self) -> Optional[int]:
        """解析"归属场次"主键：进行中场次优先，否则回退最近一场已结束的场次。

        与 :meth:`resolve_pk` 的分工：``resolve_pk`` 回答"当下有没有进行中的
        场次"（活跃语义，供对话记忆作用域、心跳统计落哪一行等调用方使用）；
        本方法回答"这条消息该记在哪一场"——一场直播结束到下一场开播之前，
        主播的道别发言与观众进房消息仍属于刚结束的那一场，记成无归属（0）
        会让它们在统计里凭空消失、事后也无从复盘上一场实际说了什么。

        一场都没结束过（第一次开播前）返回 ``None``：此时没有可归属的场次，
        保持 0 是合理的，不硬造。

        最近一场已结束的场次行已经不存在（空场次丢弃或刚结束就被删）时同样
        返回 ``None``：这一场的道别句按"场次行没了就不落库"的约定不写库，
        也不能回退到更早的场次——那会把话记到别的场次里去。
        """
        if self._active_pk is not None:
            return self._active_pk
        # 候场期间（含组件对齐窗口）无论有没有更早的已结束场次都不归属：
        # 候场弹幕不属于任何一场直播。谓词事实源在 PreliveCoordinator。
        if self._attribution_blocked_provider():
            return None
        if self._attribution_blocked:
            return None
        # 存在待决残留场次（尚未决定续播还是收尾）时，严禁回退到更早的已结束场次，
        # 避免重启恢复间隙的早到事件（流程单加载/游戏事件等）错贴前一场已结场次号
        if self._pending_residual_pks:
            return None
        return await self._load_last_ended_pk()

    async def _load_last_ended_pk(self) -> Optional[int]:
        """取最近一场已结束的场次主键（惰性装载，库查询一次后缓存）。"""
        if self._last_ended_loaded:
            return self._last_ended_pk
        async with self._attribution_lock:
            # 装载期间可能有场次刚好结算或被删——锁内复查避免用旧结果覆盖新值
            if self._last_ended_loaded:
                return self._last_ended_pk
            live_session_id = await self._sessions.get_last_ended_live_session_id()
            self._last_ended_pk = live_session_id
            self._last_ended_loaded = True
            return live_session_id

    async def _remember_last_ended(self, live_session_id: int) -> None:
        """记住刚结算且行留存的场次：其后到下一场开播之前的发言归它。"""
        async with self._attribution_lock:
            self._last_ended_pk = live_session_id
            self._last_ended_loaded = True

    async def _forget_last_ended(self) -> None:
        """作废"最近一场已结束的场次"缓存（行已删），下次解析回库重取。"""
        async with self._attribution_lock:
            self._last_ended_pk = None
            self._last_ended_loaded = False

    def _block_attribution(self) -> None:
        """挡住归属回退：最近一场已结束的场次行已不存在，没有安全归属目标。

        这一场自己的道别句按"行没了就不落库"的约定不写库；回退到更早的场次
        会把话记到别的场次里去，所以宁可保持无归属。下一场开播时解除。
        """
        self._attribution_blocked = True

    # -------------------- 查询访问面 --------------------

    @property
    def active_pk(self) -> Optional[int]:
        """当前显式进行中场次主键；无则 None（不回退默认场次）。"""
        return self._active_pk

    @property
    def wrapup_active_pk(self) -> Optional[int]:
        """正在准备下播的场次主键；不在准备下播时为 None。"""
        return self._wrapup_pk

    @property
    def prelive_active(self) -> bool:
        """是否处于开播前候场倒计时（不建正式场次；期间归属解析返回 None）。

        只读视图：事实源是 PreliveCoordinator 的归属阻断谓词（装配点经构造器注入）。
        """
        return self._attribution_blocked_provider()

    @property
    def active_kind(self) -> Optional[SessionKind]:
        """当前显式进行中场次的类型（live / rehearsal）；无进行中场次为 None。"""
        return self._active_kind

    @property
    def active_source(self) -> str:
        """当前显式场次的来源（manual / replay / generate）；无显式场次为空串。"""
        return self._active_source

    @property
    def platform(self) -> str:
        """本管理器的平台标识（装配期常量，open_session 未显式指定时使用）。

        主播发言等无平台字段的落库行经此取 platform 归属。
        """
        return self._platform

    @property
    def room_id(self) -> str:
        """本管理器的默认房间标识（装配期常量，候场或开播未显式指定时使用）。"""
        return self._room_id

    async def list_sessions(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        source: Optional[str] = None,
        kind: Optional[SessionKind] = None,
        keyword: Optional[str] = None,
        started_after: Optional[int] = None,
        started_before: Optional[int] = None,
    ) -> List[LiveSessionListItem]:
        """场次列表（显式场次按开始时间倒序 + 消息数），供 Dashboard API / 控制台侧边栏。"""
        return await self._sessions.list_live_sessions(
            limit=limit,
            offset=offset,
            source=source,
            kind=kind,
            keyword=keyword,
            started_after=started_after,
            started_before=started_before,
        )


__all__ = ["KindCorrectionOutcome", "LiveSessionManager", "default_session_title"]
