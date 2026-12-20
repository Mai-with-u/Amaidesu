"""SubtitleGuiService 的队列分发、生命周期与窗口动作测试（不启动真实 Tk 线程）。

覆盖目标（改前覆盖率 39%）：push/clear 的入队与空值拒绝、start/stop 的状态
收束、_check_queue 的文本/清空哨兵分发、自动隐藏巡检、右键菜单背后的窗口动作
（最小化/显示/置顶切换/透明度轮换/测试消息/清空）、窗口关闭请求。
GUI 线程主循环（真实 CustomTkinter 窗口）不在范围。
"""

from __future__ import annotations

from typing import Any, List

from src.modules.subtitle.backends.tk_gui_service import SubtitleGuiService
from tests.modules.subtitle.test_tk_gui_service_window import CONFIG as _BASE_CONFIG
from tests.modules.subtitle.test_tk_gui_service_window import FakeCtkRoot

CONFIG = dict(_BASE_CONFIG)


class ActionRoot(FakeCtkRoot):
    """带窗口动作记录的 Root 桩：attributes / withdraw / deiconify / iconify。"""

    def __init__(self, width: int = 800, height: int = 100, x: int = 624, y: int = 1080) -> None:
        super().__init__(width, height, x, y, 1.0)
        self._attrs: dict = {"-topmost": False, "-alpha": 1.0}
        self.withdraw_calls = 0
        self.deiconify_calls = 0
        self.after_calls: List[tuple] = []

    def attributes(self, key: str, value: Any = None) -> Any:
        if value is None:
            return self._attrs.get(key)
        self._attrs[key] = value
        return None

    def withdraw(self) -> None:
        self.withdraw_calls += 1

    def deiconify(self) -> None:
        self.deiconify_calls += 1

    def iconify(self) -> None:
        return None

    def after(self, delay: int, callback: Any) -> tuple:
        self.after_calls.append((delay, callback))
        return (delay, callback)

    def update(self) -> None:
        return None


class FakeOutlineLabel:
    """OutlineLabel 桩：记录 configure_text 与 display_text，高度按行数给。"""

    def __init__(self) -> None:
        self.display_text = ""
        self.configured: List[str] = []
        self.canvas = types_stub_canvas()

    def required_height(self) -> int:
        return 60 if self.display_text else 0

    def configure_text(self, text: str) -> None:
        self.configured.append(text)
        self.display_text = text

    def _draw_text(self) -> None:
        return None

    def _canvas_height_need(self, required_height_px: int) -> int:
        return required_height_px - 10


def types_stub_canvas() -> Any:
    class _Canvas:
        def winfo_height(self) -> int:
            return 50

    return _Canvas()


def make_service(**cfg: Any) -> SubtitleGuiService:
    svc = SubtitleGuiService(config={**CONFIG, **cfg})
    svc.root = ActionRoot()
    svc.text_label = FakeOutlineLabel()
    # 摆位基线经生产入口建立：按窗口桩的实测几何记默认高度、目标宽与底边锚点
    svc._measure_default_window_height()
    return svc


# ---------------- 队列入口 ----------------


def test_push_subtitle_enqueues_text() -> None:
    svc = make_service()
    svc.push_subtitle("你好")
    assert svc.text_queue.qsize() == 1


def test_push_subtitle_rejects_empty_text() -> None:
    svc = make_service()
    svc.push_subtitle("")
    assert svc.text_queue.empty()


def test_push_and_clear_noop_when_disabled() -> None:
    # 禁用态下队列从未创建（生产禁用路径同样如此），入口直接返回即为守的行为
    svc = SubtitleGuiService(config={**CONFIG}, enabled=False)
    assert svc.enabled is False
    svc.push_subtitle("你好")
    svc.clear_subtitle()
    assert not hasattr(svc, "text_queue")


def test_clear_subtitle_enqueues_none_sentinel() -> None:
    svc = make_service()
    svc.clear_subtitle()
    assert svc.text_queue.get_nowait() is None


# ---------------- 生命周期 ----------------

# 说明：start() 被全局 conftest 的守护替换为直接失败（防测试误开真实 Tk 窗口），
# 故 start() 的分支不在本文件覆盖。


def test_stop_without_thread_resets_started_flag() -> None:
    svc = make_service()
    svc.stop()
    assert svc._started is False  # noqa: SLF001 - 启停标志无公有观察点
    assert svc._gui_running is False  # noqa: SLF001 - GUI 活动标志无公有观察点


# ---------------- 队列消费与显示 ----------------


def test_check_queue_dispatches_text_and_clear_sentinel() -> None:
    svc = make_service()
    svc.push_subtitle("第一条")
    svc.clear_subtitle()
    svc.push_subtitle("第二条")

    svc._check_queue()

    # 清空哨兵走 configure_text；文本更新直接写 display_text 并按内容高度绘制
    assert svc.text_label.configured == [""]
    assert svc.text_label.display_text == "第二条"
    assert svc.text_queue.empty()


def test_check_queue_noop_when_gui_stopped() -> None:
    svc = make_service()
    svc.stop()  # 公有停机入口：置 _gui_running = False
    svc.push_subtitle("你好")
    svc._check_queue()
    assert svc.text_label.configured == []
    assert not svc.text_queue.empty()  # 停止后不再消费


def test_update_display_shows_hidden_window_and_refreshes_timer() -> None:
    svc = make_service(always_show_window=False)
    svc.is_visible = False
    old_ts = svc.last_voice_time_ms - 10_000
    svc.last_voice_time_ms = old_ts

    svc._update_subtitle_display("新字幕")

    assert svc.is_visible is True
    assert svc.last_voice_time_ms != old_ts


def test_update_display_empty_text_hides_when_auto_hide_on() -> None:
    svc = make_service(always_show_window=False, auto_hide=True)
    svc.is_visible = True

    svc._update_subtitle_display("")

    assert svc.is_visible is False


# ---------------- 窗口动作 ----------------


def test_minimize_window_in_obs_friendly_mode_hides_instead_of_iconify() -> None:
    svc = make_service(obs_friendly_mode=True, always_show_window=True)
    svc.is_visible = True

    svc._minimize_window()

    assert svc.is_visible is False


def test_minimize_window_without_obs_mode_keeps_visible_flag() -> None:
    svc = make_service(obs_friendly_mode=False, always_show_window=True)
    svc.is_visible = True
    svc._minimize_window()  # 真实窗口桩无 iconify；不抛即通过，is_visible 不变
    assert svc.is_visible is True


def test_show_window_restores_visibility() -> None:
    svc = make_service()
    svc.is_visible = False
    svc._show_window()
    assert svc.is_visible is True


def test_toggle_topmost_flips_flag() -> None:
    svc = make_service(always_on_top=False)
    svc._toggle_topmost()
    assert svc.always_on_top is True


def test_adjust_opacity_cycles_through_known_values() -> None:
    svc = make_service()
    svc.root.attributes("-alpha", 0.8)  # type: ignore[union-attr]
    svc._adjust_opacity()
    assert svc.root.attributes("-alpha") == 0.6  # type: ignore[union-attr]


def test_adjust_opacity_unknown_current_falls_back_to_first() -> None:
    svc = make_service()
    svc.root.attributes("-alpha", 0.5)  # type: ignore[union-attr]
    svc._adjust_opacity()
    assert svc.root.attributes("-alpha") == 1.0  # type: ignore[union-attr]


def test_show_test_message_updates_display() -> None:
    svc = make_service(always_show_window=True)
    svc._show_test_message()
    assert svc.text_label.display_text == "OBS 测试消息 - 窗口可见性检查"


def test_clear_content_uses_waiting_text_when_configured() -> None:
    svc = make_service(always_show_window=True, show_waiting_text=True)
    svc.text_label.display_text = "旧字幕"
    svc._clear_content()
    assert svc.text_label.configured == ["等待语音/弹幕输入..."]


def test_clear_content_blanks_when_waiting_text_disabled() -> None:
    svc = make_service(always_show_window=True, show_waiting_text=False)
    svc.text_label.display_text = "旧字幕"
    svc._clear_content()
    assert svc.text_label.configured == [""]


# ---------------- 自动隐藏巡检 ----------------


def test_check_auto_hide_hides_when_timeout_elapsed() -> None:
    svc = make_service(obs_friendly_mode=False, always_show_window=False, auto_hide=True, fade_delay_ms=100)
    svc.is_visible = True
    svc.last_voice_time_ms = 0  # 远超 fade_delay

    svc._check_auto_hide()

    assert svc.is_visible is False
    assert svc.text_label.configured == [""]


def test_check_auto_hide_keeps_window_within_fresh_timeout() -> None:
    from src.modules.utils.time_utils import now_ms

    svc = make_service(obs_friendly_mode=False, always_show_window=False, auto_hide=True, fade_delay_ms=300_000)
    svc.is_visible = True
    svc.last_voice_time_ms = now_ms()

    svc._check_auto_hide()

    assert svc.is_visible is True


def test_check_auto_hide_noop_when_gui_stopped() -> None:
    svc = make_service()
    svc.stop()  # 公有停机入口：置 _gui_running = False
    svc._check_auto_hide()  # 直接返回，不抛
    assert svc.is_visible is False


# ---------------- 关闭请求 ----------------


def test_on_closing_destroys_root_and_stops_loop() -> None:
    svc = make_service()
    root = svc.root
    svc._on_closing()
    assert svc._gui_running is False  # noqa: SLF001 - GUI 活动标志无公有观察点
    assert svc.root is None
    assert root is not None


# ---------------- 启停后队列再入（回归性确认） ----------------


def test_push_after_stop_queues_but_loop_exited() -> None:
    svc = make_service()
    svc.stop()
    svc.push_subtitle("停后再推")
    assert svc.text_queue.qsize() == 1
    assert svc._gui_running is False  # noqa: SLF001 - GUI 活动标志无公有观察点
