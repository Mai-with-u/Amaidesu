"""演播室（OBS）场景查询端点：装配态/连接态降级与场景回显。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional

from src.modules.dashboard.api import studio


class _FakeRegistry:
    def __init__(self, providers: List[Any]) -> None:
        self._providers = providers

    def providers(self) -> List[Any]:
        return self._providers


class _FakeServer:
    def __init__(self, providers: List[Any]) -> None:
        self.tool_registry = _FakeRegistry(providers)


class _FakeObs:
    name = "obs"

    def __init__(
        self,
        *,
        connected: bool = True,
        scenes: Optional[List[str]] = None,
        current: Optional[str] = None,
    ) -> None:
        self.typed_config = SimpleNamespace(
            countdown_scene="候场倒计时",
            live_scene="游戏场景",
            maintenance_scene="维护中",
        )
        self._connected = connected
        self._scenes = scenes
        self._current = current

    def connection_summary(self) -> dict:
        return {"is_connected": self._connected, "stats": {}}

    async def list_scenes(self) -> Optional[List[str]]:
        return self._scenes

    async def get_current_scene(self) -> Optional[str]:
        return self._current

    def update_scene_roles(
        self,
        *,
        countdown_scene: Optional[str] = None,
        live_scene: Optional[str] = None,
        maintenance_scene: Optional[str] = None,
    ) -> None:
        if countdown_scene is not None:
            self.typed_config.countdown_scene = countdown_scene.strip()
        if live_scene is not None:
            self.typed_config.live_scene = live_scene.strip()
        if maintenance_scene is not None:
            self.typed_config.maintenance_scene = maintenance_scene.strip()


async def test_scenes_returns_assembled_connected_state() -> None:
    server = _FakeServer([_FakeObs(connected=True, scenes=["候场倒计时", "游戏场景", "维护中"], current="游戏场景")])

    state = await studio.get_obs_scenes(server=server)  # type: ignore[arg-type]

    assert state.assembled is True and state.connected is True
    assert state.scenes == ["候场倒计时", "游戏场景", "维护中"]
    assert state.current_scene == "游戏场景"
    assert state.countdown_scene == "候场倒计时"
    assert state.live_scene == "游戏场景"
    assert state.maintenance_scene == "维护中"


async def test_scenes_not_assembled_when_provider_missing() -> None:
    state = await studio.get_obs_scenes(server=_FakeServer([]))  # type: ignore[arg-type]

    assert state.assembled is False and state.connected is False
    assert state.scenes == []
    assert "未装配" in state.detail


async def test_scenes_not_connected_keeps_configured_names() -> None:
    state = await studio.get_obs_scenes(server=_FakeServer([_FakeObs(connected=False)]))  # type: ignore[arg-type]

    assert state.assembled is True and state.connected is False
    assert state.countdown_scene == "候场倒计时"
    assert state.detail == "OBS 未连接"


async def test_scenes_read_failure_degrades_without_500() -> None:
    obs = _FakeObs(connected=True, scenes=None, current=None)
    state = await studio.get_obs_scenes(server=_FakeServer([obs]))  # type: ignore[arg-type]

    assert state.connected is True
    assert state.scenes == []
    assert "失败" in state.detail


async def test_put_scenes_persists_to_config_and_hot_updates_provider(api, initialized_config) -> None:
    """PUT /api/v1/studio/obs/scenes 写盘 tools.toml 并立即刷新运行中 OBS 提供者。"""
    obs = _FakeObs(connected=True, scenes=["开播倒计时", "游戏主画面", "暂离维护"], current="开播倒计时")
    client = await api(tool_registry=_FakeRegistry([obs]), config_service=initialized_config)

    resp = await client.put(
        "/api/v1/studio/obs/scenes",
        json={
            "countdown_scene": "开播倒计时",
            "live_scene": "游戏主画面",
            "maintenance_scene": "暂离维护",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["countdown_scene"] == "开播倒计时"
    assert data["live_scene"] == "游戏主画面"
    assert data["maintenance_scene"] == "暂离维护"
    assert obs.typed_config.countdown_scene == "开播倒计时"
    # 持久化到 tools.toml 拍平视图也可读出最新值
    obs_cfg = initialized_config.get_section("tools.studio.obs.config", {})
    assert obs_cfg["live_scene"] == "游戏主画面"
