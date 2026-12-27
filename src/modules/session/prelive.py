"""开播前候场倒计时与直播中临时维护的编排（PreliveCoordinator）。

候场阶段刻意不建 ``live_sessions`` 行：不落库、主播静默，只做组件预热、MaiGO
预签出、OBS 切场景与倒计时展示；到点或手动「立即开播」时才调用
``LiveSessionManager.open_session`` 正式建场。

直播中维护保留场次：只切到维护场景并广播 ``live.maintenance.*``，主播据此暂停
与恢复决策；观众弹幕照常经落库链路留档，但不进主播待回复缓冲。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional

from src.modules.config.infra_schemas import PreliveConfigSchema
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import (
    LiveEndedPayload,
    LiveStartedPayload,
    MaintenanceStatePayload,
    PreliveStatePayload,
)
from src.modules.logging import get_logger
from src.modules.session.manager import LiveSessionManager
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind
from src.modules.utils.time_utils import now_ms

logger = get_logger("PreliveCoordinator")

# 场景角色 → obs_scene_names() 返回字典里的键
_COUNTDOWN_ROLE = "countdown"
_LIVE_ROLE = "live"
_MAINTENANCE_ROLE = "maintenance"


class PreliveError(RuntimeError):
    """候场/维护动作前置不满足（无场次、已激活、类型不对等）；接口层转 409。"""


@dataclass
class PreliveState:
    """候场与维护的当前状态（只存内存，随进程生命周期）。"""

    active: bool = False
    kind: SessionKind = SESSION_KIND_LIVE
    title: str = ""
    stream_url: str = ""
    platform: str = ""
    room_id: str = ""
    started_at_ms: int = 0
    ends_at_ms: int = 0
    duration_ms: int = 0
    # 维护暂停期间保存的剩余倒计时，恢复后按它续算
    paused_remaining_ms: int = 0
    maintenance: bool = False
    # 直播中维护对应的场次主键；候场维护时为 None
    maintenance_live_pk: Optional[int] = None


class PreliveCoordinator:
    """候场倒计时与临时维护状态机；OBS 与 MaiGO 均按可选依赖降级。"""

    def __init__(
        self,
        *,
        event_bus: EventBus,
        session_manager: LiveSessionManager,
        config: PreliveConfigSchema,
        clock: Callable[[], int] = now_ms,
        obs_switch_scene: Optional[Callable[[str], Awaitable[bool]]] = None,
        obs_scene_names: Optional[Callable[[], Dict[str, str]]] = None,
        maigo_lifecycle: Optional[Any] = None,
        start_background: bool = True,
        config_provider: Optional[Callable[[], PreliveConfigSchema]] = None,
    ) -> None:
        self._event_bus = event_bus
        self._session_manager = session_manager
        self._config = config
        self._config_provider = config_provider
        self._clock = clock
        self._obs_switch_scene = obs_switch_scene
        self._obs_scene_names = obs_scene_names
        self._maigo_lifecycle = maigo_lifecycle
        self._start_background = start_background
        self._state = PreliveState()
        self._task: Optional[asyncio.Task[None]] = None
        self._lock = asyncio.Lock()
        self._events_bound = False
        # 区分自己转正式开播引发的 live.started 与外部直接开播（外部直接开播需自动撤掉候场）
        self._transitioning_to_live = False
        # 候场归属阻断（状态机唯一写者）：候场激活与组件对齐期间所有事件归属必须
        # 返回 None，否则组件启动到候场状态落地之间早到的弹幕会被写进上一场。
        # LiveSessionManager 只经 attribution_blocked 谓词查询，不自己持有写权。
        self._attribution_blocked = False

    @property
    def attribution_blocked(self) -> bool:
        """候场归属阻断是否生效（含组件对齐窗口与候场维护暂停；直播中维护不在此列）。"""
        return self._attribution_blocked

    def block_attribution(self) -> None:
        """提前封堵事件归属：在候场 start 之前启动弹幕组件时先调它堵住早到窗口。

        若随后 start 校验失败或组件对齐抛错，start 会自行解除封堵，调用方无需回滚。
        """
        self._attribution_blocked = True

    def _current_config(self) -> PreliveConfigSchema:
        """读取最新配置（支持热读 config_service）；读不到时退回初始化静态配置。"""
        if self._config_provider is None:
            return self._config
        try:
            latest = self._config_provider()
            return latest if isinstance(latest, PreliveConfigSchema) else self._config
        except Exception:  # noqa: BLE001 - 配置读取异常回退初始配置，不阻断候场操作
            return self._config

    def bind_events(self) -> None:
        """订阅开播/下播事件，用于外部直接开播时自动撤掉候场、或维护期间下播时清理维护态。"""
        if self._events_bound:
            return
        self._event_bus.on(CoreEvents.LIVE_STARTED, self._on_live_started, model_class=LiveStartedPayload)
        self._event_bus.on(CoreEvents.LIVE_ENDED, self._on_live_ended, model_class=LiveEndedPayload)
        self._events_bound = True

    def unbind_events(self) -> None:
        """取消生命周期事件订阅（幂等）。"""
        if not self._events_bound:
            return
        self._event_bus.off(CoreEvents.LIVE_STARTED, self._on_live_started)
        self._event_bus.off(CoreEvents.LIVE_ENDED, self._on_live_ended)
        self._events_bound = False

    # -------------------- 查询 --------------------

    def status(self) -> Dict[str, Any]:
        """当前候场/维护状态快照（控制台与倒计时小部件轮询读，不做 I/O）。"""
        state = self._state
        now = int(self._clock())
        remaining_ms = 0
        if state.active:
            if state.maintenance:
                remaining_ms = max(0, state.paused_remaining_ms)
            elif state.ends_at_ms > 0:
                remaining_ms = max(0, state.ends_at_ms - now)
        return {
            "active": state.active,
            "kind": state.kind,
            "title": state.title,
            "stream_url": state.stream_url,
            "ends_at_ms": state.ends_at_ms,
            "remaining_ms": remaining_ms,
            "duration_ms": state.duration_ms,
            "maintenance": state.maintenance,
            "maintenance_live_pk": state.maintenance_live_pk,
        }

    def validate_start(self, *, kind: SessionKind, duration_ms: Optional[int] = None) -> int:
        """校验是否允许进入候场并返回有效倒计时毫秒数；不满足抛 PreliveError。

        ``duration_ms=0`` 合法：组件对齐、切场景、MaiGO 预签出照常执行，计时到点
        检查即刻满足，进入候场后立即自动转正式开播。
        """
        cfg = self._current_config()
        if not cfg.enabled:
            raise PreliveError("候场倒计时未启用（infra.toml [prelive].enabled=false）")
        if kind != SESSION_KIND_LIVE:
            raise PreliveError("候场倒计时只用于正式场；彩排请直接开播")
        if self._state.active:
            raise PreliveError("候场已经在进行中")
        active_pk = self._session_manager.active_pk
        if active_pk is not None:
            raise PreliveError(f"已有进行中场次 {active_pk}，请先结束后再进入候场")
        total = cfg.default_duration_ms if duration_ms is None else int(duration_ms)
        if total < 0:
            raise PreliveError("倒计时时长不能为负")
        return total

    # -------------------- 候场生命周期 --------------------

    async def start(
        self,
        *,
        kind: SessionKind,
        title: str = "",
        stream_url: str = "",
        platform: str = "",
        room_id: str = "",
        duration_ms: Optional[int] = None,
        align_components: Optional[Callable[[], Awaitable[Any]]] = None,
    ) -> Dict[str, Any]:
        """进入候场倒计时：封堵归属、对齐组件、切倒计时场景、MaiGO 预签出并启动计时。

        ``align_components``（可选）：组件对齐工作（启动弹幕采集器等）在归属封堵
        与候场状态落地之间执行，调用方无须自己维护封堵窗口；失败时本方法解除
        封堵并把异常原样抛出。
        """
        async with self._lock:
            # 第一步先封堵归属：早到弹幕不属于任何一场直播，即使后续校验失败也由
            # 本方法负责解除，调用方不感知封堵时序
            self._attribution_blocked = True
            try:
                total = self.validate_start(kind=kind, duration_ms=duration_ms)
                self.bind_events()
                if align_components is not None:
                    await align_components()
            except Exception:
                self._attribution_blocked = False
                raise
            now = int(self._clock())
            self._state = PreliveState(
                active=True,
                kind=kind,
                title=(title or "").strip(),
                stream_url=(stream_url or "").strip(),
                platform=(platform or "").strip(),
                room_id=(room_id or "").strip(),
                started_at_ms=now,
                ends_at_ms=now + total,
                duration_ms=total,
            )
            try:
                await self._switch_scene(_COUNTDOWN_ROLE)
                await self._begin_maigo_prelive()
                await self._emit_prelive("started")
            except Exception:
                # 状态已落地后的失败按未进入候场处理：清状态、解除封堵再上抛
                self._state = PreliveState()
                self._attribution_blocked = False
                raise
            if self._start_background:
                self._ensure_task()
            logger.info(f"进入候场倒计时：{total // 1000} 秒后正式开播（kind={kind}）")
            return self.status()

    async def extend(self, delta_ms: int) -> Dict[str, Any]:
        """延长或缩短倒计时；维护中则调整暂停剩余时长。"""
        async with self._lock:
            if not self._state.active:
                raise PreliveError("当前不在候场中")
            delta = int(delta_ms)
            if delta == 0:
                return self.status()
            if self._state.maintenance:
                self._state.paused_remaining_ms = max(0, self._state.paused_remaining_ms + delta)
            else:
                self._state.ends_at_ms = max(int(self._clock()), self._state.ends_at_ms + delta)
            self._recompute_duration()
            await self._emit_prelive("extended")
            if not self._state.maintenance:
                await self._sync_maigo_phase("prelive", countdown_ends_at_ms=self._state.ends_at_ms)
            return self.status()

    async def set_remaining(self, duration_ms: int) -> Dict[str, Any]:
        """直接改写剩余时长；改为 0 等价于立即开播。"""
        async with self._lock:
            if not self._state.active:
                raise PreliveError("当前不在候场中")
            remaining = max(0, int(duration_ms))
            if remaining == 0:
                await self._go_live_now_locked()
                return self.status()
            if self._state.maintenance:
                self._state.paused_remaining_ms = remaining
            else:
                self._state.ends_at_ms = int(self._clock()) + remaining
            self._recompute_duration()
            await self._emit_prelive("extended")
            if not self._state.maintenance:
                await self._sync_maigo_phase("prelive", countdown_ends_at_ms=self._state.ends_at_ms)
            return self.status()

    async def go_live_now(self) -> int:
        """候场立即转正式：切正式场景、解除归属阻断并开场次。返回场次主键。"""
        async with self._lock:
            return await self._go_live_now_locked()

    async def _go_live_now_locked(self) -> int:
        if not self._state.active:
            raise PreliveError("当前不在候场中")
        state = self._state
        # 必须在 open_session（及其广播 live.started）之前先清候场状态与归属阻断，
        # 避免 live.started 订阅者读 prelive.status() 时仍看到 active=True
        self._transitioning_to_live = True
        self._reset_prelive_state()
        self._attribution_blocked = False
        try:
            # 场景切换失败不阻挡开播：到点就该正常开，观众至少能看到正式画面
            await self._switch_scene(_LIVE_ROLE)
            started = int(self._clock())
            pk = await self._session_manager.open_session(
                kind=state.kind,
                title=state.title or None,
                room_id=state.room_id or None,
                platform=state.platform or None,
                source="manual",
            )
        except Exception:
            self._state = state
            self._attribution_blocked = True
            raise
        finally:
            self._transitioning_to_live = False
        logger.info(f"候场结束，正式开播：场次={pk}（计划开播时刻 {started}）")
        await self._emit_prelive("finished")
        self._cancel_task()
        return pk

    async def cancel(self) -> Dict[str, Any]:
        """取消候场：作废 MaiGO 预签出并解除归属阻断，不建场次。"""
        async with self._lock:
            return await self._cancel_locked()

    async def _cancel_locked(self) -> Dict[str, Any]:
        if not self._state.active:
            # 候场未激活时也解除可能残留的提前封堵（block_attribution 后未走完 start）
            self._attribution_blocked = False
            return self.status()
        self._attribution_blocked = False
        await self._abort_maigo_prelive()
        self._reset_prelive_state()
        await self._emit_prelive("cancelled")
        self._cancel_task()
        logger.info("候场已取消")
        return self.status()

    # -------------------- 维护 --------------------

    async def enter_maintenance(self) -> Dict[str, Any]:
        """进入维护：候场中暂停倒计时，直播中广播维护进入；两态都切维护场景。"""
        async with self._lock:
            if self._state.active:
                if self._state.maintenance:
                    return self.status()
                # 暂停候场倒计时：把剩余时长冻结下来，恢复时按它续算
                remaining = max(0, self._state.ends_at_ms - int(self._clock())) if self._state.ends_at_ms > 0 else 0
                self._state.paused_remaining_ms = remaining
                self._state.ends_at_ms = 0
                self._state.maintenance = True
                await self._switch_scene(_MAINTENANCE_ROLE)
                await self._emit_prelive("maintenance_on")
                await self._sync_maigo_phase("maintenance", countdown_ends_at_ms=0)
                logger.info("候场进入临时维护：倒计时已暂停")
                return self.status()

            active_pk = self._session_manager.active_pk
            if active_pk is None:
                raise PreliveError("当前既不在候场、也没有进行中的直播，无法进入维护")
            if self._state.maintenance:
                return self.status()
            self.bind_events()
            self._state.maintenance = True
            self._state.maintenance_live_pk = active_pk
            await self._switch_scene(_MAINTENANCE_ROLE)
            await self._event_bus.emit(
                CoreEvents.LIVE_MAINTENANCE_STARTED,
                MaintenanceStatePayload(live_session_id=active_pk, action="started"),
                source="PreliveCoordinator",
            )
            await self._sync_maigo_phase("maintenance")
            logger.info(f"直播中进入临时维护：场次={active_pk}（场景已切换）")
            return self.status()

    async def exit_maintenance(self) -> Dict[str, Any]:
        """结束维护：候场恢复倒计时、直播中恢复正式场景并广播维护结束。"""
        async with self._lock:
            if not self._state.maintenance:
                return self.status()

            if self._state.active:
                self._state.maintenance = False
                if self._state.paused_remaining_ms > 0:
                    self._state.ends_at_ms = int(self._clock()) + self._state.paused_remaining_ms
                self._state.paused_remaining_ms = 0
                self._recompute_duration()
                await self._switch_scene(_COUNTDOWN_ROLE)
                await self._emit_prelive("maintenance_off")
                await self._sync_maigo_phase("prelive", countdown_ends_at_ms=self._state.ends_at_ms)
                logger.info("候场维护结束：倒计时已恢复")
                return self.status()

            pk = self._state.maintenance_live_pk
            self._state.maintenance = False
            self._state.maintenance_live_pk = None
            await self._switch_scene(_LIVE_ROLE)
            if isinstance(pk, int):
                await self._event_bus.emit(
                    CoreEvents.LIVE_MAINTENANCE_ENDED,
                    MaintenanceStatePayload(live_session_id=pk, action="ended"),
                    source="PreliveCoordinator",
                )
            await self._sync_maigo_phase("live", countdown_ends_at_ms=0)
            logger.info(f"直播维护结束：场次={pk}（已恢复正式场景）")
            return self.status()

    # -------------------- 停止与计时 --------------------

    async def stop(self) -> None:
        """停机：退订事件、取消计时任务；候场未结束时作废预签出并解除归属阻断。"""
        self.unbind_events()
        async with self._lock:
            self._cancel_task()
            if self._state.active:
                await self._abort_maigo_prelive()
            self._attribution_blocked = False
            self._state = PreliveState()

    async def tick(self) -> bool:
        """倒计时到点检查（后台循环与测试共用）；返回本次是否触发了开播。"""
        async with self._lock:
            if not self._state.active or self._state.maintenance:
                return False
            ends = self._state.ends_at_ms
            if ends > 0 and int(self._clock()) >= ends:
                await self._go_live_now_locked()
                return True
            return False

    # -------------------- 场次事件联动 --------------------

    async def _on_live_started(self, event_name: str, payload: LiveStartedPayload, source: str) -> None:
        """外部绕过候场直接开播时自动撤掉候场与预签出，防止后台计时到点后顶替刚开的正式场。"""
        del event_name, payload, source
        if self._transitioning_to_live:
            return
        async with self._lock:
            if self._state.active:
                logger.info("检测到外部直接开启直播，自动撤掉并取消当前候场")
                await self._cancel_locked()

    async def _on_live_ended(self, event_name: str, payload: LiveEndedPayload, source: str) -> None:
        """直播维护期间直接下播时清掉维护态，避免后续小部件与下一场维护按钮卡死。"""
        del event_name, source
        async with self._lock:
            if not self._state.active and self._state.maintenance:
                logger.info(f"场次 {payload.live_session_id} 下播，同步清理临时维护态")
                self._state.maintenance = False
                self._state.maintenance_live_pk = None

    # -------------------- 内部件 --------------------

    def _reset_prelive_state(self) -> None:
        self._state = PreliveState()

    def _recompute_duration(self) -> None:
        started = self._state.started_at_ms
        if started <= 0:
            return
        if self._state.maintenance:
            elapsed = max(0, int(self._clock()) - started)
            self._state.duration_ms = elapsed + self._state.paused_remaining_ms
        elif self._state.ends_at_ms > 0:
            self._state.duration_ms = max(0, self._state.ends_at_ms - started)

    def _ensure_task(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("当前无运行中事件循环，候场计时改由 tick 驱动")
            return
        self._task = asyncio.create_task(self._countdown_loop(), name="prelive-countdown")

    def _cancel_task(self) -> None:
        task = self._task
        self._task = None
        # 若在倒计时循环自己的任务里触发 go_live_now，不能自 cancel，交由循环自然 return
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def _countdown_loop(self) -> None:
        """每秒醒一次检查倒计时；维护中空转等待恢复。"""
        try:
            while self._state.active:
                if self._state.maintenance:
                    await asyncio.sleep(0.2)
                    continue
                remaining_s = max(0.0, (self._state.ends_at_ms - int(self._clock())) / 1000.0)
                await asyncio.sleep(min(remaining_s, 1.0))
                if await self.tick():
                    return
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - 计时异常只记录，等待人工处理
            logger.warning(f"候场倒计时循环异常退出: {type(exc).__name__}: {exc}", exc=True)

    async def _switch_scene(self, role: str) -> None:
        """按角色切 OBS 场景；配置关闭、未标注或未连接都安静跳过。"""
        cfg = self._current_config()
        if role == _COUNTDOWN_ROLE and not cfg.switch_countdown_scene:
            return
        if role == _LIVE_ROLE and not cfg.switch_live_scene:
            return
        if role == _MAINTENANCE_ROLE and not cfg.switch_maintenance_scene:
            return
        if self._obs_switch_scene is None or self._obs_scene_names is None:
            return
        try:
            names = self._obs_scene_names() or {}
        except Exception as exc:  # noqa: BLE001 - 场景名读取失败不挡候场主链
            logger.warning(f"读取 OBS 场景名失败（跳过切场景）: {type(exc).__name__}: {exc}")
            return
        scene_name = str(names.get(role) or "").strip()
        if not scene_name:
            return
        try:
            ok = await self._obs_switch_scene(scene_name)
            if ok:
                logger.info(f"候场/维护场景已切换：{role} → {scene_name}")
            else:
                logger.warning(f"候场/维护切换场景失败：{role} → {scene_name}（见 OBS 日志）")
        except Exception as exc:  # noqa: BLE001 - 切场景失败不挡开播/维护动作
            logger.warning(f"候场/维护切换场景异常（忽略）: {type(exc).__name__}: {exc}")

    async def _emit_prelive(self, action: str) -> None:
        state = self._state
        remaining = 0
        if state.active:
            remaining = (
                state.paused_remaining_ms if state.maintenance else max(0, state.ends_at_ms - int(self._clock()))
            )
        await self._event_bus.emit(
            CoreEvents.LIVE_PRELIVE_CHANGED,
            PreliveStatePayload(
                action=action,  # type: ignore[arg-type]
                kind=state.kind,
                ends_at_ms=state.ends_at_ms,
                remaining_ms=remaining,
                stream_url=state.stream_url,
            ),
            source="PreliveCoordinator",
        )

    async def _begin_maigo_prelive(self) -> None:
        if self._maigo_lifecycle is None:
            return
        begin = getattr(self._maigo_lifecycle, "begin_prelive", None)
        if not callable(begin):
            return
        try:
            await begin(
                kind=self._state.kind,
                title=self._state.title,
                platform=self._state.platform,
                room_id=self._state.room_id,
                stream_url=self._state.stream_url,
                countdown_ends_at_ms=self._state.ends_at_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 预签出失败只降级，不挡候场
            logger.warning(f"MaiGO 候场预签出失败（降级为单机候场）: {type(exc).__name__}: {exc}")

    async def _sync_maigo_phase(self, phase: str, *, countdown_ends_at_ms: Optional[int] = None) -> None:
        if self._maigo_lifecycle is None:
            return
        sync_fn = getattr(self._maigo_lifecycle, "sync_phase", None)
        if not callable(sync_fn):
            return
        try:
            await sync_fn(phase=phase, countdown_ends_at_ms=countdown_ends_at_ms)
        except Exception as exc:  # noqa: BLE001 - 阶段同步失败只告警，不挡本地动作
            logger.warning(f"MaiGO 阶段同步失败（继续本地状态）: {type(exc).__name__}: {exc}")

    async def _abort_maigo_prelive(self) -> None:
        if self._maigo_lifecycle is None:
            return
        abort = getattr(self._maigo_lifecycle, "abort_prelive", None)
        if not callable(abort):
            return
        try:
            await abort()
        except Exception as exc:  # noqa: BLE001 - 作废失败只记录，下次预签出会覆盖旧会话
            logger.warning(f"MaiGO 候场预签出作废失败: {type(exc).__name__}: {exc}")


__all__ = ["PreliveCoordinator", "PreliveError", "PreliveState"]
