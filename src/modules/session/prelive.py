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
from src.modules.events.payloads.live import MaintenanceStatePayload, PreliveStatePayload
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
        maigo_bridge: Optional[Any] = None,
        start_background: bool = True,
    ) -> None:
        self._event_bus = event_bus
        self._session_manager = session_manager
        self._config = config
        self._clock = clock
        self._obs_switch_scene = obs_switch_scene
        self._obs_scene_names = obs_scene_names
        self._maigo_bridge = maigo_bridge
        self._start_background = start_background
        self._state = PreliveState()
        self._task: Optional[asyncio.Task[None]] = None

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
    ) -> Dict[str, Any]:
        """进入候场倒计时：置归属阻断、切倒计时场景、MaiGO 预签出并启动计时。"""
        if not self._config.enabled:
            raise PreliveError("候场倒计时未启用（infra.toml [prelive].enabled=false）")
        if kind != SESSION_KIND_LIVE:
            raise PreliveError("候场倒计时只用于正式场；彩排请直接开播")
        if self._state.active:
            raise PreliveError("候场已经在进行中")
        active_pk = self._session_manager.active_pk
        if active_pk is not None:
            raise PreliveError(f"已有进行中场次 {active_pk}，请先结束后再进入候场")

        total = self._config.default_duration_ms if duration_ms is None else int(duration_ms)
        if total <= 0:
            raise PreliveError("倒计时时长必须大于 0")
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
        # 候场期间所有事件归属一律返回 None：不落库、不污染上一场
        self._session_manager.set_prelive_active(True)
        await self._switch_scene(_COUNTDOWN_ROLE)
        await self._begin_maigo_prelive()
        await self._emit_prelive("started")
        if self._start_background:
            self._ensure_task()
        logger.info(f"进入候场倒计时：{total // 1000} 秒后正式开播（kind={kind}）")
        return self.status()

    async def extend(self, delta_ms: int) -> Dict[str, Any]:
        """延长或缩短倒计时；维护中则调整暂停剩余时长。"""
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
        return self.status()

    async def set_remaining(self, duration_ms: int) -> Dict[str, Any]:
        """直接改写剩余时长；改为 0 等价于立即开播。"""
        if not self._state.active:
            raise PreliveError("当前不在候场中")
        remaining = max(0, int(duration_ms))
        if remaining == 0:
            await self.go_live_now()
            return self.status()
        if self._state.maintenance:
            self._state.paused_remaining_ms = remaining
        else:
            self._state.ends_at_ms = int(self._clock()) + remaining
        self._recompute_duration()
        await self._emit_prelive("extended")
        return self.status()

    async def go_live_now(self) -> int:
        """候场立即转正式：切正式场景、解除归属阻断并开场次。返回场次主键。"""
        if not self._state.active:
            raise PreliveError("当前不在候场中")
        state = self._state
        # 场景切换失败不阻挡开播：到点就该正常开，观众至少能看到正式画面
        await self._switch_scene(_LIVE_ROLE)
        self._session_manager.set_prelive_active(False)
        started = int(self._clock())
        pk = await self._session_manager.open_session(
            kind=state.kind,
            title=state.title or None,
            room_id=state.room_id or None,
            platform=state.platform or None,
            source="manual",
        )
        logger.info(f"候场结束，正式开播：场次={pk}（计划开播时刻 {started}）")
        self._reset_prelive_state()
        await self._emit_prelive("finished")
        self._cancel_task()
        return pk

    async def cancel(self) -> Dict[str, Any]:
        """取消候场：作废 MaiGO 预签出并解除归属阻断，不建场次。"""
        if not self._state.active:
            return self.status()
        self._session_manager.set_prelive_active(False)
        await self._abort_maigo_prelive()
        self._reset_prelive_state()
        await self._emit_prelive("cancelled")
        self._cancel_task()
        logger.info("候场已取消")
        return self.status()

    # -------------------- 维护 --------------------

    async def enter_maintenance(self) -> Dict[str, Any]:
        """进入维护：候场中暂停倒计时，直播中广播维护进入；两态都切维护场景。"""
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
            logger.info("候场进入临时维护：倒计时已暂停")
            return self.status()

        active_pk = self._session_manager.active_pk
        if active_pk is None:
            raise PreliveError("当前既不在候场、也没有进行中的直播，无法进入维护")
        if self._state.maintenance:
            return self.status()
        self._state.maintenance = True
        self._state.maintenance_live_pk = active_pk
        await self._switch_scene(_MAINTENANCE_ROLE)
        await self._event_bus.emit(
            CoreEvents.LIVE_MAINTENANCE_STARTED,
            MaintenanceStatePayload(live_session_id=active_pk, action="started"),
            source="PreliveCoordinator",
        )
        logger.info(f"直播中进入临时维护：场次={active_pk}（场景已切换）")
        return self.status()

    async def exit_maintenance(self) -> Dict[str, Any]:
        """结束维护：候场恢复倒计时、直播中恢复正式场景并广播维护结束。"""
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
        logger.info(f"直播维护结束：场次={pk}（已恢复正式场景）")
        return self.status()

    # -------------------- 停止与计时 --------------------

    async def stop(self) -> None:
        """停机：取消计时任务；候场未收口时作废预签出并解除归属阻断。"""
        self._cancel_task()
        if self._state.active:
            self._session_manager.set_prelive_active(False)
            await self._abort_maigo_prelive()
        self._state = PreliveState()

    async def tick(self) -> bool:
        """倒计时到点检查（后台循环与测试共用）；返回本次是否触发了开播。"""
        if not self._state.active or self._state.maintenance:
            return False
        ends = self._state.ends_at_ms
        if ends > 0 and int(self._clock()) >= ends:
            await self.go_live_now()
            return True
        return False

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
        if task is not None and not task.done():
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
        if role == _COUNTDOWN_ROLE and not self._config.switch_countdown_scene:
            return
        if role == _LIVE_ROLE and not self._config.switch_live_scene:
            return
        if role == _MAINTENANCE_ROLE and not self._config.switch_maintenance_scene:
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
            remaining = state.paused_remaining_ms if state.maintenance else max(0, state.ends_at_ms - int(self._clock()))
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
        if self._maigo_bridge is None:
            return
        begin = getattr(self._maigo_bridge, "begin_prelive", None)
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

    async def _abort_maigo_prelive(self) -> None:
        if self._maigo_bridge is None:
            return
        abort = getattr(self._maigo_bridge, "abort_prelive", None)
        if not callable(abort):
            return
        try:
            await abort()
        except Exception as exc:  # noqa: BLE001 - 作废失败只记录，下次预签出会覆盖旧会话
            logger.warning(f"MaiGO 候场预签出作废失败: {type(exc).__name__}: {exc}")


__all__ = ["PreliveCoordinator", "PreliveError", "PreliveState"]
