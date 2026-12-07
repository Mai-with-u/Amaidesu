"""复现验证：主进程占住 GIL 时，同进程声卡回调线程停摆（怪叫根因）。

2026-12-06 场次 89 实录：主进程停摆约 15 秒期间声卡回调不被调度，驱动反复
播放缓冲区末端硬件帧，观众听到持续怪叫。本文件用测试替身把根因钉在
"回调与主线程同进程、共享 GIL"上：

- 驱动回调替身（``FakeCallbackOutputStream.pull``）是普通 Python 线程，
  执行回调体必须持有 GIL；
- 测试把 GIL 交接间隔调大到超过整个观测窗口（``sys.setswitchinterval``），
  再用纯 Python 计算紧循环占住 GIL——``time.sleep`` 会释放 GIL 起不到
  占用效果，不能用它；
- 断言窗口内回调消费帧数远低于实时播放所需：回调停摆 = 驱动重复末帧，
  与场 89 的"补零统计冻结"诊断依据一致。

真实事故中停摆也可能是系统级 CPU 过载挤压实时线程（未钉死），本测试固定
的是 GIL 挤压这一机制；两种机制都被"播放挪独立子进程"结构性消除。
"""

from __future__ import annotations

import sys
import threading
import time

import numpy as np

import src.modules.audio.audio_device_manager as adm_module
from src.modules.audio.audio_device_manager import AudioDeviceManager
from tests.modules.audio.fakes import make_fake_sounddevice

SAMPLE_RATE = 32000
# 观测窗口（秒）：窗口内正常回调应消费约 5 秒音频，停摆时接近 0
_HOLD_SECONDS = 4.0
# 停摆判定线（帧）：低于 0.5 秒的量即认定回调基本没被调度
_STARVED_FRAMES_LIMIT = SAMPLE_RATE // 2


def _hold_gil(seconds: float) -> None:
    """纯 Python 计算紧循环占住 GIL 直到截止时刻。"""
    deadline = time.monotonic() + seconds
    accumulator = 0
    while time.monotonic() < deadline:
        accumulator += sum(i * i for i in range(1000))
    assert accumulator >= 0  # 防优化告警；循环本身即目的


def test_in_process_audio_callback_starves_while_main_holds_gil(monkeypatch) -> None:
    """主线程占住 GIL 期间，同进程回调线程消费帧数远低于实时播放量。"""
    fake_sd = make_fake_sounddevice()
    monkeypatch.setattr(adm_module, "sd", fake_sd, raising=False)
    monkeypatch.setattr(adm_module, "DEPENDENCIES_OK", True)

    manager = AudioDeviceManager(
        sample_rate=SAMPLE_RATE,
        channels=1,
        dtype=np.int16,
        prebuffer_seconds=1.0,
        stall_watchdog_enabled=False,
    )
    stream = manager.open_output_stream()
    assert stream is not None
    manager.start_prepared_stream(stream, utterance_id="repro")

    # 预灌 10 秒音频：窗口内回调有充足可播数据，消费量只受调度限制
    one_second = np.zeros(SAMPLE_RATE, dtype=np.int16)
    for _ in range(10):
        manager.write_chunk(one_second)
    assert manager.is_stream_started

    # 模拟声卡中断回调：普通 Python 线程按 20ms 块长拉取（回调体持 GIL 才能执行）
    pulled_frames = 0
    stop_event = threading.Event()

    def _driver_loop() -> None:
        nonlocal pulled_frames
        while not stop_event.is_set():
            stream.pull(640)
            pulled_frames += 640
            stop_event.wait(0.02)

    driver = threading.Thread(target=_driver_loop, name="fake-audio-callback", daemon=True)
    driver.start()
    try:
        deadline = time.monotonic() + 5.0
        while pulled_frames < 640 * 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pulled_frames > 0, "回调线程未运行，测试搭建有误"

        pulled_before_hold = pulled_frames
        old_switch_interval = sys.getswitchinterval()
        # 把 GIL 交接间隔调大超过观测窗口：主线程的紧循环在整个窗口内不交出 GIL
        sys.setswitchinterval(_HOLD_SECONDS * 2)
        try:
            _hold_gil(_HOLD_SECONDS)
        finally:
            sys.setswitchinterval(old_switch_interval)
        # 循环刚结束的瞬间快照（此刻回调线程还没抢到 GIL，读数即窗口内消费量）
        pulled_during_hold = pulled_frames - pulled_before_hold
    finally:
        stop_event.set()
        driver.join(timeout=2.0)
        manager.stop_stream(discard_pending=True)

    realtime_frames = int(SAMPLE_RATE * _HOLD_SECONDS)
    assert pulled_during_hold < _STARVED_FRAMES_LIMIT, (
        f"回调线程在 GIL 被占住的 {_HOLD_SECONDS}s 内消费了 {pulled_during_hold} 帧"
        f"（实时应约 {realtime_frames} 帧）——停摆复现失败，前提不成立"
    )
