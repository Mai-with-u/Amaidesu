"""音频播放子进程（常驻）：持有声卡流，收 PCM 与控制命令，回传播放进度。

主进程卡顿（GIL 被长占、CPU 过载挤压同进程的音频回调线程）曾导致声卡
回调长时间不被调度，驱动反复播放缓冲区末端硬件帧，听感为持续怪叫
（2026-12-06 场次 89 开播实录约 15 秒）。本模块把声卡流挪进独立子进程：
主进程的任何停顿都不再影响子进程的实时回调，整类传导问题结构性消失。

职责边界：

- 子进程零业务逻辑——只做"收数据 → 喂声卡 → 回传已播数据与统计"；
  口型分析等消费方留在主进程，经"已播数据回传"通路取得与播放游标
  同步的音频（复用 :class:`~src.modules.audio.pcm_stream_buffer.PcmStreamBuffer`
  的 ``on_played_frames`` 钩子）。
- 声卡后端二选一：``sounddevice``（生产）或 ``null``（测试/无声卡环境，
  用真实时间节奏的拉取线程模拟声卡回调，欠载补零统计照常累计）。

消息协议（元组，经 ``multiprocessing.Pipe`` 传输）：

主进程 → 子进程：
- ``("open", req_id, cfg)`` 打开一次播放会话（cfg 见 :func:`_handle_open`）
- ``("write", pcm_bytes)`` 非阻塞写入一块 PCM（原始字节，按会话 dtype 解释）
- ``("eos",)`` 上游块流结束：只标记 EOS，不排空不结算（当前无发送方，
  保留为协议成员；句尾正常停流走 ``drain``）
- ``("abort",)`` 立即中止并丢弃未播缓冲（取消/截断语义）
- ``("drain",)`` 正常停流：标记 EOS、必要时开播排空、等播完、关流并结算
- ``("play_full", req_id, pcm_bytes, samplerate, device_index)`` 全量播放
  一段完整音频（``sounddevice`` 的非阻塞 ``play``，与旧 ``play_audio`` 对应）
- ``("play_stop",)`` 停止全量播放
- ``("set_device", req_id, device_name, device_index)`` 设置输出设备
- ``("query", req_id, op, arg)`` 设备枚举/查询（op 见 :func:`_handle_query`）
- ``("quit",)`` 退出消息循环

子进程 → 主进程：
- ``("ok", req_id, payload)`` / ``("error", req_id, message)`` 请求应答
- ``("started",)`` 声卡流实际开播（预缓冲攒够或句尾短句开播）
- ``("status", stats_tuple, buffered_frames)`` 会话状态周期上报（统计快照）
- ``("played", chunk)`` 刚播出的音频块（主进程分接/口型通路的数据源）
- ``("finished", stats_tuple, driver_statuses, aborted, session_token)`` 会话结算
  （``session_token`` 是主进程打开会话时下发的会话代号；迟到结算如何作废
  属链级时序契约，见 docs/architecture/event-system.md〈语音播放链时序
  契约〉节）
"""

from __future__ import annotations

import importlib
import queue
import threading
import time
from typing import Any, Dict, Optional

import numpy as np

from src.modules.config.core_schemas import SENTENCE_GAP_MIN_BUFFER_MS
from src.modules.logging import get_logger

from .pcm_stream_buffer import PcmStreamBuffer, UnderrunStats

# 回调已播数据的子进程内部转发队列深度上限：回调线程只入队（put_nowait），
# 满了丢弃并计数——回传是口型等装饰性通路，丢块不得拖垮实时回调
_PLAYED_QUEUE_MAXSIZE = 256
# 状态周期上报间隔（秒）：主进程的断流/欠载巡检按此粒度读取子进程状态
_STATUS_INTERVAL_S = 0.25
# null 后端模拟声卡回调的单次拉取块长（秒）：20ms 与常见 PortAudio 回调块同量级
_NULL_BACKEND_BLOCK_S = 0.02


class _CallbackStop(Exception):
    """null 后端的回调停止占位异常（对应 sounddevice 的 CallbackStop）。"""


class _ChildSession:
    """子进程侧一次播放会话的运行期状态。"""

    def __init__(self, buffer: PcmStreamBuffer, stream: Any, token: int = 0) -> None:
        self.buffer = buffer
        self.stream = stream
        self.started = False
        self.closed = False
        self.token = token


class _NullOutputStream:
    """模拟声卡异步回调输出流：真实时间节奏的后台线程拉取缓冲。

    ``sounddevice`` 不可用或测试不依赖真实声卡时使用：``start`` 起一个
    按 20ms 块长持续调用回调的线程，欠载补零统计与句尾排空行为与真实
    声卡一致，从而让"子进程持续消耗缓冲"的隔离验收不依赖音频硬件。
    """

    def __init__(
        self,
        samplerate: int,
        channels: int,
        dtype: Any,
        callback: Any,
        finished_callback: Optional[Any] = None,
    ) -> None:
        self.samplerate = samplerate
        self.channels = channels
        self.dtype = np.dtype(dtype)
        self.callback = callback
        self.finished_callback = finished_callback
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="null-audio-callback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def abort(self) -> None:
        self._stop_event.set()

    def close(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _run(self) -> None:
        # 追赶式节奏：每次迭代按"应消费到的时间位置"补拉差额帧，不依赖
        # sleep 精度——Windows 默认时钟粒度约 15.6ms，按固定块长等待会让
        # 消费速率只有约 0.65 倍实时，欠载统计与播放游标全部失真
        frames_per_block = max(1, int(self.samplerate * _NULL_BACKEND_BLOCK_S))
        start_monotonic = time.monotonic()
        pulled_frames = 0
        while not self._stop_event.is_set():
            target_frames = int((time.monotonic() - start_monotonic) * self.samplerate)
            while pulled_frames < target_frames and not self._stop_event.is_set():
                batch = min(frames_per_block, target_frames - pulled_frames)
                out = np.zeros((batch, self.channels), dtype=self.dtype)
                try:
                    self.callback(out, batch, None, None)
                except _CallbackStop:
                    if self.finished_callback is not None:
                        self.finished_callback()
                    return
                pulled_frames += batch
            self._stop_event.wait(_NULL_BACKEND_BLOCK_S)
        if self.finished_callback is not None:
            self.finished_callback()


class _ChildContext:
    """子进程消息循环的共享状态：会话、管道发送锁、配置。"""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.send_lock = threading.Lock()
        self.logger = get_logger("AudioPlayerProcess")
        self.session: Optional[_ChildSession] = None
        self.prebuffer_seconds = 2.5
        self.sentence_gap_min_buffer_ms = SENTENCE_GAP_MIN_BUFFER_MS
        self.dtype: Any = np.dtype(np.int16)
        self.sample_rate = 32000
        self.channels = 1
        self.device_name: Optional[str] = None
        self.device_index: Optional[int] = None
        self.backend = "sounddevice"
        # 当前会话代号：主进程 open 时下发，随 finished 回传供其对账
        self.session_token = 0
        # 全量播放声卡句柄（sounddevice 的 play/stop 全局态）
        self.playing_req_id: Optional[int] = None
        # 回调已播数据的子进程内部转发队列与泵线程（每会话一套）
        self.played_queue: Optional["queue.Queue[Optional[np.ndarray]]"] = None
        self.played_pump: Optional[threading.Thread] = None
        self.played_dropped = 0
        self.status_stop = threading.Event()
        self.status_thread: Optional[threading.Thread] = None

    def send(self, msg: tuple) -> None:
        with self.send_lock:
            try:
                self.conn.send(msg)
            except Exception as e:  # noqa: BLE001 - 管道对端已关时子进程无从上报，只留本地日志
                self.logger.debug(f"回传消息失败（主进程管道已关闭）: {e}")


def _make_stream(ctx: _ChildContext, buffer: PcmStreamBuffer) -> Any:
    """按当前会话配置创建输出流（sounddevice 或 null 后端）。"""

    def _make_audio_callback(stop_signal: type[BaseException]) -> Any:
        def _audio_callback(outdata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
            _ = (frames, time_info)
            if status:
                buffer.record_driver_status(str(status))
            if buffer.pull_into(outdata):
                raise stop_signal

        return _audio_callback

    def _on_stream_finished() -> None:
        # 只标记"流已停"事件，结算交还给 drain/abort 的消息循环线程做。
        # 结算里的 stream.stop/close 与泵收尾若在驱动回调线程内嵌套执行，
        # Windows 驱动会让该嵌套流操作阻塞约 2 秒（真机探针实测），'finished'
        # 消息随之整体迟到，主进程排空等待的余量被无谓吃掉
        session = ctx.session
        if session is not None:
            session.buffer.mark_stream_finished()
        else:
            buffer.mark_stream_finished()

    if ctx.backend == "null":
        return _NullOutputStream(
            samplerate=ctx.sample_rate,
            channels=ctx.channels,
            dtype=ctx.dtype,
            callback=_make_audio_callback(_CallbackStop),
            finished_callback=_on_stream_finished,
        )

    # sounddevice 是可选依赖：只在生产后端真正用到时才导入（导入期即初始化
    # PortAudio，无音频子系统的环境会抛非 ImportError 异常，一并按降级处理）
    try:
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001 - 依赖缺失降级：子进程按 null 后端语义应答为错误
        raise RuntimeError(f"sounddevice 不可用，无法打开声卡流: {type(e).__name__}: {e}") from e

    # 停止信号必须是 sounddevice 自己的 CallbackStop：库只静默处理这个类型，
    # 自定义异常会按普通回调异常上抛，Windows 下每次流结束弹一次 Python-CFFI 错误窗。
    stop_signal = getattr(sd, "CallbackStop", _CallbackStop)

    return sd.OutputStream(
        samplerate=ctx.sample_rate,
        channels=ctx.channels,
        dtype=ctx.dtype,
        device=ctx.device_index,
        callback=_make_audio_callback(stop_signal),
        finished_callback=_on_stream_finished,
    )


def _finish_played_pump(ctx: _ChildContext) -> None:
    """结束"已播数据 → 主进程"泵线程（推哨兵并等待退出）。"""
    if ctx.played_queue is not None:
        ctx.played_queue.put_nowait(None)
    pump = ctx.played_pump
    if pump is not None and pump is not threading.current_thread():
        pump.join(timeout=2.0)
    ctx.played_queue = None
    ctx.played_pump = None


def _start_status_loop(ctx: _ChildContext) -> None:
    """起会话状态周期上报线程；旧会话的线程先停。"""
    ctx.status_stop.set()
    old = ctx.status_thread
    if old is not None and old is not threading.current_thread():
        old.join(timeout=1.0)
    ctx.status_stop = threading.Event()

    def _loop(stop: threading.Event) -> None:
        # 句间缓冲等待的起止在此记录（回调线程不打日志）：进入时记起点，
        # 退出（缓冲回升或上游结束）时带等待时长收笔
        hold_since: Optional[float] = None
        while not stop.wait(_STATUS_INTERVAL_S):
            session = ctx.session
            if session is None:
                return
            stats = session.buffer.stats()
            ctx.send(("status", _stats_tuple(stats), session.buffer.buffered_frames))
            if session.buffer.hold_active:
                if hold_since is None:
                    hold_since = time.monotonic()
                    ctx.logger.info(
                        f"句间缓冲等待：缓冲 {session.buffer.buffered_seconds():.2f}s 低于下限，"
                        "延长句间停顿等合成追上（属主动停顿，不计欠载）"
                    )
            elif hold_since is not None:
                waited_ms = int((time.monotonic() - hold_since) * 1000)
                hold_since = None
                ctx.logger.info(
                    f"句间缓冲等待结束：延长停顿约 {waited_ms}ms，"
                    f"缓冲已回升到 {session.buffer.buffered_seconds():.2f}s，继续播放"
                )

    ctx.status_thread = threading.Thread(target=_loop, args=(ctx.status_stop,), name="status-report", daemon=True)
    ctx.status_thread.start()


def _stats_tuple(stats: UnderrunStats) -> tuple:
    return (stats.events, stats.frames, stats.max_contiguous_frames, stats.played_frames, stats.sample_rate)


def _close_session(ctx: _ChildContext, session: _ChildSession) -> None:
    """关闭会话底层流与回传通路（幂等）。"""
    if session.closed:
        return
    session.closed = True
    stream = session.stream
    try:
        stream.stop()
    except Exception as e:  # noqa: BLE001 - 收尾路径：停流失败仍要继续关流
        ctx.logger.debug(f"停止输出流异常（已忽略）: {e}")
    try:
        stream.close()
    except Exception as e:  # noqa: BLE001
        ctx.logger.debug(f"关闭输出流异常（已忽略）: {e}")
    _finish_played_pump(ctx)


def _settle(ctx: _ChildContext, session: _ChildSession, *, aborted: bool) -> None:
    """结算并关闭会话：回传最终统计，清空当前会话（已被并发路径结算过则跳过）。"""
    if session.closed or ctx.session is not session:
        return
    _close_session(ctx, session)
    stats = session.buffer.stats()
    statuses = session.buffer.driver_statuses()
    drop_note = f", played_dropped={ctx.played_dropped}" if ctx.played_dropped else ""
    # 欠载/驱动告警由主进程在收到 finished 时统一记录，子进程只在回传块被丢时留痕
    if drop_note:
        ctx.logger.warning(f"子进程已播回传队列溢出，丢弃 {ctx.played_dropped} 块已播音频")
    if session.buffer.hold_events > 0:
        ctx.logger.info(
            f"会话含句间缓冲等待 {session.buffer.hold_events} 次，"
            f"累计延长停顿 {session.buffer.hold_duration_ms}ms（主动停顿，未计入欠载）"
        )
    ctx.session = None
    ctx.status_stop.set()
    ctx.send(("finished", _stats_tuple(stats), statuses, aborted, session.token))


def _maybe_start_stream(ctx: _ChildContext, session: _ChildSession, *, force: bool) -> None:
    """按预缓冲规则（或句尾强制）启动尚未开播的输出流。"""
    if session.started or session.closed or session.buffer.is_aborted:
        return
    if not force and not session.buffer.ready_to_start(ctx.prebuffer_seconds):
        return
    session.stream.start()
    session.started = True
    ctx.send(("started",))


def _handle_drain(ctx: _ChildContext) -> None:
    """正常停流：标记 EOS、开播排空、等播完、结算。"""
    session = ctx.session
    if session is None:
        return
    session.buffer.mark_eos()
    _maybe_start_stream(ctx, session, force=session.buffer.buffered_frames > 0)
    if session.started and not session.buffer.is_aborted:
        timeout_s = max(5.0, session.buffer.buffered_seconds() + 5.0)
        session.buffer.wait_finished(timeout=timeout_s)
    _settle(ctx, session, aborted=session.buffer.is_aborted)


def _handle_abort(ctx: _ChildContext) -> None:
    """取消路径：丢弃全部未播缓冲并立即结算。"""
    session = ctx.session
    if session is None:
        return
    session.buffer.abort()
    _settle(ctx, session, aborted=True)


def _handle_open(ctx: _ChildContext, req_id: int, cfg: Dict[str, Any]) -> None:
    """打开一次播放会话（先关掉残留会话，句柄不泄漏）。"""
    stale = ctx.session
    if stale is not None:
        stale.buffer.abort()
        _settle(ctx, stale, aborted=True)
    ctx.sample_rate = int(cfg["sample_rate"])
    ctx.channels = int(cfg["channels"])
    ctx.dtype = np.dtype(cfg["dtype"])
    ctx.prebuffer_seconds = float(cfg.get("prebuffer_seconds", 2.5))
    ctx.sentence_gap_min_buffer_ms = int(cfg.get("sentence_gap_min_buffer_ms", SENTENCE_GAP_MIN_BUFFER_MS))
    ctx.backend = str(cfg.get("backend", "sounddevice"))
    ctx.device_index = cfg.get("device_index")
    ctx.session_token = int(cfg.get("session_token", 0))

    played_queue_holder: "queue.Queue[Optional[np.ndarray]]" = queue.Queue(maxsize=_PLAYED_QUEUE_MAXSIZE)
    ctx.played_queue = played_queue_holder
    ctx.played_dropped = 0

    def _on_played(chunk: np.ndarray) -> None:
        try:
            played_queue_holder.put_nowait(chunk)
        except queue.Full:
            ctx.played_dropped += 1

    try:
        buffer = PcmStreamBuffer(
            sample_rate=ctx.sample_rate,
            channels=ctx.channels,
            dtype=ctx.dtype,
            on_played_frames=_on_played,
            sentence_gap_min_buffer_ms=ctx.sentence_gap_min_buffer_ms,
        )
        stream = _make_stream(ctx, buffer)
    except Exception as e:  # noqa: BLE001 - 开流失败以 error 应答主进程
        ctx.played_queue = None
        ctx.send(("error", req_id, f"打开声卡输出流失败: {e}"))
        return

    ctx.session = _ChildSession(buffer=buffer, stream=stream, token=ctx.session_token)
    _start_played_pump_from(ctx, played_queue_holder)
    _start_status_loop(ctx)
    ctx.send(("ok", req_id, None))


def _start_played_pump_from(ctx: _ChildContext, played_queue: "queue.Queue[Optional[np.ndarray]]") -> None:
    def _pump() -> None:
        while True:
            item = played_queue.get()
            if item is None:
                return
            ctx.send(("played", item))

    ctx.played_pump = threading.Thread(target=_pump, name="played-pump", daemon=True)
    ctx.played_pump.start()


def _handle_write(ctx: _ChildContext, pcm_bytes: bytes) -> None:
    session = ctx.session
    if session is None:
        return
    chunk = np.frombuffer(pcm_bytes, dtype=ctx.dtype)
    session.buffer.push(chunk)
    _maybe_start_stream(ctx, session, force=False)


def _handle_eos(ctx: _ChildContext) -> None:
    """上游块流结束：只标记 EOS，不排空不结算（当前无发送方，句尾停流走 drain）。"""
    session = ctx.session
    if session is None:
        return
    session.buffer.mark_eos()


def _handle_play_full(ctx: _ChildContext, req_id: int, pcm_bytes: bytes, samplerate: int, device_index: Any) -> None:
    try:
        # 可选依赖延迟加载：sounddevice 导入期即初始化 PortAudio，放到用时导入，缺音频子系统时按 error 应答降级
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001
        ctx.send(("error", req_id, f"sounddevice 不可用，无法全量播放: {e}"))
        return
    audio = np.frombuffer(pcm_bytes, dtype=ctx.dtype)
    try:
        sd.stop()
        sd.play(audio, samplerate=samplerate, device=device_index)
        ctx.playing_req_id = req_id
        ctx.send(("ok", req_id, None))
    except Exception as e:  # noqa: BLE001 - 播放失败以 error 应答
        ctx.send(("error", req_id, f"全量播放启动失败: {e}"))


def _handle_play_stop(ctx: _ChildContext) -> None:
    try:
        # 可选依赖延迟加载：sounddevice 导入期即初始化 PortAudio，放到用时导入，缺失时只留日志不中断
        import sounddevice as sd

        sd.stop()
    except Exception as e:  # noqa: BLE001 - 停播失败只留日志
        ctx.logger.debug(f"停止全量播放异常（已忽略）: {e}")


def _handle_query(ctx: _ChildContext, req_id: int, op: str, arg: Any) -> None:
    """设备枚举/查询：在子进程执行（子进程持有 sounddevice 与声卡视图）。"""
    try:
        # 可选依赖延迟加载：sounddevice 导入期即初始化 PortAudio，放到用时导入，缺音频子系统时按 error 应答降级
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001
        ctx.send(("error", req_id, f"sounddevice 不可用，无法查询设备: {e}"))
        return
    try:
        if op == "find_device_index":
            name = str(arg or "").lower()
            if name:
                for i, device in enumerate(sd.query_devices()):
                    if (
                        name in str(getattr(device, "name", "")).lower()
                        and getattr(device, "max_output_channels", 0) > 0
                    ):
                        ctx.send(("ok", req_id, i))
                        return
            default_out = sd.default.device[1]
            ctx.send(("ok", req_id, None if default_out == -1 else default_out))
        elif op == "list_output_devices":
            devices = []
            for i, device in enumerate(sd.query_devices()):
                if getattr(device, "max_output_channels", 0) > 0:
                    devices.append(
                        {
                            "index": i,
                            "name": str(getattr(device, "name", "Unknown")),
                            "max_output_channels": int(getattr(device, "max_output_channels", 0)),
                            "default_samplerate": int(getattr(device, "default_samplerate", 0)),
                        }
                    )
            ctx.send(("ok", req_id, devices))
        elif op == "get_device_info":
            index = arg
            if index is None:
                index = sd.default.device[1]
            if index == -1 or index is None:
                ctx.send(("ok", req_id, None))
                return
            device = sd.query_devices(index)
            ctx.send(
                (
                    "ok",
                    req_id,
                    {
                        "index": int(index),
                        "name": str(getattr(device, "name", "Unknown")),
                        "max_output_channels": int(getattr(device, "max_output_channels", 0)),
                        "max_input_channels": int(getattr(device, "max_input_channels", 0)),
                        "default_samplerate": int(getattr(device, "default_samplerate", 0)),
                    },
                )
            )
        else:
            ctx.send(("error", req_id, f"未知设备查询操作: {op}"))
    except Exception as e:  # noqa: BLE001 - 查询失败以 error 应答
        ctx.send(("error", req_id, f"设备查询失败: {e}"))


def _preimport_sounddevice() -> None:
    """后台预载声卡库：首次 open 握手不必承担库加载耗时（冷启动曾撞主进程应答超时）。"""

    def _load() -> None:
        try:
            importlib.import_module("sounddevice")
        except Exception as e:  # noqa: BLE001 - 预载失败不干扰主流程，open 时按原路径报错
            get_logger("AudioPlayerProcess").debug(f"预载声卡库失败（open 时按原路径重试）: {type(e).__name__}: {e}")

    threading.Thread(target=_load, name="sounddevice-preimport", daemon=True).start()


def player_process_main(conn: Any) -> None:
    """子进程入口：后台预载声卡库，同时进入消息循环。"""
    _preimport_sounddevice()
    run_message_loop(conn)


def run_message_loop(conn: Any) -> None:
    """循环处理主进程命令，直到收到 quit 或管道关闭。

    不含声卡库预载：预载线程会改写整个进程的模块表，只适合在独占的子进程里启动；
    在别的进程内直接驱动消息循环时用本函数。
    """
    ctx = _ChildContext(conn)
    logger = ctx.logger
    logger.debug("音频播放子进程已启动")
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            logger.debug("音频播放子进程：主进程管道已关闭，退出")
            return
        except KeyboardInterrupt:
            return
        try:
            kind = msg[0]
            if kind == "quit":
                session = ctx.session
                if session is not None:
                    session.buffer.abort()
                    _settle(ctx, session, aborted=True)
                return
            if kind == "open":
                _handle_open(ctx, int(msg[1]), msg[2])
            elif kind == "write":
                _handle_write(ctx, msg[1])
            elif kind == "eos":
                _handle_eos(ctx)
            elif kind == "abort":
                _handle_abort(ctx)
            elif kind == "drain":
                _handle_drain(ctx)
            elif kind == "play_full":
                _handle_play_full(ctx, int(msg[1]), msg[2], int(msg[3]), msg[4])
            elif kind == "play_stop":
                _handle_play_stop(ctx)
            elif kind == "set_device":
                ctx.device_name = msg[2]
                ctx.device_index = msg[3]
                ctx.send(("ok", int(msg[1]), None))
            elif kind == "query":
                _handle_query(ctx, int(msg[1]), msg[2], msg[3])
            else:
                logger.warning(f"音频播放子进程收到未知消息类型，已忽略: {kind}")
        except Exception as e:  # noqa: BLE001 - 单条命令失败不得终止子进程消息循环
            logger.error(f"音频播放子进程处理命令 {msg[0] if isinstance(msg, tuple) else '?'} 失败: {e}", exc=True)


__all__ = ["player_process_main", "run_message_loop"]
