"""主进程侧的音频播放代理：把 PCM 与控制命令转发给播放子进程。

主进程侧公开方法形状与
:class:`~src.modules.audio.audio_device_manager.AudioDeviceManager` 保持一致
（``open_output_stream`` / ``start_prepared_stream`` / ``write_chunk`` /
``stop_stream`` / ``play_audio`` / ``stop_audio`` 与欠载统计等属性），TTS
引擎与回放调试卡不改调用方式，只把构造点换到本类。

内部职责：

- 常驻子进程生命周期：``multiprocessing`` spawn 启动（daemon 进程随主进程
  退出被连带结束，不留孤儿）；子进程意外死亡时记告警日志，下一次播放操作
  惰性重启。
- 分接（``AudioSink``）留在主进程：子进程回传"已播数据"，本类经后台泵递入
  注入的 sink，口型分析与句间隙检测的调用形状不变。
- 句间缓冲节流：阈值随会话打开下发，子进程在句间隙缓冲不足时自行延长句间
  停顿等合成追上（主动停顿不计欠载）；主进程侧只透传配置，不参与判定。
- 欠载/断流巡检：子进程周期上报统计与缓冲余量，本类按缓存值执行与旧
  实现同语义的告警判定。

子进程协议见 :mod:`src.modules.audio.player_process`。
"""

from __future__ import annotations

import asyncio
import atexit
from dataclasses import dataclass
import multiprocessing
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import numpy as np

from src.modules.config.core_schemas import SENTENCE_GAP_MIN_BUFFER_MS, StreamingPlaybackParams
from src.modules.logging import get_logger

from .pcm_stream_buffer import UnderrunStats
from .player_process import _STATUS_INTERVAL_S, player_process_main

# 请求应答等待上限（秒）：子进程开流/查询通常毫秒级，超时视为子进程异常
_REQUEST_TIMEOUT_S = 5.0
# 正常停流排空等待上限的兜底（秒）：实际上限按缓冲余量动态放宽
_DRAIN_TIMEOUT_FLOOR_S = 5.0


@dataclass
class _PreparedStreamHandle:
    """``open_output_stream`` 返回的不透明会话句柄（替代旧声卡流对象）。"""

    sample_rate: int
    channels: int
    dtype_name: str
    prebuffer_seconds: float


class ProcessAudioDeviceManager:
    """音频设备管理器（播放隔离在独立子进程中执行）。

    公开接口与 ``AudioDeviceManager`` 同形状；声卡流、预缓冲开播与欠载补零
    都发生在子进程，主进程卡顿不再影响实时回调。
    """

    def __init__(
        self,
        sample_rate: int = 32000,
        channels: int = 1,
        dtype: type = np.int16,
        sink: Optional[Any] = None,
        prebuffer_seconds: float = 2.5,
        sentence_gap_min_buffer_ms: int = SENTENCE_GAP_MIN_BUFFER_MS,
        backend: str = "sounddevice",
        stall_threshold_ms: int = 5000,
        stall_watchdog_enabled: bool = True,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        """
        Args:
            sample_rate: 采样率
            channels: 声道数
            dtype: 数据类型（np.int16 / np.float32 等）
            sink: 可选音频分接接收方（``AudioSink`` 协议形状；主进程侧递入）
            prebuffer_seconds: 预缓冲秒数（传给子进程生效）
            sentence_gap_min_buffer_ms: 句间缓冲下限（毫秒）：句间隙处剩余缓冲
                低于该值时，子进程延长这次句间停顿等合成追上，避免下一句句中
                欠载碎静音；0 = 关闭节流（传给子进程生效）
            backend: 子进程声卡后端："sounddevice"（生产）或 "null"（测试/
                无声卡环境，真实时间节奏拉取，欠载统计照常累计）
            stall_threshold_ms: 播放中断流判定阈值（毫秒）
            stall_watchdog_enabled: 是否启动后台断流/欠载巡检线程（测试可关）
            clock: 单调时钟（秒），缺省 ``time.monotonic``；测试注入后时间可控
        """
        self.logger = get_logger("ProcessAudioDeviceManager")
        self.sample_rate = sample_rate
        self.channels = channels
        self.dtype = np.dtype(dtype)
        self._sink = sink
        self.prebuffer_seconds = prebuffer_seconds
        self.sentence_gap_min_buffer_ms = max(0, int(sentence_gap_min_buffer_ms))
        self.backend = backend

        self.output_device_name: Optional[str] = None
        self.output_device_index: Optional[int] = None

        self._state_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._req_seq = 0
        self._req_replies: Dict[int, tuple] = {}
        self._req_events: Dict[int, threading.Event] = {}

        # 会话状态（缓存子进程周期上报的值；跨线程经 _state_lock 读写）
        self._active_handle: Optional[_PreparedStreamHandle] = None
        self._stream_started = False
        self._playback_begun = False
        self._eos_sent = False
        self._last_stats = UnderrunStats(sample_rate=sample_rate)
        self._last_driver_statuses: List[str] = []
        self._session_utterance_id = ""
        self._session_write_count = 0
        self._session_last_write_at: Optional[float] = None
        self._session_max_write_gap_ms = 0.0
        self._session_finished = threading.Event()
        self._cached_buffered_frames = 0
        self._cached_buffered_at: float = 0.0
        # 声卡流真正开播时的可选通知（TTS 侧据此记录真实开口延迟；与句尾事件无关）
        self._playback_started_callback: Optional[Callable[[str], None]] = None
        # 当前会话代号：open 时递增下发给子进程，用于识别旧会话的迟到结算
        self._session_token = 0

        # 分接泵：子进程回传的已播数据 → 注入的 sink（口型等装饰性通路）
        self._sink_queue: Optional["queue.Queue[Optional[np.ndarray]]"] = queue.Queue() if sink is not None else None
        self._sink_thread: Optional[threading.Thread] = None
        self._sink_drop = threading.Event()
        self._sink_session_open = False

        # 断流巡检（语义与旧实现一致：开播后超阈值无新块告警 + 新欠载告警）
        self.stall_threshold_ms = stall_threshold_ms
        self.stall_watchdog_enabled = stall_watchdog_enabled
        self._clock = clock
        self._last_block_monotonic: Optional[float] = None
        self._stall_alerted = False
        self._playback_session_active = False
        self._underrun_reported_events = 0
        self._stall_stop_event = threading.Event()
        self._stall_watchdog: Optional[threading.Thread] = None

        self._shutting_down = False
        self._proc: Optional[Any] = None
        self._conn: Optional[Any] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._spawn_child()
        atexit.register(self.close)

    # -----子进程生命周期-----

    def _spawn_child(self) -> None:
        """启动（或重启）播放子进程与回传读取线程。"""
        ctx = multiprocessing.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        # daemon 进程随主进程退出被连带结束：主进程不留孤儿音频进程
        proc = ctx.Process(
            target=player_process_main,
            args=(child_conn,),
            name="audio-player-process",
            daemon=True,
        )
        proc.start()
        # 子进程持有自己的端；父进程侧不关会导致 EOF 永远收不到
        child_conn.close()
        self._conn = parent_conn
        self._proc = proc
        self._reader_thread = threading.Thread(target=self._reader_loop, name="audio-player-reader", daemon=True)
        self._reader_thread.start()
        self.logger.info(f"音频播放子进程已启动 (pid={proc.pid}, backend={self.backend})")

    def _ensure_child(self) -> bool:
        """子进程不在（崩溃/已死）时告警并惰性重启；返回是否可用。"""
        with self._state_lock:
            proc = self._proc
        if proc is not None and proc.is_alive():
            return True
        if self._shutting_down:
            return False
        exitcode = proc.exitcode if proc is not None else None
        self.logger.warning(f"音频播放子进程已死亡 (exitcode={exitcode})，重启子进程")
        # 死亡子进程的会话按中止结算：清理分接会话，欠载统计按最后缓存值保留
        self._teardown_local_session()
        with self._state_lock:
            self._cached_buffered_frames = 0
        self._spawn_child()
        return self._proc is not None and self._proc.is_alive()

    def _reader_loop(self) -> None:
        """读取线程：分发子进程消息（应答/状态/已播数据/结算）。"""
        conn = self._conn
        while True:
            try:
                msg = conn.recv()
            except (EOFError, OSError):
                if not self._shutting_down:
                    self.logger.warning("音频播放子进程管道关闭（子进程退出或崩溃）")
                return
            kind = msg[0]
            if kind in ("ok", "error"):
                req_id = int(msg[1])
                event = self._req_events.get(req_id)
                if event is not None:
                    self._req_replies[req_id] = msg
                    event.set()
                else:
                    self.logger.debug(f"收到无主应答 req_id={req_id}（已忽略，请求方可能已超时）: {kind}")
            elif kind == "started":
                with self._state_lock:
                    self._stream_started = True
                    self._playback_begun = True
                    utterance_id = self._session_utterance_id
                self._notify_playback_started(utterance_id)
            elif kind == "status":
                self._on_status(msg[1], msg[2])
            elif kind == "played":
                self._on_played_chunk(msg[1])
            elif kind == "finished":
                self._on_finished(msg[1], msg[2], msg[3], msg[4])
            else:
                self.logger.debug(f"忽略子进程未知消息类型: {kind}")

    def _on_status(self, stats_tuple: tuple, buffered_frames: int) -> None:
        stats = UnderrunStats(*stats_tuple)
        with self._state_lock:
            self._last_stats = stats
            self._cached_buffered_frames = buffered_frames
            self._cached_buffered_at = self._now()

    def _on_played_chunk(self, chunk: np.ndarray) -> None:
        sink_queue = self._sink_queue
        if sink_queue is None:
            return
        try:
            sink_queue.put_nowait(chunk)
        except queue.Full:
            self.logger.warning("分接已播队列已满，丢弃一块已播音频（口型通路降级）")

    def _on_finished(self, stats_tuple: tuple, driver_statuses: List[str], aborted: bool, session_token: int) -> None:
        stats = UnderrunStats(*stats_tuple)
        with self._state_lock:
            self._last_stats = stats
            self._last_driver_statuses = list(driver_statuses)
            has_active_session = self._active_handle is not None
            # 旧会话的迟到结算（上一句被中止/接管后才送达）不得清当前会话状态，
            # 否则下一句的排空等待被预先置位、状态被清零，播放链路被误断
            if has_active_session and session_token != self._session_token:
                self.logger.debug(f"忽略旧会话的迟到结算（token={session_token}，会话已被接管）")
                return
            if has_active_session:
                self._cached_buffered_frames = 0
                self._stream_started = False
                self._playback_begun = False
                self._eos_sent = False
                self._playback_session_active = False
        if stats.events > 0 or driver_statuses:
            with self._state_lock:
                utterance_id = self._session_utterance_id
                write_count = self._session_write_count
                max_write_gap_ms = self._session_max_write_gap_ms
            status_suffix = f", driver_statuses={driver_statuses}" if driver_statuses else ""
            driver_underflows = sum(1 for status in driver_statuses if "underflow" in status.lower())
            self.logger.warning(
                f"流式播放结束含欠载/驱动告警: utterance_id={utterance_id or '-'}, "
                f"events={stats.events}, 补零静音={stats.duration_ms}ms, "
                f"最长单次={stats.max_contiguous_ms}ms, 已播={stats.played_ms}ms, "
                f"写入块={write_count}, 最大块间隔={max_write_gap_ms:.0f}ms, "
                f"驱动下溢={driver_underflows}{status_suffix}"
            )
        elif aborted:
            self.logger.debug("流式播放已被取消（子进程丢弃未播缓冲）")
        if has_active_session:
            self._session_finished.set()

    def _request(self, msg_tail: tuple, timeout_s: float = _REQUEST_TIMEOUT_S) -> Any:
        """同步请求-应答：发给子进程并等应答；失败抛 RuntimeError。"""
        if not self._ensure_child():
            raise RuntimeError("音频播放子进程不可用")
        conn = self._conn
        with self._req_lock:
            self._req_seq += 1
            req_id = self._req_seq
            self._req_events[req_id] = threading.Event()
        try:
            with self._send_lock:
                conn.send(("open" if msg_tail[0] == "open" else msg_tail[0], req_id, *msg_tail[1:]))
            if not self._req_events[req_id].wait(timeout_s):
                raise RuntimeError(f"音频播放子进程应答超时（{timeout_s:.1f}s）: {msg_tail[0]}")
            reply = self._req_replies.pop(req_id)
            if reply[0] == "error":
                raise RuntimeError(str(reply[2]))
            return reply[2]
        finally:
            self._req_events.pop(req_id, None)
            self._req_replies.pop(req_id, None)

    def _send_command(self, msg: tuple) -> None:
        """单向命令（无应答）；子进程死亡时静默失败（下个操作会触发重启）。"""
        conn = self._conn
        if conn is None:
            return
        with self._send_lock:
            try:
                conn.send(msg)
            except Exception as e:  # noqa: BLE001 - 管道已断：交由 _ensure_child 重启路径处理
                self.logger.debug(f"发送命令 {msg[0]} 失败（子进程管道已断）: {e}")

    def close(self) -> None:
        """通知子进程退出并回收资源（进程为 daemon，主进程退出时也会被连带结束）。"""
        if self._shutting_down:
            return
        self._shutting_down = True
        self._stall_stop_event.set()
        self._send_command(("quit",))
        proc = self._proc
        if proc is not None:
            proc.join(timeout=3.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=1.0)
        self.logger.info("音频播放子进程已退出")

    # -----分接（主进程侧：子进程回传的已播数据递给注入的 sink）-----

    def set_playback_started_callback(self, callback: Optional[Callable[[str], None]]) -> None:
        """设置声卡流实际开播回调；回调参数是本会话的 utterance_id。"""
        with self._state_lock:
            self._playback_started_callback = callback

    def _notify_playback_started(self, utterance_id: str) -> None:
        with self._state_lock:
            callback = self._playback_started_callback
        if callback is None:
            return
        try:
            callback(utterance_id or "")
        except Exception as e:  # noqa: BLE001 - 通知是旁路，不得影响播放主链路
            self.logger.warning(f"播放开播回调异常（已忽略）: utterance_id={utterance_id or '-'}, err={e}")

    def _sink_start(self, utterance_id: str = "") -> None:
        if self._sink is None:
            return
        try:
            self._sink.start(utterance_id)
        except Exception as e:
            self.logger.warning(f"音频分接 start 异常（已忽略）: {e}")

    def _sink_stop(self) -> None:
        if self._sink is None:
            return
        try:
            self._sink.stop()
        except Exception as e:
            self.logger.warning(f"音频分接 stop 异常（已忽略）: {e}")

    def _run_sink_pump(self) -> None:
        """后台消费子进程回传的已播数据并递入 AudioSink。"""
        assert self._sink_queue is not None
        while True:
            item = self._sink_queue.get()
            try:
                if item is None:
                    return
                if self._sink_drop.is_set():
                    continue
                self._sink.feed(item, self.sample_rate)
            except Exception as e:
                self.logger.warning(f"音频分接 feed 异常（已忽略）: {e}")
            finally:
                self._sink_queue.task_done()

    def _finish_sink_pump(self) -> None:
        if self._sink_queue is None:
            return
        self._sink_queue.put_nowait(None)
        sink_thread = self._sink_thread
        if sink_thread is not None and sink_thread is not threading.current_thread():
            sink_thread.join(timeout=2.0)
            if sink_thread.is_alive():
                self.logger.warning("音频分接泵收尾超时未退出")
        self._sink_thread = None

    def _teardown_local_session(self) -> None:
        """清理主进程侧会话状态（分接泵、监控），不动子进程。"""
        if self._sink_session_open:
            self._sink_drop.set()
            self._finish_sink_pump()
            self._sink_stop()
            self._sink_session_open = False
            self._sink_drop.clear()
        self._stop_playback_session()
        with self._state_lock:
            self._active_handle = None
            self._stream_started = False
            self._playback_begun = False
            self._eos_sent = False
            self._playback_session_active = False

    def wait_until_sink_drained(self) -> None:
        """等待子进程已回传的已播数据全部递入分接。"""
        if self._sink_queue is not None:
            self._sink_queue.join()

    # -----设备查询（转发子进程执行）-----

    def find_device_index(self, device_name: Optional[str]) -> Optional[int]:
        """按名称查输出设备索引；未命中回退系统默认输出。"""
        try:
            return self._request(("query", "find_device_index", device_name or ""))
        except Exception as e:
            self.logger.error(f"查找音频设备时出错: {e}")
            return None

    def set_output_device(self, device_name: Optional[str] = None, device_index: Optional[int] = None) -> None:
        """设置输出设备（子进程在打开声卡流时使用）。"""
        if device_index is not None:
            self.output_device_index = device_index
            self.output_device_name = None
        elif device_name:
            self.output_device_name = device_name
            self.output_device_index = self.find_device_index(device_name)
        try:
            self._request(("set_device", self.output_device_name, self.output_device_index))
        except Exception as e:
            self.logger.warning(f"设置输出设备失败: {e}")
            return
        self.logger.info(f"设置输出设备: name={self.output_device_name}, index={self.output_device_index}")

    def list_output_devices(self) -> List[Dict[str, Any]]:
        """列出所有输出设备。"""
        try:
            result = self._request(("query", "list_output_devices", None))
            return list(result or [])
        except Exception as e:
            self.logger.error(f"列出音频设备时出错: {e}")
            return []

    def get_device_info(self, device_index: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """获取设备信息。"""
        try:
            result = self._request(("query", "get_device_info", device_index if device_index is not None else None))
            return dict(result) if result else None
        except Exception as e:
            self.logger.error(f"获取设备信息失败: {e}")
            return None

    # -----流式播放会话-----

    def warmup(self) -> None:
        """播放预热：确保播放子进程在位（死亡时按惰性重启路径拉起新进程）。

        子进程本身在构造时即拉起；本方法供装配期显式调用，把"子进程不在"
        的发现时机从第一句提前到启动期——冷启动加载音频库的数秒会让首句
        open 握手撞应答超时。
        """
        if not self._ensure_child():
            self.logger.warning("播放预热失败：播放子进程不可用（首次播放时将重试）")

    def open_output_stream(self) -> Any:
        """在子进程打开一次播放会话；返回不透明句柄（旧代码的"声卡流"位）。

        打开失败（子进程不可用 / 应答超时 / 子进程开流报错）直接上抛：吞成
        None 会让调用方把整句静音走完并按正常完成记录；上抛后各 TTS 后端按
        既有的语句失败路径记录（tts.utterance.failed）。
        """
        with self._state_lock:
            self._session_token += 1
            session_token = self._session_token
        try:
            self._request(
                (
                    "open",
                    {
                        "sample_rate": self.sample_rate,
                        "channels": self.channels,
                        "dtype": self.dtype.name,
                        "prebuffer_seconds": self.prebuffer_seconds,
                        "sentence_gap_min_buffer_ms": self.sentence_gap_min_buffer_ms,
                        "backend": self.backend,
                        "device_index": self.output_device_index,
                        "session_token": session_token,
                    },
                )
            )
        except Exception as e:
            self.logger.error(f"打开音频播放会话失败: {e}")
            raise
        return _PreparedStreamHandle(
            sample_rate=self.sample_rate,
            channels=self.channels,
            dtype_name=self.dtype.name,
            prebuffer_seconds=self.prebuffer_seconds,
        )

    def start_prepared_stream(self, stream: Any, utterance_id: str = "") -> None:
        """用已打开的会话开始一句。

        分接会话在这里同步开启（口型分析器要在事件循环里起后台任务）；
        慢的"打开声卡"已在子进程完成，本方法在主进程是轻量操作。
        """
        with self._state_lock:
            has_stale = self._active_handle is not None
        if has_stale:
            self.stop_stream(discard_pending=True)

        self._session_finished.clear()
        with self._state_lock:
            self._active_handle = stream
            self._stream_started = False
            self._playback_begun = False
            self._eos_sent = False
            self._last_stats = UnderrunStats(sample_rate=self.sample_rate)
            self._underrun_reported_events = 0
            self._session_utterance_id = str(utterance_id or "")
            self._session_write_count = 0
            self._session_last_write_at = None
            self._session_max_write_gap_ms = 0.0
            self._cached_buffered_frames = 0
            self._cached_buffered_at = self._now()
            self._stall_alerted = False

        self._sink_session_open = True
        self._sink_drop.clear()
        self._sink_start(utterance_id)
        if self._sink_queue is not None:
            sink_thread = threading.Thread(target=self._run_sink_pump, name="audio-sink-pump", daemon=True)
            self._sink_thread = sink_thread
            sink_thread.start()
        self._start_playback_session()
        self.logger.debug("流式播放会话已就绪（播放子进程侧等待预缓冲）")

    def write_chunk(self, chunk: np.ndarray) -> None:
        """向子进程播放缓冲非阻塞写入一个音频块（预缓冲开播在子进程完成）。"""
        arr = np.asarray(chunk)
        if arr.size == 0:
            return
        now = self._now()
        with self._state_lock:
            active = self._active_handle is not None
        if not active:
            return
        self._send_command(("write", arr.tobytes()))
        with self._state_lock:
            self._last_block_monotonic = now
            self._stall_alerted = False
            # 记录本句喂流节拍，欠载/结束告警里带出块间隔，便于区分主循环卡顿与服务端分段间隔
            if self._session_last_write_at is not None:
                gap_ms = max(0.0, (now - self._session_last_write_at) * 1000.0)
                self._session_max_write_gap_ms = max(self._session_max_write_gap_ms, gap_ms)
            self._session_last_write_at = now
            self._session_write_count += 1
        self.check_playback_underrun()

    def stop_stream(self, discard_pending: bool = False) -> None:
        """停止并关闭流式播放。

        Args:
            discard_pending: True 立即中止子进程播放并丢弃未播缓冲（取消/
                截断语义）；默认 False 标记句尾，等子进程把余量播完后结算。
        """
        if discard_pending:
            self._send_command(("abort",))
            self._teardown_local_session()
            return

        session_active = False
        buffered_seconds = 0.0
        with self._state_lock:
            session_active = self._active_handle is not None
            buffered_seconds = self._cached_buffered_frames / max(1, self.sample_rate)
        if not session_active:
            return

        # 正常停流发 drain（子进程侧"强制开播排空 + 播完结算"）：只标 EOS 不排空的话，
        # 预缓冲未达则声卡流从未开播、无人结算，余量在此被超时兜底丢弃（场 90 短首句丢段实证）
        self._send_command(("drain",))
        with self._state_lock:
            self._eos_sent = True
        # 子进程负责"必要则开播排空 + 播完结算"；finished 消息触发 _on_finished
        timeout_s = max(_DRAIN_TIMEOUT_FLOOR_S, buffered_seconds + _DRAIN_TIMEOUT_FLOOR_S)
        if not self._session_finished.wait(timeout=timeout_s):
            self.logger.warning(f"流式播放排空超时（>{timeout_s:.1f}s），强制中止子进程播放")
            self._send_command(("abort",))
            self._session_finished.wait(timeout=1.0)
        self._teardown_local_session()

    # -----全量播放（play_audio 对应路径）-----

    async def play_audio(
        self,
        audio_array: np.ndarray,
        samplerate: Optional[int] = None,
        device_index: Optional[int] = None,
        utterance_id: str = "",
    ) -> None:
        """播放一段完整音频（子进程 ``sounddevice.play`` 非阻塞执行）。

        分接按播放节奏逐片递入（与旧实现同型：整段一次递入会让口型直接跳
        到句尾）；主进程的逐片节奏只影响分接，不影响子进程的声卡播放本身。

        已知限制：分接时点漂移。逐片节奏是主进程事件循环的固定拍子
        （``piece_s``），与子进程声卡的真实出声游标不严格对齐——漂移源是
        ``play`` 的起播延迟与事件循环拥堵把 sleep 拉长。分接侧检出的静音
        时长按样本帧计数，不受漂移影响；漂移落在事件时刻上（字幕跟随的
        出声锚与进度钟口径）。真对齐需要子进程对全量播放回传已播数据，
        属播放子进程协议改动；本路径现只有全量引擎走（edge/omni_tts/
        voicebox，流式引擎走 start_prepared_stream 不经过此处），登记不
        处理。
        """
        if not self._ensure_child():
            raise RuntimeError("音频播放子进程不可用")
        if samplerate is None:
            samplerate = self.sample_rate
        if device_index is None:
            device_index = self.output_device_index

        arr = np.asarray(audio_array)
        self._sink_start(utterance_id)
        piece_s = 0.05
        try:
            try:
                self._request(("play_full", arr.tobytes(), int(samplerate), device_index))
            except RuntimeError as e:
                raise RuntimeError(f"音频播放失败: {e}") from e

            piece_samples = max(1, int(piece_s * samplerate))
            for start in range(0, len(arr), piece_samples):
                self._sink_feed_piece(arr[start : start + piece_samples], samplerate)
                await asyncio.sleep(piece_s)
            await asyncio.sleep(0.3)
            self._send_command(("play_stop",))
            self.logger.debug("音频播放完成")
        except asyncio.CancelledError:
            self._send_command(("play_stop",))
            self._sink_stop()
            raise
        except Exception:
            self._send_command(("play_stop",))
            self._sink_stop()
            raise
        self._sink_stop()

    def _sink_feed_piece(self, piece: np.ndarray, samplerate: int) -> None:
        if self._sink is None:
            return
        try:
            self._sink.feed(piece, samplerate)
        except Exception as e:
            self.logger.warning(f"音频分接 feed 异常（已忽略）: {e}")

    def stop_audio(self) -> None:
        """停止子进程的全量播放。"""
        self._send_command(("play_stop",))

    # -----状态属性与巡检（读子进程上报缓存）-----

    @property
    def is_stream_started(self) -> bool:
        """当前流式播放会话的子进程声卡流是否已开播"""
        with self._state_lock:
            return self._stream_started

    @property
    def is_stream_draining(self) -> bool:
        """当前会话是否已收到上游结束信号、处于排空收尾期"""
        with self._state_lock:
            return self._active_handle is not None and self._eos_sent

    @property
    def buffered_frames(self) -> int:
        """子进程播放缓冲中待播帧数（最近一次上报值）"""
        with self._state_lock:
            return self._cached_buffered_frames

    @property
    def stream_underrun_stats(self) -> UnderrunStats:
        """最近一次子进程上报的欠载与播放统计"""
        with self._state_lock:
            return self._last_stats

    @property
    def driver_statuses(self) -> List[str]:
        """最近一次结算回传的底层驱动状态文本列表"""
        with self._state_lock:
            return list(self._last_driver_statuses)

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        return time.monotonic()

    def _start_playback_session(self) -> None:
        with self._state_lock:
            self._playback_session_active = True
            self._playback_begun = False
            self._stall_alerted = False
            self._last_block_monotonic = self._now()
        if not self.stall_watchdog_enabled:
            return
        self._stall_stop_event.clear()
        self._stall_watchdog = threading.Thread(target=self._watchdog_loop, name="audio-stall-watchdog", daemon=True)
        self._stall_watchdog.start()

    def _stop_playback_session(self) -> None:
        with self._state_lock:
            self._playback_session_active = False
            self._playback_begun = False
        self._stall_stop_event.set()
        watchdog = self._stall_watchdog
        self._stall_watchdog = None
        if watchdog is not None and watchdog is not threading.current_thread():
            watchdog.join(timeout=1.0)

    def _watchdog_loop(self) -> None:
        """后台巡检：定时判定播放会话是否断流或发生真实欠载。"""
        while not self._stall_stop_event.wait(_STATUS_INTERVAL_S):
            try:
                self.check_playback_stall()
                self.check_playback_underrun()
            except Exception as e:  # noqa: BLE001 - 巡检线程不得因单次异常退出
                self.logger.error(f"播放监控巡检异常: {e}")

    def check_playback_stall(self) -> bool:
        """检测播放中断流：子进程已开播、未到句尾且缓冲余量扣除后仍超阈值无新块即告警。"""
        with self._state_lock:
            if (
                not self._playback_session_active
                or not self._playback_begun
                or self._last_block_monotonic is None
                or self._active_handle is None
                or self._eos_sent
                or self._stall_alerted
            ):
                return False
            last_block = self._last_block_monotonic
            buffered_frames = self._cached_buffered_frames
            buffered_age_s = self._now() - self._cached_buffered_at

        # 缓冲余量按上报时刻值折算（上报间隔内被子进程消耗掉的部分扣回）
        buffered_s = max(0.0, buffered_frames / max(1, self.sample_rate) - buffered_age_s)
        idle_sec = (self._now() - last_block) - buffered_s
        if idle_sec * 1000 < self.stall_threshold_ms:
            return False

        with self._state_lock:
            if self._stall_alerted or not self._playback_session_active:
                return False
            self._stall_alerted = True
            utterance_id = self._session_utterance_id
        self.logger.warning(
            f"播放中断流：utterance_id={utterance_id or '-'}，"
            f"正在播放但已 {idle_sec:.1f}s 未收到新音频块（TTS 上游供给中断）"
        )
        return True

    def check_playback_underrun(self) -> bool:
        """检查子进程是否新增真实欠载（句中读空缓冲补零静音）。"""
        with self._state_lock:
            if not self._playback_session_active:
                return False
            stats = self._last_stats
            if stats.events <= self._underrun_reported_events:
                return False
            self._underrun_reported_events = stats.events
            utterance_id = self._session_utterance_id
        self.logger.warning(
            f"声卡播放欠载（播放子进程侧）：utterance_id={utterance_id or '-'}，"
            f"累计 {stats.events} 次（已补静音 {stats.duration_ms}ms，等待上游补块）"
        )
        return True


def build_process_player(
    playback: StreamingPlaybackParams,
    *,
    sample_rate: int,
    channels: int,
    dtype: type,
    sink: Optional[Any] = None,
    prebuffer_seconds: Optional[float] = None,
) -> ProcessAudioDeviceManager:
    """按 playback 配置段装配进程播放器（播放配置 → 构造参数的唯一映射点）。

    各 TTS 后端持有自己的播放形状（采样率/声道/样本类型/分接）与配置里的
    ``playback`` 子段，一并递入本函数构造 :class:`ProcessAudioDeviceManager`。
    播放配置到构造参数的映射收在这里：加播放参数只改本函数，新后端调本函数
    即自动继承全部播放配置。

    - ``sentence_gap_min_buffer_ms``：句间缓冲节流下限随配置生效（0=关闭）——
      长句播到中后段吃穿缓冲时，子进程在句间隙延长停顿等合成追上，
      不在句中插碎静音
    - ``prebuffer_seconds``：起播预缓冲秒数的覆盖口，None 用播放器构造默认。
      openai_tts 的起播时机由 StreamingPlaybackController 决定，传 0.0 让
      播放器收到首批 PCM 即开播

    Args:
        playback: 流式播放配置段（``StreamingPlaybackParams`` 实例），由后端
            从自己的 typed 配置递入，本函数不读全局配置。
        sample_rate: 播放采样率。
        channels: 声道数。
        dtype: PCM 样本类型（np.int16 / np.float32 等）。
        sink: 可选音频分接接收方（``AudioSink`` 协议形状）。
        prebuffer_seconds: 起播预缓冲秒数覆盖；None 用播放器构造默认。

    Returns:
        装配好的 ``ProcessAudioDeviceManager`` 实例。
    """
    # 函数内 import（测试可 mock 性 + 循环 import 规避）：构造点经包级名字取类，
    # 测试 patch ``src.modules.audio.ProcessAudioDeviceManager`` 才能拦截装配；
    # 本模块由包 __init__ 导入，顶部反向 import 会在包初始化期形成循环
    from src.modules.audio import ProcessAudioDeviceManager

    kwargs: Dict[str, Any] = {
        "sample_rate": sample_rate,
        "channels": channels,
        "dtype": dtype,
        "sink": sink,
        "sentence_gap_min_buffer_ms": int(playback.sentence_gap_min_buffer_ms),
    }
    if prebuffer_seconds is not None:
        kwargs["prebuffer_seconds"] = prebuffer_seconds
    return ProcessAudioDeviceManager(**kwargs)


__all__ = ["ProcessAudioDeviceManager", "build_process_player"]
