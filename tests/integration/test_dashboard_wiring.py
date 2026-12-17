"""Dashboard 组合根装配：main.create_app_components 把各仓储原样交给 DashboardServer。

Dashboard 在其他组合根测试里是关着的，参数传错（例如给 ``_start_dashboard`` 多传一个
它不认识的关键字）只会在真实启动时才炸。这里开启 Dashboard、用替身服务器接住构造参数；
数据库指向临时文件，不碰项目里的 ``data/amaidesu.db``；诊断落盘关闭，不往项目 ``logs/``
写事件记录；字幕关闭，不弹真实 Tk 字幕窗口。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

import main as app_main
from src.modules.config.service import ConfigService


class _FakeDashboardServer:
    """记录构造参数的替身：不监听端口，只提供组合根启动后会碰到的属性与方法。"""

    instances: List["_FakeDashboardServer"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.widget_service = None
        self.ws_handler = None
        self.shutdown_callbacks: List[Any] = []
        _FakeDashboardServer.instances.append(self)

    async def start(self) -> None:
        return None

    def set_shutdown_callback(self, callback: Any) -> None:
        """组合根热重启会把完整停机回调挂到服务器上，这里记录供断言。"""
        self.shutdown_callbacks.append(callback)

    async def stop(self) -> None:
        return None

    def get_url(self) -> str:
        return "http://127.0.0.1:0"


@pytest.fixture(autouse=True)
def _stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop(self: Any, *args: Any) -> None:
        return None

    monkeypatch.setattr("src.modules.llm.engine.LLMManager.setup", noop)
    monkeypatch.setattr("src.modules.llm.engine.LLMManager.cleanup", noop)
    monkeypatch.setattr("main._BASE_DIR", str(Path.cwd()))
    monkeypatch.setattr("main.DashboardServer", _FakeDashboardServer)
    _FakeDashboardServer.instances.clear()


def _config(db_path: Path, agents: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "general": {"platform_id": "test"},
        "context": {},
        "events": {"history_size": 100},
        "dashboard": {"enabled": True, "auto_open_browser": False},
        "logging": {"level": "WARNING"},
        "subtitle": {"enabled": False},
        "diagnostics": {"enabled": False},
        "interceptors": {},
        "simulator": {"enabled": False},
        "tools": {},
        "agents": agents,
        "memory": {},
        "storage": {},
        "sqlite": {"db_path": str(db_path)},
        "background": {},
        "llm_providers": [],
        "llm": {"client_type": "", "model": ""},
        "llm_fast": {"client_type": "", "model": ""},
    }


@pytest.mark.parametrize("agents", [{"enabled": []}, {}], ids=["agents_section", "no_agents_section"])
async def test_dashboard_receives_viewer_repos(tmp_path: Path, agents: Dict[str, Any]) -> None:
    """组合根把观众域、身份处理与承诺表仓储原样交给 Dashboard（页面读面与写面共用同一批仓储）。"""
    config_service = ConfigService(base_dir=str(tmp_path))
    config_service._main_config = _config(tmp_path / "wiring.db", agents)  # 绕开真实 TOML 加载
    config_service._initialized = True
    result = await app_main.create_app_components(
        config=config_service.main_config,
        config_service=config_service,
        dev_webui=False,
        log_streamer_persist=False,
    )
    try:
        (server,) = _FakeDashboardServer.instances
        database = server.kwargs.get("database")
        assert database is not None, "DashboardServer 没收到存储门面"
        for attr in ("viewers", "chat", "viewer_identity", "commitments", "archive"):
            assert getattr(database, attr, None) is not None, f"存储门面没挂 {attr}"
    finally:
        # 日志流在全局日志上挂了 sink，替身服务器不会去停它：这里摘掉，免得污染后续的日志测试
        for server in _FakeDashboardServer.instances:
            if server.kwargs.get("log_streamer") is not None:
                await server.kwargs["log_streamer"].stop()
        # 组合根启动的后台循环逐个停掉，避免测试结束后还在写日志
        for component in (result.task_tracker, result.health_monitor, result.session_manager, result.storage_recorder):
            if component is not None:
                await component.stop()
        if result.agent_manager is not None:
            await result.agent_manager.stop_supervisor()
            await result.agent_manager.stop_all()
        await result.event_bus.cleanup()
        if result.llm_service is not None:
            await result.llm_service.cleanup()
        await result.database.close()
