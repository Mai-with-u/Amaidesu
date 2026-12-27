"""音频播放子进程（player_process）子进程侧消息循环与命令处理测试。

覆盖目标（改前覆盖率 43%）：消息循环的未知命令 / 管道关闭退出、open 失败应答、
null 后端完整会话（open → write → drain → finished）、无会话时的 noop、
set_device / query 设备查询、play_full / play_stop（注入假 sounddevice 模块）。
不触碰真实声卡：后端一律 null 或注入模块替身。
用例在测试进程内直接驱动 run_message_loop，不走带预载的子进程入口：预载线程会在
后台导入真实声卡库，无声卡机器上导入失败时会把刚注入的替身从模块表里一并移除。
"""

from __future__ import annotations

import sys
import types
from typing import Any, List

import numpy as np
import pytest

from src.modules.audio import player_process as pp

SAMPLE_RATE = 32000


class _ScriptedConn:
    """recv 按脚本吐消息（耗尽后 EOFError，可注入异常），send 记录外发消息。"""

    def __init__(self, messages: List[Any]) -> None:
        self.messages = list(messages)
        self.sent: List[tuple] = []

    def recv(self) -> Any:
        if not self.messages:
            raise EOFError
        item = self.messages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def send(self, msg: tuple) -> None:
        self.sent.append(msg)


def null_cfg(**overrides: Any) -> dict:
    cfg = {
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "dtype": "int16",
        "prebuffer_seconds": 2.5,
        "backend": "null",
        "device_index": None,
        "session_token": 5,
    }
    cfg.update(overrides)
    return cfg


def silence_pcm(frames: int = SAMPLE_RATE // 10) -> bytes:
    return np.zeros(frames, dtype=np.int16).tobytes()


# ---------------- 消息循环 ----------------


def test_message_loop_runs_full_null_session_then_eof() -> None:
    """open → write → drain → EOF：会话正常结算，finished 携带会话代号。"""
    conn = _ScriptedConn(
        [
            ("open", 1, null_cfg()),
            ("write", silence_pcm()),
            ("drain",),
        ]
    )
    pp.run_message_loop(conn)

    kinds = [msg[0] for msg in conn.sent]
    assert "ok" in kinds, "open 必须以 ok 应答"
    assert "started" in kinds, "drain 时缓冲未播必须强制开播"
    finished = [msg for msg in conn.sent if msg[0] == "finished"]
    assert finished and finished[0][4] == 5, "finished 必须携带 open 下发的会话代号"


def test_message_loop_unknown_command_is_ignored() -> None:
    conn = _ScriptedConn([("no_such_kind",)])
    pp.run_message_loop(conn)
    assert conn.sent == []


def test_message_loop_survives_command_failure() -> None:
    """单条命令抛错不得终止循环：坏 open 之后仍处理 set_device。"""
    conn = _ScriptedConn(
        [
            ("open", 1, None),  # cfg 非字典 → 命令失败但循环继续
            ("set_device", 2, "扬声器", 1),
        ]
    )
    pp.run_message_loop(conn)
    assert ("ok", 2, None) in conn.sent


def test_message_loop_exits_on_quit_with_active_session() -> None:
    conn = _ScriptedConn(
        [
            ("open", 1, null_cfg()),
            ("write", silence_pcm()),
            ("quit",),
        ]
    )
    pp.run_message_loop(conn)
    finished = [msg for msg in conn.sent if msg[0] == "finished"]
    assert finished and finished[0][3] is True, "quit 对未播完会话按中止结算"


# ---------------- open 的失败应答 ----------------


def test_open_stream_failure_replies_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """声卡流打不开（注入的 sounddevice 后端抛错）：以 error 应答主进程。"""
    fake = types.ModuleType("sounddevice")

    def broken_output_stream(**kwargs: Any) -> None:
        raise RuntimeError("设备被占用")

    fake.OutputStream = broken_output_stream  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", fake)

    conn = _ScriptedConn([("open", 1, null_cfg(backend="sounddevice"))])
    pp.run_message_loop(conn)

    errors = [msg for msg in conn.sent if msg[0] == "error"]
    assert errors and "声卡输出流失败" in errors[0][2]


# ---------------- 无会话时的命令 ----------------


def test_write_eos_abort_drain_without_session_are_noop() -> None:
    conn = _ScriptedConn([("write", b""), ("eos",), ("abort",), ("drain",)])
    pp.run_message_loop(conn)
    assert conn.sent == []


def test_set_device_replies_ok() -> None:
    conn = _ScriptedConn([("set_device", 3, "扬声器", 1)])
    pp.run_message_loop(conn)
    assert ("ok", 3, None) in conn.sent


# ---------------- 设备查询（注入假 sounddevice 模块） ----------------


def _fake_sd_module(devices: List[Any], default: tuple = (0, 1)) -> types.ModuleType:
    # sounddevice 模块替身：动态挂属性，故用 Any 规避 ModuleType 的只读标注
    fake: Any = types.ModuleType("sounddevice")
    fake.query_devices = lambda index=None: devices[index] if index is not None else devices
    fake.default = types.SimpleNamespace(device=default)
    fake.play = lambda *a, **kw: None
    fake.stop = lambda: None
    return fake


def _run_query(monkeypatch: pytest.MonkeyPatch, devices: List[Any], op: str, arg: Any) -> tuple:
    monkeypatch.setitem(sys.modules, "sounddevice", _fake_sd_module(devices))
    conn = _ScriptedConn([("query", 9, op, arg)])
    pp.run_message_loop(conn)
    assert conn.sent and conn.sent[0][1] == 9
    return conn.sent[0]


def test_query_find_device_index_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    devices = [
        types.SimpleNamespace(name=" Speakers ", max_output_channels=2),
        types.SimpleNamespace(name="Microphone", max_output_channels=0),
    ]
    result = _run_query(monkeypatch, devices, "find_device_index", "speaker")
    assert result == ("ok", 9, 0)


def test_query_find_device_index_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    devices = [types.SimpleNamespace(name="Microphone", max_output_channels=0)]
    result = _run_query(monkeypatch, devices, "find_device_index", "不存在")
    assert result == ("ok", 9, 1)


def test_query_find_device_index_default_minus_one_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    fake: Any = types.ModuleType("sounddevice")
    fake.query_devices = lambda index=None: []
    fake.default = types.SimpleNamespace(device=(0, -1))
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    conn = _ScriptedConn([("query", 9, "find_device_index", None)])
    pp.run_message_loop(conn)
    assert conn.sent == [("ok", 9, None)]


def test_query_list_output_devices_filters_by_output_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    devices = [
        types.SimpleNamespace(name="Mic", max_output_channels=0, default_samplerate=44100),
        types.SimpleNamespace(name="Spk", max_output_channels=2, default_samplerate=48000),
    ]
    result = _run_query(monkeypatch, devices, "list_output_devices", None)
    names = [d["name"] for d in result[2]]
    assert names == ["Spk"]


def test_query_get_device_info_with_explicit_index(monkeypatch: pytest.MonkeyPatch) -> None:
    devices = [types.SimpleNamespace(name="Spk", max_output_channels=2, max_input_channels=0, default_samplerate=48000)]
    result = _run_query(monkeypatch, devices, "get_device_info", 0)
    assert result[2]["name"] == "Spk"


def test_query_get_device_info_default_minus_one_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_query(monkeypatch, [], "get_device_info", -1)
    assert result == ("ok", 9, None)


def test_query_unknown_op_replies_error(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_query(monkeypatch, [], "no_such_op", None)
    assert result[0] == "error" and "未知设备查询操作" in result[2]


# ---------------- 全量播放（注入假 sounddevice 模块） ----------------


def test_play_full_starts_playback_and_replies_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_sd_module([])
    play_calls: List[Any] = []
    fake.play = lambda audio, samplerate, device: play_calls.append((audio, samplerate, device))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", fake)

    conn = _ScriptedConn([("play_full", 4, silence_pcm(), SAMPLE_RATE, None)])
    pp.run_message_loop(conn)

    assert ("ok", 4, None) in conn.sent
    assert play_calls and play_calls[0][1] == SAMPLE_RATE


def test_play_full_play_failure_replies_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_sd_module([])

    def broken_play(*a: Any, **kw: Any) -> None:
        raise RuntimeError("播放失败")

    fake.play = broken_play  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", fake)

    conn = _ScriptedConn([("play_full", 4, silence_pcm(), SAMPLE_RATE, None)])
    pp.run_message_loop(conn)

    errors = [msg for msg in conn.sent if msg[0] == "error"]
    assert errors and "全量播放启动失败" in errors[0][2]


def test_play_stop_ignores_library_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_sd_module([])

    def broken_stop() -> None:
        raise RuntimeError("停播失败")

    fake.stop = broken_stop  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sounddevice", fake)

    conn = _ScriptedConn([("play_stop",)])
    pp.run_message_loop(conn)  # 停播失败只留日志，循环不受影响


# ---------------- 中止路径 ----------------


def test_abort_discards_buffer_and_settles_immediately() -> None:
    conn = _ScriptedConn(
        [
            ("open", 1, null_cfg()),
            ("write", silence_pcm()),
            ("abort",),
        ]
    )
    pp.run_message_loop(conn)

    finished = [msg for msg in conn.sent if msg[0] == "finished"]
    assert finished and finished[0][3] is True
    # 预缓冲未攒够即中止：声卡流从未开播
    assert "started" not in [msg[0] for msg in conn.sent]


# ---------------- 句间缓冲节流接线 ----------------


def test_open_cfg_plumbs_sentence_gap_threshold_into_buffer() -> None:
    """open cfg 的句间缓冲下限落入子进程缓冲：句间隙低缓冲时拉取暂停且不计欠载。"""
    ctx = pp._ChildContext(_ScriptedConn([]))
    pp._handle_open(ctx, 1, null_cfg(sentence_gap_min_buffer_ms=250))  # 阈值 250ms = 8000 帧 @32kHz
    buf = ctx.session.buffer

    def voiced(frames: int) -> np.ndarray:
        wave = np.full(frames, 8000, dtype=np.int16)
        wave[1::2] = -8000
        return wave.reshape(-1, 1)

    buf.push(voiced(3200))  # 100ms 发声
    buf.pull_into(np.full((3200, 1), 0, dtype=np.int16))  # 播完发声，置"已发声"
    buf.push(np.zeros((12800, 1), dtype=np.int16))  # 400ms 句间隙
    buf.push(voiced(3200))  # 下一句（此时缓冲仅 100ms < 阈值）

    for _ in range(4):  # 拉完 400ms 间隙：连续静音越过判定线，只剩下一句 100ms < 阈值
        out = np.full((3200, 1), 0, dtype=np.int16)
        assert buf.pull_into(out) is False
    assert buf.buffered_frames == 6400

    held = np.full((3200, 1), 0, dtype=np.int16)
    assert buf.pull_into(held) is False
    assert np.all(held == 0), "句间隙低缓冲必须输出静音等待"
    assert buf.buffered_frames == 6400, "等待期不得拉取队列"
    assert buf.hold_events == 1
    assert buf.stats().events == 0, "句间等待属主动停顿，不计欠载"

    pp._handle_abort(ctx)  # 收尾结算，停状态上报线程
