"""形象动作工具：目录、有意的动作、平台片段、保持表情、未知名字随结果返回目录、工具组说明"""

from __future__ import annotations

import random
from typing import Any, List

import pytest

from src.modules.avatar.act_tool import GUIDE, AvatarActProvider, register_avatar_act_tools
from src.modules.avatar.tracking import TrackingConfig, TrackingRuntime
from src.modules.avatar.tracking.channels import GAZE_X, HEAD_PITCH, HEAD_YAW, eye_openness
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from tests.helpers import FakeClock


def _runtime(clock: FakeClock) -> TrackingRuntime:
    config = TrackingConfig(blink_enabled=False, gaze_enabled=False, head_wander_enabled=False, mood_enabled=False)
    return TrackingRuntime(config, clock=clock.now_ms, rng=random.Random(0), run_loop=False)


async def _call(provider: AvatarActProvider, tool: str, **arguments: Any):
    return await provider.invoke(ToolInvocation(tool_name=tool, arguments=arguments, source="test"))


async def _frames(runtime: TrackingRuntime, clock: FakeClock, ms: int) -> List[dict]:
    frames = []
    for _ in range(ms // 33):
        clock.tick(33)
        frames.append(await runtime.tick_once())
    return frames


def test_tools_are_platform_free_and_visible_to_streamer(fake_clock: FakeClock) -> None:
    registry = ToolRegistry()
    registry.register_provider(AvatarActProvider(_runtime(fake_clock)))
    names = {spec.full_name for spec in registry.list_tools(for_agent="streamer")}
    assert names == {"avatar_list_actions", "avatar_act"}
    assert dict(registry.guides(for_agent="streamer"))["avatar"] == GUIDE


async def test_catalog_lists_gestures_hold_and_platform_clips(fake_clock: FakeClock) -> None:
    runtime = _runtime(fake_clock)
    triggered: List[str] = []

    async def trigger(name: str) -> bool:
        triggered.append(name)
        return True

    runtime.register_clips("vts", lambda: ["挥手动画"], trigger)
    provider = AvatarActProvider(runtime)
    catalog = (await _call(provider, "avatar_list_actions")).structured_content["actions"]
    kinds = {entry["name"]: entry["kind"] for entry in catalog}
    assert kinds["点头"] == "动作" and kinds["保持表情"] == "表情" and kinds["挥手动画"] == "vts 片段"

    assert (await _call(provider, "avatar_act", action="挥手动画")).success is True
    assert triggered == ["挥手动画"]


@pytest.mark.parametrize(("action", "channel", "threshold"), [("点头", HEAD_PITCH, -4.0), ("摇头", HEAD_YAW, -3.0)])
async def test_gestures_move_the_head(fake_clock: FakeClock, action: str, channel: str, threshold: float) -> None:
    runtime = _runtime(fake_clock)
    await runtime.tick_once()
    assert (await _call(AvatarActProvider(runtime), "avatar_act", action=action)).success is True
    assert min(frame[channel] for frame in await _frames(runtime, fake_clock, 1200)) < threshold


async def test_wink_closes_only_one_eye(fake_clock: FakeClock) -> None:
    runtime = _runtime(fake_clock)
    await runtime.tick_once()
    assert (await _call(AvatarActProvider(runtime), "avatar_act", action="眨一只眼")).success is True
    frames = await _frames(runtime, fake_clock, 900)
    assert min(eye_openness(frame, "Left") for frame in frames) < 0.1  # 一只眼闭上
    assert min(eye_openness(frame, "Right") for frame in frames) == pytest.approx(1.0)  # 另一只照常睁着
    assert eye_openness(frames[-1], "Left") > 0.9  # 眨完睁回来


async def test_look_at_chat_and_hold_expression(fake_clock: FakeClock) -> None:
    runtime = _runtime(fake_clock)
    provider = AvatarActProvider(runtime)
    await _call(provider, "avatar_act", action="看弹幕")
    assert (await _frames(runtime, fake_clock, 600))[-1][GAZE_X] == pytest.approx(0.45)

    held = await _call(provider, "avatar_act", action="保持表情", emotion="angry", seconds=20)
    assert held.success is True and runtime.current_emotion() == "angry"
    fake_clock.tick(200)
    # 主播紧接着再点同族的另一情绪：必须立刻切换，不能被最短停留或延长吞掉
    switched = await _call(provider, "avatar_act", action="保持表情", emotion="disgusted", seconds=20)
    assert switched.success is True and runtime.current_emotion() == "disgusted"
    fake_clock.tick(19_000)
    assert runtime.current_emotion() == "disgusted"  # 演"假装嫌弃一会儿"：保持到给定秒数
    fake_clock.tick(2_000)
    assert runtime.current_emotion() == "neutral"
    assert (await _call(provider, "avatar_act", action="保持表情", emotion="不存在")).success is False


async def test_unknown_action_returns_catalog(fake_clock: FakeClock) -> None:
    result = await _call(AvatarActProvider(_runtime(fake_clock)), "avatar_act", action="后空翻")
    assert result.success is False and "点头" in result.structured_content["available_actions"]


async def test_act_schema_description_lists_current_catalog(fake_clock: FakeClock) -> None:
    runtime = _runtime(fake_clock)
    runtime.register_clips("vts", lambda: ["挥手动画"], lambda name: _unreachable(name))
    provider = AvatarActProvider(runtime)
    spec = next(s for s in provider.list_tools() if s.full_name == "avatar_act")
    description = spec.parameters_schema["properties"]["action"]["description"]
    # 当前目录里的动作名全部出现在说明里（含平台登记片段），模型无需先猜错再改
    assert "点头" in description and "眨一只眼" in description and "看弹幕" in description
    assert "保持表情" in description and "挥手动画" in description

    # 目录变化时描述跟着变：说明里没有写死的旧清单
    runtime.unregister_clips("vts")
    new_description = next(s for s in provider.list_tools() if s.full_name == "avatar_act").parameters_schema[
        "properties"
    ]["action"]["description"]
    assert "挥手动画" not in new_description and "点头" in new_description


async def test_clip_custom_descriptions_surface_in_catalog_and_tool_schema(fake_clock: FakeClock) -> None:
    runtime = _runtime(fake_clock)
    runtime.register_clips(
        "vts",
        lambda: ["变身彩蛋", "普通热键"],
        lambda name: _unreachable(name),
        descriptions=lambda: {"变身彩蛋": "少见整活彩蛋，玩梗时偶尔用"},
    )
    provider = AvatarActProvider(runtime)
    catalog = (await _call(provider, "avatar_list_actions")).structured_content["actions"]
    desc_by_name = {entry["name"]: entry["description"] for entry in catalog}
    assert desc_by_name["变身彩蛋"] == "少见整活彩蛋，玩梗时偶尔用"
    assert desc_by_name["普通热键"] == "模型作者做好的动作"

    schema_desc = next(s for s in provider.list_tools() if s.full_name == "avatar_act").parameters_schema["properties"][
        "action"
    ]["description"]
    assert "变身彩蛋（少见整活彩蛋，玩梗时偶尔用）" in schema_desc
    assert "普通热键（" not in schema_desc


async def test_register_avatar_act_tools_refreshes_registry_on_catalog_change(fake_clock: FakeClock) -> None:
    runtime = _runtime(fake_clock)
    registry = ToolRegistry()
    # 先装配形象工具、后挂入平台片段（复现主程序启动顺序）
    register_avatar_act_tools(registry, runtime)

    def act_desc() -> str:
        spec = next(s for s in registry.list_tools(for_agent="streamer") if s.full_name == "avatar_act")
        return str(spec.parameters_schema["properties"]["action"]["description"])

    assert "变身彩蛋" not in act_desc()

    clips = ["变身彩蛋"]
    descs = {"变身彩蛋": "少见整活彩蛋"}
    runtime.register_clips(
        "vts", lambda: list(clips), lambda name: _unreachable(name), descriptions=lambda: dict(descs)
    )
    assert "变身彩蛋（少见整活彩蛋）" in act_desc()

    # 平台内部片段变动后显式通知：工具注册表中的参数说明立即同步
    clips[:] = ["新彩蛋"]
    descs.clear()
    descs["新彩蛋"] = "切模型后可用"
    runtime.notify_catalog_changed()
    updated = act_desc()
    assert "新彩蛋（切模型后可用）" in updated and "变身彩蛋" not in updated

    runtime.unregister_clips("vts")
    after_remove = act_desc()
    assert "新彩蛋" not in after_remove and "点头" in after_remove


def _unreachable(name: str) -> bool:
    raise AssertionError("测试不应触发动作片段")
