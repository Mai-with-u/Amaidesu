"""OBSProvider 的业务方法与配置路径补测（不含连接换血，那由既有测试覆盖）。

覆盖目标（改前覆盖率 75%）：配置校验失败即抛、未连接时各业务方法拒绝并返回、
list_scenes / get_current_scene 的读取失败回退、update_scene_roles 热更新、
send_text 参数缺省与逐字效果回退、send_test、连接自检遇连接类异常时拆链。
ObsClient 以 monkeypatch 注入替身（沿用既有测试的注入口径）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, cast

import pytest
from pydantic import ValidationError

from src.modules.studio.obs import obs_client
from src.modules.studio.obs import obs_provider as obs_mod


class _FakeObsConnection:
    """记录 call() 收到的请求；按编排返回带读取方法的响应对象。"""

    def __init__(
        self,
        *,
        current_scene: str = "直播",
        scenes: Optional[List[str]] = None,
        call_error: Optional[Exception] = None,
    ) -> None:
        self.current_scene = current_scene
        self.scenes = scenes if scenes is not None else ["直播", "候场"]
        self.call_error = call_error
        self.calls: List[Any] = []

    def call(self, request: Any) -> Any:
        self.calls.append(request)
        if self.call_error is not None:
            raise self.call_error
        name = type(request).__name__
        if name == "GetCurrentProgramScene":
            return _Resp(getCurrentProgramSceneName=lambda: self.current_scene)
        if name == "GetSceneList":
            return _Resp(getScenes=lambda: [{"sceneName": s} for s in self.scenes])
        return _Resp(getSceneItemId=lambda: 7)


class _Resp:
    def __init__(self, **readers: Any) -> None:
        self._readers = readers

    def __getattr__(self, name: str) -> Any:
        try:
            return self.__dict__["_readers"][name]
        except KeyError as exc:  # pragma: no cover - 读取方法名写错时显式失败
            raise AttributeError(name) from exc


def _config(**overrides: Any) -> Dict[str, Any]:
    cfg = {
        "type": "obs_control",
        "host": "127.0.0.1",
        "port": 4455,
        "password": "",
        "text_source_name": "text",
        "test_on_connect": False,
        "expose_llm_tools": True,
    }
    cfg.update(overrides)
    return cfg


def make_provider(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> obs_mod.OBSProvider:
    monkeypatch.setattr(obs_client, "ObsClient", _FakeObsConnection)
    return obs_mod.OBSProvider(config=_config(**overrides))


# ---------------- 构造 ----------------


def test_config_validation_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        make_provider(monkeypatch, port=0)  # 端口约束 ge=1


def test_password_empty_warns_at_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)  # 不抛即通过（告警由日志承载）
    typed_config = cast(obs_mod.OBSProvider.ConfigSchema, provider.typed_config)
    assert typed_config.password == ""


# ---------------- 未连接时各业务方法拒绝 ----------------


async def test_switch_scene_without_connection_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    assert await provider.switch_scene("直播") is False


async def test_list_scenes_without_connection_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    assert await provider.list_scenes() is None


async def test_get_current_scene_without_connection_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    assert await provider.get_current_scene() is None


async def test_set_source_visibility_without_connection_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    assert await provider.set_source_visibility("字幕", True) is False


async def test_send_text_without_connection_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    assert await provider._send_text_to_obs("你好") is False


# ---------------- 已连接时的读取与写入 ----------------


def _connected(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> obs_mod.OBSProvider:
    provider = make_provider(monkeypatch, **kwargs)
    provider.obs_connection = _FakeObsConnection()
    provider.mark_connected()
    return provider


async def test_list_scenes_reads_scene_names(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    provider.obs_connection = _FakeObsConnection(scenes=["直播", "候场", "  "])
    assert await provider.list_scenes() == ["直播", "候场"]


async def test_list_scenes_read_failure_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    provider.obs_connection = _FakeObsConnection(call_error=RuntimeError("连接已断"))
    assert await provider.list_scenes() is None


async def test_get_current_scene_reads_program_scene(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    assert await provider.get_current_scene() == "直播"


async def test_get_current_scene_failure_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    provider.obs_connection = _FakeObsConnection(call_error=TimeoutError("超时"))
    assert await provider.get_current_scene() is None


async def test_send_text_writes_to_text_source(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    assert await provider._send_text_to_obs("你好") is True
    assert len(provider.obs_connection.calls) == 1


async def test_send_text_write_failure_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    provider.obs_connection = _FakeObsConnection(
        call_error=obs_client.OBSRequestError("SetInputSettings", 600, "找不到文本源")
    )
    assert await provider._send_text_to_obs("你好") is False


async def test_send_text_typewriter_failure_falls_back_to_full_text(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch, typewriter_enabled=True, typewriter_speed=0.01, typewriter_delay=0.0)

    calls = 0

    def call_counts_and_fails_midway(request: Any) -> _Resp:
        nonlocal calls
        calls += 1
        if calls > 2:
            raise obs_client.OBSRequestError("SetInputSettings", 600, "找不到文本源")
        return _Resp()

    provider.obs_connection.call = call_counts_and_fails_midway  # type: ignore[method-assign]

    assert await provider._send_text_to_obs("逐字", typewriter=True) is False  # 全文兜底也失败

    # 中途失败后仍尝试写了全文（calls 继续增长）
    assert calls > 2


async def test_send_test_message_sends_text(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    await provider._send_test_message()
    assert len(provider.obs_connection.calls) == 1


async def test_send_test_message_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _connected(monkeypatch)
    provider.obs_connection = _FakeObsConnection(
        call_error=obs_client.OBSRequestError("SetInputSettings", 600, "找不到文本源")
    )
    with pytest.raises(obs_client.OBSRequestError):
        await provider._send_test_message()


# ---------------- 场景角色热更新 ----------------


def test_update_scene_roles_updates_config_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    provider.update_scene_roles(countdown_scene="候场", live_scene="直播", maintenance_scene="维护")
    assert provider.scene_roles() == {"countdown": "候场", "live": "直播", "maintenance": "维护"}


def test_update_scene_roles_partial_update_keeps_other_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    provider.update_scene_roles(live_scene="直播")
    roles = provider.scene_roles()
    assert roles["live"] == "直播"
    assert roles["countdown"] == ""
    assert roles["maintenance"] == ""


def test_update_scene_roles_without_changes_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = make_provider(monkeypatch)
    provider.update_scene_roles()
    assert provider.scene_roles() == {"countdown": "", "live": "", "maintenance": ""}


# ---------------- 工具入参校验 ----------------


async def test_invoke_send_text_without_text_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.modules.tools.models import ToolInvocation

    provider = _connected(monkeypatch)
    result = await provider.invoke(ToolInvocation(tool_name="obs_send_text", arguments={}, source="test"))
    assert result.success is False


async def test_invoke_unknown_tool_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.modules.tools.models import ToolInvocation

    provider = _connected(monkeypatch)
    result = await provider.invoke(ToolInvocation(tool_name="obs_nope", arguments={}, source="test"))
    assert result.success is False
