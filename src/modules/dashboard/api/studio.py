"""演播室（OBS）只读查询面。

提供 ``GET /api/v1/studio/obs/scenes``：OBS 连通态、当前节目场景、场景面板全量，
以及配置里已标注的候场 / 正式 / 维护场景名。供开播引导与控制台用 OBS 真实场景
列表下拉标注；OBS 未装配或未连接一律按可读说明降级，不返回 5xx。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from src.modules.dashboard.dependencies import get_dashboard_server
from src.modules.logging import get_logger

if TYPE_CHECKING:
    from src.modules.dashboard.server import DashboardServer

router = APIRouter()
logger = get_logger("DashboardStudioAPI")


class ObsSceneState(BaseModel):
    """OBS 场景查询结果（未装配/未连接时 scenes 为空并带说明）。"""

    assembled: bool
    connected: bool
    current_scene: Optional[str] = None
    scenes: list[str] = Field(default_factory=list)
    countdown_scene: str = ""
    live_scene: str = ""
    maintenance_scene: str = ""
    detail: str = ""


def _find_obs_provider(server: "DashboardServer") -> Optional[Any]:
    """在已登记 Provider 里按名字找 OBS；未装配（工具域关闭）返回 None。"""
    registry = server.tool_registry
    if registry is None:
        return None
    return next((p for p in registry.providers() if getattr(p, "name", None) == "obs"), None)


@router.get("/scenes", response_model=ObsSceneState, summary="OBS 场景列表与当前场景")
async def get_obs_scenes(server: "DashboardServer" = Depends(get_dashboard_server)) -> ObsSceneState:  # noqa: B008
    """读取 OBS 场景列表与当前节目场景，并回显配置里已标注的三个角色场景。"""
    provider = _find_obs_provider(server)
    if provider is None:
        return ObsSceneState(
            assembled=False,
            connected=False,
            detail="OBS 提供者未装配（[tools.studio.obs].enabled 未开启）",
        )

    cfg = getattr(provider, "typed_config", None)
    configured = {
        "countdown_scene": str(getattr(cfg, "countdown_scene", "") or ""),
        "live_scene": str(getattr(cfg, "live_scene", "") or ""),
        "maintenance_scene": str(getattr(cfg, "maintenance_scene", "") or ""),
    }

    try:
        summary = provider.connection_summary()
        connected = bool(summary.get("is_connected")) if isinstance(summary, dict) else False
    except Exception:  # noqa: BLE001 - 观测接口读取失败按未连接处理，不 500
        logger.warning("读取 OBS 连接态失败，按未连接返回", exc=True)
        connected = False

    if not connected:
        return ObsSceneState(assembled=True, connected=False, detail="OBS 未连接", **configured)

    try:
        scenes = await provider.list_scenes()
        current = await provider.get_current_scene()
    except Exception as exc:  # noqa: BLE001 - 查询失败如实降级，不 500
        logger.warning(f"读取 OBS 场景失败：{type(exc).__name__}: {exc}", exc=True)
        return ObsSceneState(assembled=True, connected=True, detail="读取场景列表失败（见日志）", **configured)

    if scenes is None:
        return ObsSceneState(assembled=True, connected=True, detail="读取场景列表失败（见日志）", **configured)
    return ObsSceneState(
        assembled=True,
        connected=True,
        current_scene=current,
        scenes=list(scenes),
        **configured,
    )


__all__ = ["router"]
