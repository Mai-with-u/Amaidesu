"""ConsoleInputCollector 的命令解析与非交互 stdin 拒绝启动测试。

覆盖目标（改前覆盖率 68%）：help / gift / sc / guard 命令的参数缺省与校验、
未知斜杠命令按观众弹幕透传、空命令、非交互 stdin 的启动拒绝、cleanup。
真实 stdin 读取循环依赖交互终端，不在测试范围。
"""

from __future__ import annotations

import sys

import pytest

from src.modules.collectors.console.console_input_collector import ConsoleInputCollector


def make_collector() -> ConsoleInputCollector:
    return ConsoleInputCollector(config={})


# ---------------- 命令解析 ----------------


async def test_help_command_prints_and_yields_nothing(capsys: pytest.CaptureFixture) -> None:
    result = await make_collector()._handle_command("/help")
    assert result is None
    assert "可用" in capsys.readouterr().out


async def test_slash_only_command_yields_nothing() -> None:
    assert await make_collector()._handle_command("/") is None


async def test_gift_command_with_all_args() -> None:
    payload = await make_collector()._handle_command("/gift 小明 辣条 5")
    assert payload is not None
    assert payload.message_type == "gift"
    assert payload.user.name == "小明"
    assert payload.gift is not None
    assert payload.gift.name == "辣条"
    assert payload.gift.count == 5


async def test_gift_command_defaults() -> None:
    payload = await make_collector()._handle_command("/gift")
    assert payload is not None
    assert payload.user.name == "测试用户"
    assert payload.gift is not None
    assert payload.gift.name == "辣条"
    assert payload.gift.count == 1


async def test_gift_command_zero_count_is_rejected(capsys: pytest.CaptureFixture) -> None:
    assert await make_collector()._handle_command("/gift 小明 辣条 0") is None
    assert "大于0" in capsys.readouterr().out


async def test_gift_command_non_numeric_count_falls_back_to_one() -> None:
    payload = await make_collector()._handle_command("/gift 小明 辣条 abc")
    assert payload is not None and payload.gift is not None and payload.gift.count == 1


async def test_sc_command_joins_content_args() -> None:
    payload = await make_collector()._handle_command("/sc 阿强 这条 SC 真棒")
    assert payload is not None
    assert payload.message_type == "super_chat"
    assert payload.user.name == "阿强"
    assert payload.content == "这条 SC 真棒"


async def test_sc_command_defaults() -> None:
    payload = await make_collector()._handle_command("/sc")
    assert payload is not None
    assert payload.user.name == "SC大佬"
    assert payload.content  # 有缺省文案


async def test_guard_command_maps_valid_level_name() -> None:
    payload = await make_collector()._handle_command("/guard 阿珍 提督")
    assert payload is not None
    assert payload.message_type == "guard"
    assert payload.user.name == "阿珍"
    assert payload.guard is not None
    assert payload.guard.guard_level == 2
    assert payload.content == "阿珍 开通了提督"


async def test_guard_command_invalid_level_name_is_rejected(capsys: pytest.CaptureFixture) -> None:
    assert await make_collector()._handle_command("/guard 阿珍 皇帝") is None
    assert "等级" in capsys.readouterr().out


async def test_unknown_slash_command_passes_through_as_danmaku() -> None:
    payload = await make_collector()._handle_command("/切歌")
    assert payload is not None
    assert payload.message_type == "danmaku"
    assert payload.content == "/切歌"


# ---------------- 生命周期 ----------------


async def test_start_rejects_non_interactive_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """非交互 stdin：采集器拒绝启动（防管道残留文本被当观众弹幕）。"""

    class _PipeStdin:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", _PipeStdin())
    collector = make_collector()
    with pytest.raises(RuntimeError, match="交互终端"):
        await collector.start()
    assert collector._state.value == "errored"


def test_stdin_interactive_false_for_broken_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """stdin 挂掉（isatty 抛 ValueError）：按非交互处理。"""

    class _BrokenStdin:
        def isatty(self) -> bool:
            raise ValueError("已关闭")

    monkeypatch.setattr(sys, "stdin", _BrokenStdin())
    from src.modules.collectors.console import console_input_collector as console_mod

    assert console_mod._stdin_interactive() is False


async def test_cleanup_stops_collector() -> None:
    collector = make_collector()
    await collector.cleanup()
    assert collector._state.value == "stopped"


def test_default_identity_from_config_defaults() -> None:
    collector = make_collector()
    assert collector.user_id == "console_user"
    assert collector.user_nickname == "控制台"
