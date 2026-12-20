"""OBSProvider 对接 obs-websocket-py：日志被压住、失败原因翻译后经项目日志记录、半开连接被断开、来源显隐走场景项。

用 ObsClient 替身，不发真实 WebSocket 请求；替身在连接时以第三方日志器的习惯打印含明文
密码的连接参数，只提供真实客户端也有的方法。
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest
from websocket import WebSocketConnectionClosedException

from src.modules.studio.obs import obs_client, obs_provider as obs_mod
from src.modules.studio.obs.obs_client import OBSRequestError
from src.modules.studio.obs.obs_errors import describe_obs_error

_PASSWORD = "s3cret-pw"


class _FakeObsClient:
    """ObsClient 替身：记录调用；连接时照第三方库的习惯打印密码，可按需让握手或请求失败。"""

    instances: List["_FakeObsClient"] = []
    # 当前节目场景及其顶层来源（来源名 → 场景项 ID）：与 obs-websocket 5 一样，显隐挂在场景项上
    program_scene = "游戏场景"
    scene_names = ["候场倒计时", "游戏场景", "维护中"]
    scene_items: Dict[str, int] = {"摄像头": 7}
    fail_connect: Optional[BaseException] = None
    fail_request: Optional[BaseException] = None

    def __init__(self, *, host: str, port: int, password: str, timeout: int) -> None:
        third_party = logging.getLogger("obswebsocket.core")
        third_party.info(f"Connecting with parameters: host='{host}' port={port} password='{password}'")
        if _FakeObsClient.fail_connect is not None:
            third_party.error(f"{type(_FakeObsClient.fail_connect).__name__}: {_FakeObsClient.fail_connect}")
            raise _FakeObsClient.fail_connect
        self.kwargs = {"host": host, "port": port, "password": password, "timeout": timeout}
        self.disconnected = False
        self.scenes: List[str] = []
        self.texts: List[str] = []
        self.toggles: List[tuple] = []
        _FakeObsClient.instances.append(self)

    def connect(self) -> None:
        return None

    def call(self, request: Any) -> Any:
        if _FakeObsClient.fail_request is not None:
            raise _FakeObsClient.fail_request
        name = type(request).__name__
        args = request.data()
        if name == "SetCurrentProgramScene":
            self.scenes.append(args["sceneName"])
        elif name == "SetInputSettings":
            self.texts.append(args["inputSettings"]["text"])
        elif name == "GetCurrentProgramScene":
            return SimpleNamespace(getCurrentProgramSceneName=lambda: self.program_scene)
        elif name == "GetSceneList":
            scenes = [{"sceneName": scene_name, "sceneIndex": idx} for idx, scene_name in enumerate(self.scene_names)]
            return SimpleNamespace(getScenes=lambda: scenes)
        elif name == "GetSceneItemId":
            if args["sourceName"] not in self.scene_items:
                raise OBSRequestError(name, 600, f"No scene items were found with the name `{args['sourceName']}`.")
            return SimpleNamespace(getSceneItemId=lambda: self.scene_items[args["sourceName"]])
        elif name == "SetSceneItemEnabled":
            self.toggles.append((args["sceneName"], args["sceneItemId"], args["sceneItemEnabled"]))
        return SimpleNamespace()

    def disconnect(self) -> None:
        self.disconnected = True


@pytest.fixture
def fake_obs(monkeypatch: pytest.MonkeyPatch) -> type[_FakeObsClient]:
    _FakeObsClient.instances = []
    _FakeObsClient.fail_connect = None
    _FakeObsClient.fail_request = None
    monkeypatch.setattr(obs_client, "ObsClient", _FakeObsClient)
    return _FakeObsClient


@pytest.fixture
def obsws_logger() -> Iterator[logging.Logger]:
    """先把 obswebsocket 日志器恢复成未压制状态（别的用例可能已压过），测完还原。"""
    third_party = logging.getLogger("obswebsocket")
    level, propagate = third_party.level, third_party.propagate
    third_party.setLevel(logging.NOTSET)
    third_party.propagate = True
    yield third_party
    third_party.setLevel(level)
    third_party.propagate = propagate


def _provider(**overrides: Any) -> obs_mod.OBSProvider:
    config = {
        "host": "127.0.0.1",
        "port": 4455,
        "password": _PASSWORD,
        "text_source_name": "字幕",
        "test_on_connect": False,
        "expose_llm_tools": True,
        **overrides,
    }
    return obs_mod.OBSProvider(config=config)


def _errors(capture: Any) -> List[str]:
    return [record["message"] for record in capture.records if record["level"] == "ERROR"]


async def test_connect_keeps_password_out_of_logs(
    fake_obs: type[_FakeObsClient],
    obsws_logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """连接前压住 obswebsocket 日志器：明文密码既不进标准库日志，也不打到控制台。"""
    caplog.set_level(logging.DEBUG)
    provider = _provider()

    assert await provider.connect() is True
    assert fake_obs.instances[0].kwargs == {
        "host": "127.0.0.1",
        "port": 4455,
        "password": _PASSWORD,
        "timeout": 10,
    }
    assert obsws_logger.level > logging.CRITICAL and obsws_logger.propagate is False
    assert _PASSWORD not in caplog.text
    assert _PASSWORD not in capsys.readouterr().err


async def test_connect_refused_reports_how_to_enable_websocket(
    fake_obs: type[_FakeObsClient], loguru_capture: Any
) -> None:
    """OBS 没开或没启用 WebSocket 服务器：连接失败，原因告诉用户去哪打开。"""
    fake_obs.fail_connect = ConnectionRefusedError(10061, "目标计算机积极拒绝")
    provider = _provider()

    assert await provider.connect() is False
    assert provider.obs_connection is None and provider._connected is False
    assert any("启用 WebSocket 服务器" in message for message in _errors(loguru_capture))


async def test_missing_password_points_to_tools_toml(fake_obs: type[_FakeObsClient], loguru_capture: Any) -> None:
    """OBS 要求密码而工具没配：原因指向工具自己的配置项，不是采集器的 [live_frame]。"""
    fake_obs.fail_connect = Exception("Empty response to Identify, password may be inconnect.")
    provider = _provider(password="")

    assert await provider.connect() is False
    errors = _errors(loguru_capture)
    assert any("tools.toml 的 [tools.studio.obs.config].password" in message for message in errors)
    assert not any("live_frame" in message for message in errors)


async def test_failed_test_message_keeps_connection_for_scene_control(
    fake_obs: type[_FakeObsClient], loguru_capture: Any
) -> None:
    """握手成功但测试消息写不进文本源：只告警，不断开连接，切场景仍可用。"""
    fake_obs.fail_request = OBSRequestError("SetInputSettings", 600, "No source was found by the name of `字幕`.")
    provider = _provider(test_on_connect=True)

    assert await provider.connect() is True
    assert fake_obs.instances[0].disconnected is False
    assert provider.obs_connection is not None and provider._connected is True
    assert any("找不到文本源「字幕」" in message for message in _errors(loguru_capture))

    # 自检字发不出去不影响演播控制：清掉故障后能正常切场景
    fake_obs.fail_request = None
    assert await provider.switch_scene("游戏场景") is True


async def test_list_scenes_and_current_scene(fake_obs: type[_FakeObsClient]) -> None:
    """连接后能读到场景面板全量与当前节目场景，供控制台标注三个角色场景。"""
    provider = _provider()
    assert await provider.connect() is True

    assert await provider.list_scenes() == ["候场倒计时", "游戏场景", "维护中"]
    assert await provider.get_current_scene() == "游戏场景"


def test_llm_tools_hidden_by_default(fake_obs: type[_FakeObsClient]) -> None:
    """默认不向主播模型暴露 OBS 工具，但连接与系统切场景能力不受影响。"""
    provider = _provider(expose_llm_tools=False)
    provider.mark_connected()

    assert list(provider.list_tools()) == []


def test_scene_roles_returns_configured_names_with_empty_defaults(fake_obs: type[_FakeObsClient]) -> None:
    """scene_roles 返回候场/正式/维护场景名；未配置的角色为空串。"""
    provider = _provider(countdown_scene="候场倒计时", live_scene="游戏场景", maintenance_scene="")
    assert provider.scene_roles() == {"countdown": "候场倒计时", "live": "游戏场景", "maintenance": ""}


async def test_switch_scene_to_missing_scene_explains_name_mismatch(
    fake_obs: type[_FakeObsClient], loguru_capture: Any
) -> None:
    """切到不存在的场景（OBS 回 600）：工具返回失败，原因点名找不到的场景。"""
    provider = _provider()
    assert await provider.connect() is True
    fake_obs.fail_request = OBSRequestError("SetCurrentProgramScene", 600, "No source was found")

    assert await provider.switch_scene("主场景") is False
    assert any("找不到场景「主场景」" in message for message in _errors(loguru_capture))


async def test_request_after_obs_closed_reports_lost_connection(
    fake_obs: type[_FakeObsClient], loguru_capture: Any
) -> None:
    """连上之后 OBS 关了：请求失败说成连接断开，不误报成密码不对。"""
    provider = _provider()
    assert await provider.connect() is True
    fake_obs.fail_request = WebSocketConnectionClosedException("socket is already closed.")

    assert await provider._send_text_to_obs("你好") is False
    errors = _errors(loguru_capture)
    assert any("连接断开了" in message for message in errors)
    assert not any("密码" in message for message in errors)


async def test_set_source_visibility_toggles_scene_item_in_program_scene(fake_obs: type[_FakeObsClient]) -> None:
    """显隐挂在场景项上：在当前节目场景里找到来源的场景项，再设这个场景项的显隐。"""
    provider = _provider()
    assert await provider.connect() is True

    assert await provider.set_source_visibility("摄像头", False) is True
    assert fake_obs.instances[0].toggles == [("游戏场景", 7, False)]


async def test_set_source_visibility_missing_source_names_the_scene(
    fake_obs: type[_FakeObsClient], loguru_capture: Any
) -> None:
    """来源不在当前节目场景顶层（OBS 回 600）：不改任何场景项，原因点名场景与来源。"""
    provider = _provider()
    assert await provider.connect() is True

    assert await provider.set_source_visibility("贴纸", True) is False
    assert fake_obs.instances[0].toggles == []
    assert any("当前节目场景「游戏场景」里找不到来源「贴纸」" in message for message in _errors(loguru_capture))


def test_closed_connection_reads_as_auth_rejection_only_during_handshake() -> None:
    """同一个"连接被关闭"：握手阶段是身份验证被拒，请求阶段是 OBS 断开；600 没给原因时按通用请求错误描述。"""
    where: Dict[str, Any] = {"host": "localhost", "port": 4455, "password_setting": "某处的 password"}
    closed = WebSocketConnectionClosedException("Connection to remote host was lost.")

    assert "密码不一致" in describe_obs_error(closed, **where)
    assert "连接断开了" in describe_obs_error(closed, connected=True, **where)
    assert "连接断开了" in describe_obs_error(json.JSONDecodeError("Expecting value", "", 0), connected=True, **where)
    assert "代码 600" in describe_obs_error(OBSRequestError("GetSceneItemId", 600, "x"), **where)
    assert "密码不一致" in describe_obs_error(Exception("password may be inconnect"), **where)


# 运行期断连检测点：业务方法内部捕获到连接类异常时，摘除工具并启动恢复循环


async def _connected_provider(fake_obs: type[_FakeObsClient]) -> obs_mod.OBSProvider:
    """经生产装配路径（setup）建立连接的 Provider，收尾由用例自行 cleanup 取消恢复任务。"""
    provider = _provider()
    await provider.setup()
    assert provider._connected is True
    return provider


async def test_switch_scene_connection_error_triggers_recovery(fake_obs: type[_FakeObsClient]) -> None:
    """连接建立后切场景遇连接类异常：摘除工具、启动恢复循环，返回值仍是 False。"""
    provider = await _connected_provider(fake_obs)
    fake_obs.fail_request = WebSocketConnectionClosedException("socket is already closed.")

    assert await provider.switch_scene("游戏场景") is False
    assert provider._connected is False
    assert provider.list_tools() == []
    assert provider.recovering
    await provider.cleanup()  # 收尾取消恢复任务，不留后台任务


async def test_set_source_visibility_connection_error_triggers_recovery(fake_obs: type[_FakeObsClient]) -> None:
    """连接建立后设显隐遇连接类异常：摘除工具、启动恢复循环。"""
    provider = await _connected_provider(fake_obs)
    fake_obs.fail_request = WebSocketConnectionClosedException("socket is already closed.")

    assert await provider.set_source_visibility("摄像头", False) is False
    assert provider._connected is False
    assert provider.list_tools() == []
    assert provider.recovering
    await provider.cleanup()


async def test_send_text_connection_error_triggers_recovery(fake_obs: type[_FakeObsClient]) -> None:
    """连接建立后发文本遇连接类异常：摘除工具、启动恢复循环。"""
    provider = await _connected_provider(fake_obs)
    fake_obs.fail_request = WebSocketConnectionClosedException("socket is already closed.")

    assert await provider._send_text_to_obs("你好") is False
    assert provider._connected is False
    assert provider.list_tools() == []
    assert provider.recovering
    await provider.cleanup()


async def test_business_failure_does_not_trigger_recovery(fake_obs: type[_FakeObsClient]) -> None:
    """业务性失败（场景不存在，OBS 回 600）：连接态不变，不进恢复循环。"""
    provider = await _connected_provider(fake_obs)
    fake_obs.fail_request = OBSRequestError("SetCurrentProgramScene", 600, "No source was found")

    assert await provider.switch_scene("不存在的场景") is False
    assert provider._connected is True
    assert not provider.recovering
    await provider.cleanup()
