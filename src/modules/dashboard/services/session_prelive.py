"""场次候场编排服务

开播前候场（prelive）的非 HTTP 编排逻辑，从 ``api.sessions`` 拆出：
- TTS 装配守卫：配置已启用但引擎未装配时拒进开播流程；
- 默认直播间房号与地址解析：B 站弹幕采集器配置优先，缺省回落管理器装配值；
- 候场启动编排：归属封堵 → 组件对齐回调 → 协调器启动。

不依赖 fastapi：服务层抛 ``PreliveError``，HTTP 状态码映射（409）留在 api
层；依赖（配置服务、候场协调器、场次管理器、组件对齐回调）一律参数显式
传入。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple

from src.modules.dashboard.schemas.session import ComponentPlanReport
from src.modules.logging import get_logger
from src.modules.session.prelive import PreliveError
from src.modules.types.session_kind import SessionKind

if TYPE_CHECKING:
    from src.modules.config.service import ConfigService
    from src.modules.session.manager import LiveSessionManager
    from src.modules.session.prelive import PreliveCoordinator

logger = get_logger("SessionPreliveService")

__all__ = ["default_room_id", "default_stream_url", "enter_prelive", "ensure_tts_assembled"]


def ensure_tts_assembled(config_service: Optional["ConfigService"], tts_engine: Optional[Any]) -> None:
    """开播前 TTS 装配校验：配置已启用但引擎未装配 → PreliveError 拦下。

    TTS 开关属 infra 段（进程启动时装配引擎，不走组件对齐），开播引导里
    新打开开关后引擎仍在缺席态——此时开播"以为开了声其实没声"，必须重启
    进程后才放行。
    """
    if config_service is None:
        return  # 极简启动无配置服务，TTS 语义缺席，不拦
    # 读拍平视图（get_section）而非 get_file_section：后者走 _file_sections
    # 缓存（仅 initialize 时填充，热更新后不刷新），守卫会把刚关掉的开关
    # 当成还开着；get_section 读的 _main_config 在每次写盘后随 reload 刷新。
    tts_cfg = config_service.get_section("tts", {})
    if isinstance(tts_cfg, dict) and bool(tts_cfg.get("enabled", True)) and tts_engine is None:
        raise PreliveError(
            "TTS 已在配置中启用，但语音引擎未装配（TTS 开关属基础设施段，需重启进程才生效）；请重启后再开播"
        )


def default_room_id(config_service: Optional["ConfigService"], manager: Optional["LiveSessionManager"]) -> str:
    """默认直播间房号：B 站弹幕采集器配置优先，其次回落场次管理器装配默认房号。"""
    if config_service is not None:
        try:
            for name in ("bili_danmaku", "bili_danmaku_official", "bili_danmaku_laplace"):
                section = config_service.get_section(name, {})
                if isinstance(section, dict):
                    room = str(section.get("room_id") or "").strip()
                    if room:
                        return room
        except Exception:  # noqa: BLE001 - 配置读不到就继续回落
            logger.warning("读取采集器房间号配置失败，回落管理器默认房号", exc=True)
    return str(getattr(manager, "room_id", "") or "").strip()


def default_stream_url(
    config_service: Optional["ConfigService"], manager: Optional["LiveSessionManager"] = None
) -> str:
    """默认直播间地址：配置 [prelive].stream_url 优先，否则按 B 站采集器房间号拼接。"""
    if config_service is not None:
        try:
            prelive_cfg = config_service.get_section("prelive", {})
            configured = (
                str((prelive_cfg or {}).get("stream_url") or "").strip() if isinstance(prelive_cfg, dict) else ""
            )
            if configured:
                return configured
        except Exception:  # noqa: BLE001 - 配置读不到就按无链接降级
            logger.warning("读取直播间地址配置失败，按无链接降级", exc=True)
            return ""
    if manager is not None:
        room = default_room_id(config_service, manager)
        if room:
            return f"https://live.bilibili.com/{room}"
    elif config_service is not None:
        try:
            for name in ("bili_danmaku", "bili_danmaku_official", "bili_danmaku_laplace"):
                section = config_service.get_section(name, {})
                if isinstance(section, dict):
                    room = str(section.get("room_id") or "").strip()
                    if room:
                        return f"https://live.bilibili.com/{room}"
        except Exception:  # noqa: BLE001
            logger.warning("读取采集器房间号配置失败，按无链接降级", exc=True)
    return ""


async def enter_prelive(
    prelive: "PreliveCoordinator",
    *,
    kind: SessionKind,
    title: Optional[str],
    stream_url: Optional[str],
    platform: Optional[str],
    room_id: Optional[str],
    duration_ms: Optional[int],
    component_plan: Optional[List[Any]],
    apply_plan: Callable[[Optional[List[Any]]], Awaitable[Optional[ComponentPlanReport]]],
    config_service: Optional["ConfigService"],
    manager: "LiveSessionManager",
) -> Tuple[Dict[str, Any], Optional[ComponentPlanReport]]:
    """候场启动编排：先封堵归属再启动弹幕组件，堵住组件启动到候场状态落地
    之间早到弹幕写进上一场的窗口；start 校验失败或组件对齐抛错时由协调器
    自行解除封堵，这里不做回滚。

    ``apply_plan`` 是组件期望运行全集的对齐回调（api 层传入），在协调器
    start 的封堵窗口内执行，逐项结果经 ``plan_report`` 随响应回传。返回
    ``(候场状态, 组件对齐回执)`` 元组。
    """
    prelive.block_attribution()
    plan_report: Optional[ComponentPlanReport] = None

    async def align_components() -> None:
        nonlocal plan_report
        plan_report = await apply_plan(component_plan)

    status = await prelive.start(
        kind=kind,
        title=(title or "").strip(),
        stream_url=(stream_url or "").strip() or default_stream_url(config_service, manager),
        platform=(platform or "").strip() or manager.platform,
        room_id=(room_id or "").strip() or default_room_id(config_service, manager),
        duration_ms=duration_ms,
        align_components=align_components,
    )
    return status, plan_report
