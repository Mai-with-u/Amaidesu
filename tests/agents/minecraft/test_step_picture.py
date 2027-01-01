"""行动步画面测试：每个行动步推理请求前自动拍一张当前视角挂进易逝图。

覆盖：挂载成功后请求尾部带图与尾注、自动帧不占看画面额度、连败达上限后停拍与成功清零
（上限 0 为逃生门）、拍不成时重挂最近拍成帧、无最近帧时安静跳过不打断循环、换场/新任务
复位连败计数、开关关闭与模型非视觉时不调 Mod、画面超过配置最宽像素时缩到上限宽。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from src.agents.minecraft.config import MinecraftPictureConfig, MinecraftStepPictureConfig
from src.agents.minecraft.picture import StepPictureBudget
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.llm.payload import Response
from src.modules.vision.image_store import VisionImageStore
from tests.agents.minecraft_v1_fakes import (
    PICTURE_BASE64,
    FakeMaicraft,
    ScriptLlm,
    _call,
    _resp,
    _reports,
    _wait_until,
    make_minecraft_agent,
    make_picture_data_url,
    offline_config,
)

# 图位与尺寸断言助手沿用看画面主题测试的同一份（替身单点收敛，不复制）；图库夹具在 tests/agents/conftest.py
from tests.agents.test_minecraft_picture import _image_refs, _picture_size_of


def _deliver_script() -> Any:
    """剧本：第一行动步直接交付——该步请求尾部应挂着行动步画面。"""

    def script(messages: List[Dict[str, Any]]) -> Response:
        del messages
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过了，都在"})])

    return script


def _mod_pictures(server: FakeMaicraft) -> int:
    """Mod 替身收到的 observe(picture) 调用数（含拍失败的）。"""
    return sum(1 for arguments in server.calls_to("observe") if arguments.get("what") == "picture")


def _tail_parts(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """最后一次请求最后一条消息的内容块；不是列表（纯文本）就返回空表。"""
    content = messages[-1].get("content")
    if not isinstance(content, list):
        return []
    return [part for part in content if isinstance(part, dict)]


def _config_without_step_picture() -> Any:
    """行动步画面关闭的配置：测模型主动看画面路径的既有用例用。"""
    return offline_config(events_wait_ms=1000).model_copy(
        update={"step_picture": MinecraftStepPictureConfig(enabled=False)}
    )


async def test_step_picture_attached_to_next_request_tail(image_store: VisionImageStore) -> None:
    """行动步画面默认开启：行动步请求尾部是一条 user 消息，含说明、尾注与入库换来的图句柄。"""
    server = FakeMaicraft()
    llm = ScriptLlm(_deliver_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm)

    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-1")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    assert _mod_pictures(server) == 1, "行动步请求前恰好拍了一张"
    parts = _tail_parts(llm.seen[0])
    assert llm.seen[0][-1]["role"] == "user"
    texts = [part.get("text", "") for part in parts if part.get("type") == "text"]
    refs = [part["ref"] for part in parts if part.get("type") == "image_ref"]
    assert len(refs) == 1
    assert image_store.get(refs[0]) == f"data:image/jpeg;base64,{PICTURE_BASE64}"
    assert any("行动步" in text for text in texts), "尾注文字说明这是宿主每个行动步自动拍的画面"
    assert any('"summary"' in text for text in texts), "尾注带着 Mod 原样回复的 JSON 文本（模型已有读法）"
    assert PICTURE_BASE64 not in json.dumps(llm.seen[0], ensure_ascii=False), "图本体不进历史，走句柄"
    await agent.stop()


async def test_step_picture_does_not_consume_picture_budget(image_store: VisionImageStore) -> None:
    """自动帧不占看画面额度：模型把额度用光后，行动步画面照常挂图、模型再看被拦下。"""
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={"picture": MinecraftPictureConfig(max_per_task=1, min_interval_ms=0)}
    )

    def script(messages: List[Dict[str, Any]]) -> Response:
        tool_receipts = [message for message in messages if message.get("role") == "tool"]
        if len(tool_receipts) == 0:
            return _resp("先主动看一眼画面", [_call("maicraft_observe", {"what": "picture"}, "p1")])
        if len(tool_receipts) == 1:
            return _resp("再看一眼", [_call("maicraft_observe", {"what": "picture"}, "p2")])
        return _resp("额度没了，直接交付", [_call("minecraft_report", {"kind": "delivery", "content": "看过了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config)

    agent.receive_delegation(instruction="看看盖好的房子", task_id="d-sp-2")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    # 模型主动看画面的第一次放行（额度 1 次全给它自己），第二次被拦且不再调 Mod；
    # 期间每个行动步的自动帧照常拍（步数 3：主动看、看回执+交付、无）
    receipts = json.dumps(
        [message for request in llm.seen for message in request if message.get("role") == "tool"],
        ensure_ascii=False,
    )
    assert "picture_limit" in receipts, "模型第二次主动看画面被额度拦下"
    assert "已经看了 1 次画面" in receipts, "拦下时额度只被模型自己的那次占着"
    # 每个行动步请求尾部都挂着自动帧（额度耗尽不影响）
    for request in llm.seen:
        assert _image_refs(request[-1]), "行动步画面不受看画面额度影响，每步都挂"
    await agent.stop()


async def test_step_picture_frame_is_shrunk_to_configured_max_width(image_store: VisionImageStore) -> None:
    """画面超过配置最宽像素时，挂进请求尾部的自动帧缩到了上限宽；重挂的最近帧不再缩一次。"""
    server = FakeMaicraft()
    server.picture_image = make_picture_data_url(width=640, height=360).partition(",")[2]
    config = offline_config(events_wait_ms=1000).model_copy(update={"picture": MinecraftPictureConfig(max_width=480)})
    first_step_done = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        del messages
        if not first_step_done[0]:
            first_step_done[0] = True
            return _resp("先看看现场")
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config)

    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-7")
    await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

    refs = _image_refs(llm.seen[0][-1])
    assert len(refs) == 1
    assert _picture_size_of(image_store.get(refs[0])) == (480, 270), "拍成的宽图缩到配置的最宽像素"

    # 第二步 Mod 限频拍不成：重挂最近拍成的一帧（第一步已缩过），尺寸仍是缩后的
    server.picture_error = "相机忙"
    agent.receive_prompt(content="再看一眼", source="测试")
    await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

    refs = _image_refs(llm.seen[1][-1])
    assert len(refs) == 1
    assert _picture_size_of(image_store.get(refs[0])) == (480, 270)
    await agent.stop()


async def test_failed_shot_reattaches_last_good_frame_with_stale_note(image_store: VisionImageStore) -> None:
    """拍不成时重挂最近拍成的一张，尾注注明内容可能已过时。"""
    server = FakeMaicraft()
    first_step_done = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        del messages
        if not first_step_done[0]:
            first_step_done[0] = True
            return _resp("先看看现场")
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm)

    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-3")
    await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

    parts = _tail_parts(llm.seen[0])
    fresh_refs = [part["ref"] for part in parts if part.get("type") == "image_ref"]
    assert len(fresh_refs) == 1, "第一步拍成并挂载"

    # 第二步前 Mod 限频拍不成：重挂最近拍成的那张，注明过时
    server.picture_error = "相机忙"
    agent.receive_prompt(content="再看一眼", source="测试")
    await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

    parts = _tail_parts(llm.seen[1])
    refs = [part["ref"] for part in parts if part.get("type") == "image_ref"]
    texts = [part.get("text", "") for part in parts if part.get("type") == "text"]
    assert len(refs) == 1 and "这次没能重拍" in " ".join(texts) and "可能已过时" in " ".join(texts)
    assert image_store.get(refs[0]) == f"data:image/jpeg;base64,{PICTURE_BASE64}"
    await agent.stop()


async def test_failed_shot_without_last_frame_skips_and_loop_continues(image_store: VisionImageStore) -> None:
    """从没拍成过且这次也拍不成：本步不附图、不抛异常，行动循环照常走完。"""
    server = FakeMaicraft()
    server.picture_error = "相机忙"
    llm = ScriptLlm(_deliver_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm)

    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-4")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    assert _mod_pictures(server) >= 1, "拍之前确实调了 Mod"
    for request in llm.seen:
        assert not _image_refs(request[-1]), "没有可挂的图，本步不附图"
    assert PICTURE_BASE64 not in json.dumps(llm.seen, ensure_ascii=False)
    assert len(_reports(bus)) == 1, "行动循环没有被拍图失败打断"
    await agent.stop()


async def test_disabled_config_never_calls_the_mod(image_store: VisionImageStore) -> None:
    """开关关掉：不调 Mod、不挂图。"""
    server = FakeMaicraft()
    llm = ScriptLlm(_deliver_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=_config_without_step_picture())

    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-5")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    assert _mod_pictures(server) == 0
    for request in llm.seen:
        assert not _image_refs(request[-1])
    await agent.stop()


async def test_non_visual_model_never_calls_the_mod(image_store: VisionImageStore) -> None:
    """模型看不了图：不调 Mod、不挂图。"""
    server = FakeMaicraft()
    llm = ScriptLlm(_deliver_script(), visual=False)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm)

    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-6")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    assert _mod_pictures(server) == 0
    for request in llm.seen:
        assert not _image_refs(request[-1])
    await agent.stop()


def test_step_picture_config_defaults() -> None:
    """配置可默认构造，默认开启。"""
    config = MinecraftStepPictureConfig()
    assert config.enabled is True
    assert config.min_interval_ms == 1500
    assert config.max_consecutive_failures == 24
    assert config.busy_backoff_ms == 5000
    assert config.max_stale_frame_age_ms == 120000


def test_step_picture_budget_skip_reasons_failure_cap_busy_backoff_and_interval() -> None:
    """连败到上限先拦（failures）；退避窗拦（busy）且优先于间隔；时间流逝不解锁连败闸。"""
    now = [10.0]
    budget = StepPictureBudget(lambda: now[0], max_consecutive_failures=2, min_interval_ms=1500, busy_backoff_ms=5000)
    assert budget.skip_reason() == ""
    budget.note_attempt()
    budget.note_failure(busy=True)
    assert budget.skip_reason() == "busy", "1 次失败未达上限，拦下它的是 busy 退避窗"
    now[0] += 5.0
    assert budget.skip_reason() == "", "退避窗与最小间隔都过了，恢复尝试"
    budget.note_attempt()
    assert budget.skip_reason() == "interval", "距上次尝试不到最小间隔"
    now[0] += 2.0
    budget.note_failure(busy=False)
    assert budget.skip_reason() == "failures", "连败 2 次达上限"
    now[0] += 60.0
    assert budget.skip_reason() == "failures", "时间流逝不解锁连败闸，成功才清零"
    budget.note_success()
    assert budget.skip_reason() == ""
    snapshot = budget.snapshot()
    assert snapshot["consecutive_failures"] == 0 and snapshot["taken"] == 1
    assert snapshot["busy"] == 1 and snapshot["failed"] == 2 and snapshot["captured"] == 1


def test_step_picture_budget_counts_consecutive_failures_and_zero_limit_is_open_gate() -> None:
    """失败计入连败并停拍；成功一次清零；上限 0 是逃生门——连败也不停。"""
    now = [10.0]
    budget = StepPictureBudget(lambda: now[0], max_consecutive_failures=1, min_interval_ms=0, busy_backoff_ms=0)
    budget.note_attempt()
    budget.note_failure()
    assert budget.skip_reason() == "failures"
    snapshot = budget.snapshot()
    assert snapshot["consecutive_failures"] == 1 and snapshot["taken"] == 0
    budget.note_success()
    assert budget.skip_reason() == "" and budget.snapshot()["consecutive_failures"] == 0

    open_gate = StepPictureBudget(lambda: now[0], max_consecutive_failures=0, min_interval_ms=0, busy_backoff_ms=0)
    open_gate.note_attempt()
    open_gate.note_failure()
    assert open_gate.skip_reason() == "", "上限 0 表示连续失败也不停（等价关掉停拍闸）"
    assert open_gate.snapshot()["consecutive_failures"] == 1

    budget.reset()
    assert budget.skip_reason() == "", "reset 后连败计数从零起算，恢复尝试"
    budget.note_failure()
    assert budget.skip_reason() == "failures"


def _three_step_script() -> Any:
    """一个任务内三个行动步：看自己 → 看周围 → 交付。"""

    def script(messages: List[Dict[str, Any]]) -> Response:
        tool_receipts = [message for message in messages if message.get("role") == "tool"]
        if len(tool_receipts) == 0:
            return _resp("先看自己", [_call("maicraft_observe", {"what": "self"}, "s1")])
        if len(tool_receipts) == 1:
            return _resp("再看周围", [_call("maicraft_observe", {"what": "scene"}, "s2")])
        return _resp("交付", [_call("minecraft_report", {"kind": "delivery", "content": "看完了"})])

    return script


async def test_high_frequency_steps_are_throttled_and_reuse_recent_frame(image_store: VisionImageStore) -> None:
    """高频行动步不每个都拍 Mod：间隔内复用最近画面并注明没重拍/可能过时。"""
    now = [1000.0]
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True, min_interval_ms=1500, max_consecutive_failures=10, busy_backoff_ms=5000
            )
        }
    )
    llm = ScriptLlm(_three_step_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])
    agent.receive_delegation(instruction="看看周围", task_id="d-sp-budget")
    await _wait_until(lambda: len(_reports(bus)) == 1)
    assert _mod_pictures(server) == 1
    assert agent.observation()["step_picture"]["interval_skipped"] >= 1
    reused_texts = [
        part.get("text", "") for request in llm.seen[1:] for part in _tail_parts(request) if part.get("type") == "text"
    ]
    assert any("这次没能重拍" in text and "可能已过时" in text for text in reused_texts)
    await agent.stop()


async def test_busy_backoff_does_not_retry_mod_every_step(image_store: VisionImageStore) -> None:
    """Mod 回相机忙后进入退避窗：后续行动步不再每次去撞 Mod。"""
    now = [1000.0]
    server = FakeMaicraft()
    server.picture_error = "相机忙"
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True, min_interval_ms=0, max_consecutive_failures=10, busy_backoff_ms=5000
            )
        }
    )
    llm = ScriptLlm(_three_step_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])
    agent.receive_delegation(instruction="看看周围", task_id="d-sp-busy")
    await _wait_until(lambda: len(_reports(bus)) == 1)
    assert _mod_pictures(server) == 1
    snapshot = agent.observation()["step_picture"]
    assert snapshot["busy"] == 1 and snapshot["busy_skipped"] >= 2
    assert snapshot["captured"] == 0
    await agent.stop()


async def test_consecutive_failure_cap_stops_attempts_and_stale_frame_limit(image_store: VisionImageStore) -> None:
    """连败到上限后不再拍 Mod，重挂仍新鲜的旧画面；超过最长复用年龄后连旧图也不挂。"""
    now = [1000.0]
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True,
                min_interval_ms=0,
                max_consecutive_failures=1,
                busy_backoff_ms=0,
                max_stale_frame_age_ms=120000,
            )
        }
    )

    def script(messages: List[Dict[str, Any]]) -> Response:
        tool_receipts = [message for message in messages if message.get("role") == "tool"]
        if len(tool_receipts) == 0:
            server.picture_error = "相机忙"
            now[0] += 2.0
            return _resp("先看自己", [_call("maicraft_observe", {"what": "self"}, "s1")])
        if len(tool_receipts) == 1:
            now[0] += 2.0
            return _resp("再看周围", [_call("maicraft_observe", {"what": "scene"}, "s2")])
        if len(tool_receipts) == 2:
            now[0] += 200.0
            return _resp("再看一眼", [_call("maicraft_observe", {"what": "scene"}, "s3")])
        return _resp("交付", [_call("minecraft_report", {"kind": "delivery", "content": "看完了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])
    agent.receive_delegation(instruction="看看周围", task_id="d-sp-cap")
    await _wait_until(lambda: len(_reports(bus)) == 1)
    assert _mod_pictures(server) == 2, "第 1 步拍成、第 2 步拍失败，连败达上限后第 3 步起不再调 Mod"
    snapshot = agent.observation()["step_picture"]
    assert snapshot["captured"] == 1 and snapshot["consecutive_failures"] == 1
    assert snapshot["failures_skipped"] >= 2
    assert snapshot["stale_skipped"] >= 1
    assert all(_request_has_image(request) for request in llm.seen[:3]), "成功步与连败停拍步的前三步都重挂旧图"
    assert not _request_has_image(llm.seen[3]), "旧画面超过最长复用年龄后，停拍步不挂旧图"
    await agent.stop()


def _request_has_image(request: List[Dict[str, Any]]) -> bool:
    return any(_image_refs(message) for message in request)


async def test_step_picture_failure_count_and_recent_frame_reset_on_live_boundary(
    image_store: VisionImageStore,
) -> None:
    """换场/下播重置连败计数与最近帧，上一场的失败计数和旧画面不能带入下一场。"""
    now = [1000.0]
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True, min_interval_ms=0, max_consecutive_failures=1, busy_backoff_ms=0
            )
        }
    )
    llm = ScriptLlm(_deliver_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])
    try:
        server.picture_error = "相机忙"
        agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-session-1")
        await _wait_until(lambda: len(_reports(bus)) == 1)
        assert agent.observation()["step_picture"]["consecutive_failures"] == 1
        assert agent._last_step_frame is None

        await agent._on_live_started(
            "live.started",
            LiveStartedPayload(live_session_id=2, kind="live", started_at_ms=2_000),
            "test",
        )
        assert agent.observation()["step_picture"]["consecutive_failures"] == 0

        agent._step_picture_budget.note_failure()
        agent._last_step_frame = ("data:image/jpeg;base64,AA==", "旧场次画面", now[0])
        await agent._on_live_ended("live.ended", LiveEndedPayload(live_session_id=2), "test")
        assert agent.observation()["step_picture"]["consecutive_failures"] == 0
        assert agent._last_step_frame is None
    finally:
        await agent.stop()


async def test_every_step_gets_a_picture_when_capture_keeps_succeeding(image_store: VisionImageStore) -> None:
    """成功路径不受任何额度影响：任务内每个行动步都拍成、请求尾部都挂图。"""
    now = [1000.0]
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={"step_picture": MinecraftStepPictureConfig(enabled=True, min_interval_ms=0)}
    )
    llm = ScriptLlm(_three_step_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])

    agent.receive_delegation(instruction="看看周围", task_id="d-sp-success")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    assert _mod_pictures(server) == 3, "三个行动步各拍一张"
    snapshot = agent.observation()["step_picture"]
    assert snapshot["captured"] == 3 and snapshot["consecutive_failures"] == 0
    assert snapshot["failures_skipped"] == 0 and snapshot["interval_skipped"] == 0
    for request in llm.seen:
        assert _image_refs(request[-1]), "每步请求尾部都挂着拍成的画面"
    await agent.stop()


async def test_success_clears_consecutive_failures_and_capture_resumes(image_store: VisionImageStore) -> None:
    """中途成功一次清零连败计数：清零后的新失败从头数，不会把成败混着累加成停拍。"""
    now = [1000.0]
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True, min_interval_ms=0, max_consecutive_failures=2, busy_backoff_ms=0
            )
        }
    )

    def script(messages: List[Dict[str, Any]]) -> Response:
        tool_receipts = [message for message in messages if message.get("role") == "tool"]
        # 剧本分支执行于本步挂图之后、下步挂图之前：第 1 步相机忙（连败 1），
        # 第 2 步前恢复（拍成清零），第 3 步起再忙
        if len(tool_receipts) == 0:
            server.picture_error = ""
            return _resp("先看自己", [_call("maicraft_observe", {"what": "self"}, "s1")])
        if len(tool_receipts) == 1:
            server.picture_error = "相机忙"
            return _resp("再看周围", [_call("maicraft_observe", {"what": "scene"}, "s2")])
        if len(tool_receipts) == 2:
            return _resp("再看一眼", [_call("maicraft_observe", {"what": "scene"}, "s3")])
        if len(tool_receipts) == 3:
            return _resp("还要看", [_call("maicraft_observe", {"what": "scene"}, "s4")])
        return _resp("交付", [_call("minecraft_report", {"kind": "delivery", "content": "看完了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])
    server.picture_error = "相机忙"
    agent.receive_delegation(instruction="看看周围", task_id="d-sp-clear")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    snapshot = agent.observation()["step_picture"]
    assert snapshot["captured"] == 1
    # 连败 1 → 成功清零 → 再连败 2：第 5 步前计数恰达上限才停；若成功不清零，第 3 步起就停了
    assert _mod_pictures(server) == 4, "成功清零让第 3、4 步继续尝试，第 5 步起停拍"
    assert snapshot["failures_skipped"] >= 1
    assert snapshot["consecutive_failures"] == 2
    await agent.stop()


async def test_zero_failure_limit_keeps_trying_through_failures(image_store: VisionImageStore) -> None:
    """上限设 0 是逃生门：连续失败再多也每步照试，等价改动前的无限重试。"""
    now = [1000.0]
    server = FakeMaicraft()
    server.picture_error = "相机忙"
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True, min_interval_ms=0, max_consecutive_failures=0, busy_backoff_ms=0
            )
        }
    )
    llm = ScriptLlm(_three_step_script(), visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])

    agent.receive_delegation(instruction="看看周围", task_id="d-sp-open")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    assert _mod_pictures(server) == 3, "连败 3 次仍每步尝试"
    snapshot = agent.observation()["step_picture"]
    assert snapshot["consecutive_failures"] == 3 and snapshot["failures_skipped"] == 0
    await agent.stop()


async def test_new_task_reset_restores_capture_after_failure_cap(image_store: VisionImageStore) -> None:
    """连败停拍后开新任务复位连败计数，拍图恢复。"""
    now = [1000.0]
    server = FakeMaicraft()
    config = offline_config(events_wait_ms=1000).model_copy(
        update={
            "step_picture": MinecraftStepPictureConfig(
                enabled=True, min_interval_ms=0, max_consecutive_failures=1, busy_backoff_ms=0
            )
        }
    )

    def script(messages: List[Dict[str, Any]]) -> Response:
        tool_receipts = [message for message in messages if message.get("role") == "tool"]
        if len(tool_receipts) == 0:
            return _resp("先看自己", [_call("maicraft_observe", {"what": "self"}, "s1")])
        return _resp("交付", [_call("minecraft_report", {"kind": "delivery", "content": "看完了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm, config=config, clock=lambda: now[0])
    server.picture_error = "相机忙"
    agent.receive_delegation(instruction="看一眼周围", task_id="d-sp-reset-1")
    await _wait_until(lambda: len(_reports(bus)) == 1)
    assert _mod_pictures(server) == 1
    assert not any(_request_has_image(request) for request in llm.seen), "一直忙且无旧画面：本任务不再拍也不挂图"
    assert agent.observation()["step_picture"]["consecutive_failures"] == 1

    server.picture_error = ""
    agent.receive_delegation(instruction="再看一眼周围", task_id="d-sp-reset-2")
    await _wait_until(lambda: len(_reports(bus)) == 2)
    assert _mod_pictures(server) == 3, "新任务复位连败计数，拍图恢复（任务 2 两步各拍一张）"
    assert any(_request_has_image(request) for request in llm.seen[1:]), "新任务的第一步拍成并挂图"
    await agent.stop()


def _survey_details() -> Dict[str, Any]:
    """楼层图有门、机器、未知与冲突，原文中的确认值仍要能找回。"""
    return {
        "site_map": {
            "x": 0,
            "y": 64,
            "z": 0,
            "player": "0, 64, 0",
            "layer": "楼层",
            "rows": [".D.", ".MF", ".?."],
            "heights": ["0 0 0", "0 0 0", "0 ? 0"],
            "overlay": ["...", "+!.", "..."],
        },
        "impacts": ["门口通行被挡 1, 64, 0"],
        "confirm_site": "test-confirm-value",
    }


async def test_request_site_map_once(image_store: VisionImageStore) -> None:
    """主动勘查挂到下一次真实请求尾部，文字模型和坏图都保留结构化依据。"""
    for visual, damaged in ((True, False), (False, False), (True, True)):
        server = FakeMaicraft()
        server.scene_view = _survey_details()
        if damaged:
            server.scene_view["site_map"]["rows"] = []

        def script(messages: List[Dict[str, Any]]) -> Response:
            if not any(m.get("role") == "tool" for m in messages):
                return _resp(calls=[_call("maicraft_observe", {"what": "site_map", "y": 64})])
            return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过门口了"})])

        llm = ScriptLlm(script, visual=visual)
        agent, _, bus = await make_minecraft_agent(server, llm=llm, config=_config_without_step_picture())
        try:
            agent.receive_delegation(instruction="查看工地", task_id="d-map")
            await _wait_until(lambda bus=bus: len(_reports(bus)) == 1)
            request = llm.seen[1]
            refs = [ref for message in request for ref in _image_refs(message)]
            assert "test-confirm-value" in str(request)
            assert len(refs) == int(visual and not damaged)
            if refs:
                url = image_store.get(refs[0])
                assert url and url.startswith("data:image/png;base64,")
                assert _picture_size_of(url)[0] >= 300
            assert "base64," not in str(request)
            assert _mod_pictures(server) == 0
        finally:
            await agent.stop()


async def test_background_site_conflict_attaches_map(image_store: VisionImageStore) -> None:
    """施工在后台停下，唤醒后的第一次推理既有原文，又有一次性地图。"""
    server = FakeMaicraft()
    step = 0

    def script(messages: List[Dict[str, Any]]) -> Response:
        nonlocal step
        step += 1
        if step == 1:
            return _resp(calls=[_call("maicraft_execute", {"goal": {"ability": "build", "purpose": "盖墙"}})])
        if step == 2:
            return _resp("等施工核对")
        return _resp(calls=[_call("minecraft_report", {"kind": "escalation", "content": "此处会挡门，先停工"})])

    llm = ScriptLlm(script, visual=True)
    agent, _, bus = await make_minecraft_agent(server, llm=llm, config=_config_without_step_picture())
    try:
        agent.receive_delegation(instruction="盖一面墙", task_id="d-map-bg")
        await _wait_until(lambda: not agent.batch_active and len(llm.seen) == 2)
        server.finish(
            1, status="failed", summary="未动工", problem={"kind": "need_approval"}, details=_survey_details()
        )
        await _wait_until(lambda: len(_reports(bus)) == 1)
        request = llm.seen[2]
        refs = [ref for message in request for ref in _image_refs(message)]
        assert len(refs) == 1
        assert image_store.get(refs[0])
        assert "test-confirm-value" in str(request)
        assert "门口通行被挡" in str(request)
    finally:
        await agent.stop()
