"""本文件测 minecraft_problem_feedback 工具的端到端行为：调一次落一行带 environment 证据、
回执是"已记录"、同一轮后面的工具照常执行、enabled 门控与两种运行态可见、
非法参数各回一句说明且不落库、记录过程出错回"没记上"且不向上抛。
"""

from __future__ import annotations

from typing import Any, List

from src.agents.minecraft.problem_feedback import INTENT_MAX_CHARS, OBSERVED_MAX_CHARS
from src.modules.llm.payload import Response
from src.modules.tools.models import ToolInvocation

from .minecraft_v1_fakes import FakeMaicraft, _call, _resp, _texts, _wait_until, make_minecraft_agent, offline_config

_GOOD_ARGS = {"kind": "blocked", "intent": "想挖到铁矿", "observed": "附近没有看得见的铁矿"}


class BrokenRepo:
    """create_feedback 恒抛的仓库替身：记录过程出错的路径用它触发。"""

    async def create_feedback(self, **_kwargs: Any) -> int:
        raise RuntimeError("db down")


async def _has_row(store: Any) -> bool:
    _rows, total = await store.game_problem_feedback.list_feedback()
    return total >= 1


async def _agent_with_repo(store: Any, config: Any = None):
    server = FakeMaicraft()
    agent, _llm, _bus = await make_minecraft_agent(
        server,
        lambda messages: (
            _resp(calls=[_call("minecraft_problem_feedback", _GOOD_ARGS)])
            if not _texts(messages).count("已记录")
            else Response(success=True, content="记好了，继续干活")
        ),
        config=config if config is not None else offline_config(events_wait_ms=1000),
        problem_feedback_repo=store.game_problem_feedback,
    )
    return agent


async def test_tool_call_records_row_with_environment_evidence(store: Any) -> None:
    agent = await _agent_with_repo(store)
    try:
        agent.receive_delegation(instruction="把遇到的问题记下来", task_id="d-1")
        await _wait_until(lambda: _has_row(store))
        rows, total = await store.game_problem_feedback.list_feedback()
        assert (total, len(rows)) == (1, 1)
        row = rows[0]
        assert (row.kind, row.intent, row.observed) == ("blocked", "想挖到铁矿", "附近没有看得见的铁矿")
        types = [item["type"] for item in row.evidence]
        assert types[0] == "environment"  # 程序自动附上的版本证据排第一位
        assert row.evidence[0]["amaidesu"] and isinstance(row.evidence[0]["maicraft"], str)
    finally:
        await agent.stop()


async def test_receipt_says_recorded_and_later_tools_in_same_round_still_run(store: Any) -> None:
    server = FakeMaicraft()

    def script(messages: List[Any]) -> Response:
        if not _texts(messages).count("已记录"):
            return _resp(
                calls=[
                    _call("minecraft_problem_feedback", _GOOD_ARGS),
                    _call("maicraft_observe", {"what": "self"}, call_id="c2"),
                ]
            )
        return Response(success=True, content="记好了，继续干活")

    agent, _llm, _bus = await make_minecraft_agent(
        server,
        script,
        config=offline_config(events_wait_ms=1000),
        problem_feedback_repo=store.game_problem_feedback,
    )
    try:
        agent.receive_delegation(instruction="把遇到的问题记下来再看一眼现场", task_id="d-1")
        # 同一轮里 problem_feedback 之后的 observe 照常执行（批次不中断）：以落库行为批次走完的标志
        await _wait_until(lambda: _has_row(store))
        rows, total = await store.game_problem_feedback.list_feedback()
        assert total == 1
        assert len(server.calls_to("observe")) >= 1  # 记录之后同轮的 observe 也执行了
    finally:
        await agent.stop()


async def test_enabled_false_keeps_the_tool_out_of_the_list(store: Any) -> None:
    from src.agents.minecraft.config import MinecraftProblemFeedbackConfig

    config = offline_config()
    config.problem_feedback = MinecraftProblemFeedbackConfig(enabled=False)
    agent, _llm, _bus = await make_minecraft_agent(
        FakeMaicraft(),
        lambda messages: Response(success=True, content="好"),
        config=config,
        problem_feedback_repo=store.game_problem_feedback,
    )
    try:
        specs = [spec.full_name for spec in agent._tool_provider.list_tools()]
        assert "minecraft_problem_feedback" not in specs
    finally:
        await agent.stop()


async def test_repo_not_injected_keeps_the_tool_out_of_the_list(store: Any) -> None:
    """与 enabled 门控成对：仓库没注入（生产装配缺口语义）时记录入口为 None，工具不出现。"""
    agent, _llm, _bus = await make_minecraft_agent(
        FakeMaicraft(),
        lambda messages: Response(success=True, content="好"),
        config=offline_config(events_wait_ms=1000),
        problem_feedback_repo=None,
    )
    try:
        specs = [spec.full_name for spec in agent._tool_provider.list_tools()]
        assert "minecraft_problem_feedback" not in specs
    finally:
        await agent.stop()


async def test_visible_in_both_run_modes(store: Any) -> None:
    agent = await _agent_with_repo(store)
    try:
        specs = [spec.full_name for spec in agent._tool_provider.list_tools()]
        assert "minecraft_problem_feedback" in specs  # provider 层两种运行态都不隐藏它（主控态隐藏名单只点名 report）
    finally:
        await agent.stop()


async def test_invalid_arguments_reply_with_a_note_and_record_nothing(store: Any) -> None:
    agent = await _agent_with_repo(store)
    try:
        bad_calls = [
            {"kind": "broken", "intent": "想", "observed": "实际"},  # kind 不在枚举里
            {"kind": "blocked", "intent": "", "observed": "实际"},  # intent 空文本
            {"kind": "blocked", "intent": "好" * (INTENT_MAX_CHARS + 1), "observed": "实际"},  # intent 超长
            {"kind": "blocked", "intent": "想", "observed": ""},  # observed 空文本
            {"kind": "blocked", "intent": "想", "observed": "长" * (OBSERVED_MAX_CHARS + 1)},  # observed 超长
        ]
        for arguments in bad_calls:
            result = await agent._tool_registry.invoke(
                ToolInvocation(
                    tool_name="minecraft_problem_feedback",
                    arguments=arguments,
                    source="minecraft-react",
                    invoking_agent="minecraft",
                )
            )
            assert result.success is True  # 工具永不失败收场：说明装在回执内容里
            assert result.structured_content["success"] is False
            assert result.structured_content["error"]  # 回一句说明
        rows, total = await store.game_problem_feedback.list_feedback()
        assert (rows, total) == ([], 0)
    finally:
        await agent.stop()


async def test_recorder_failure_replies_not_recorded_without_raising(store: Any) -> None:
    server = FakeMaicraft()
    agent, llm, _bus = await make_minecraft_agent(
        server,
        lambda messages: (
            _resp(calls=[_call("minecraft_problem_feedback", _GOOD_ARGS)])
            if not _texts(messages).count("没记上")
            else Response(success=True, content="好")
        ),
        config=offline_config(events_wait_ms=1000),
        problem_feedback_repo=BrokenRepo(),
    )
    try:
        agent.receive_delegation(instruction="把遇到的问题记下来", task_id="d-1")
        # 工具不向上抛：记录出错只回一句"没记上"，批次照常收尾
        await _wait_until(lambda: any("没记上" in _texts(batch) for batch in llm.seen), timeout=10)
        rows, total = await store.game_problem_feedback.list_feedback()
        assert (rows, total) == ([], 0)
    finally:
        await agent.stop()


# -------------------- 当场截图（记录后向 Mod 取整幅画面） --------------------


def _real_jpeg_base64() -> str:
    """真 JPEG（Pillow 生成，能被仓储打开量尺寸）的 base64，替身默认那张假 JPEG 打不开。"""
    import base64

    from tests.modules.storage.helpers import make_jpeg_bytes

    return base64.b64encode(make_jpeg_bytes(width=6, height=4)).decode("ascii")


async def test_tool_call_attaches_snapshot_file_and_evidence(store: Any, db_path: Any) -> None:
    """她调一次工具：截图文件落在诊断落盘根目录下的 problem_feedback/<日期>/<编号>.jpg，证据带 snapshot。"""
    from datetime import datetime

    server = FakeMaicraft()
    server.picture_image = _real_jpeg_base64()
    agent, _llm, _bus = await make_minecraft_agent(
        server,
        lambda messages: (
            _resp(calls=[_call("minecraft_problem_feedback", _GOOD_ARGS)])
            if not _texts(messages).count("已记录")
            else Response(success=True, content="记好了，继续干活")
        ),
        config=offline_config(events_wait_ms=1000),
        problem_feedback_repo=store.game_problem_feedback,
    )
    try:
        agent.receive_delegation(instruction="把遇到的问题记下来", task_id="d-1")

        async def _has_snapshot_row() -> bool:
            rows, _total = await store.game_problem_feedback.list_feedback()
            return bool(rows) and any(item["type"] == "snapshot" for item in rows[0].evidence)

        # 截图在落库之后异步补：等到证据里出现 snapshot 再读，避免读到只有前半截的行
        await _wait_until(_has_snapshot_row)
        rows, _total = await store.game_problem_feedback.list_feedback()
        row = rows[0]
        entry = next(item for item in row.evidence if item["type"] == "snapshot")
        created_at_ms = row.created_at_ms
        date_dir = datetime.fromtimestamp(created_at_ms / 1000).strftime("%Y-%m-%d")
        file_path = db_path.parent / "problem_feedback" / date_dir / f"{row.id}.jpg"
        assert file_path.is_file()
        assert entry["path"] == f"problem_feedback/{date_dir}/{row.id}.jpg"
        assert (entry["width"], entry["height"]) == (6, 4)
        assert entry["at_ms"] == created_at_ms
        # 宿主内部通道的调用参数：整幅画面（连同界面）且不标编号
        picture_calls = [
            arguments for name, arguments in server.calls if name == "observe" and arguments.get("what") == "picture"
        ]
        assert {"what": "picture", "with_menu": True, "unlabeled": True} in picture_calls
    finally:
        await agent.stop()


async def test_picture_error_records_row_without_snapshot(store: Any, db_path: Any) -> None:
    """Mod 回错误（拍不了）：记录照常落库，证据里没有 snapshot，截图目录里没有文件。"""
    server = FakeMaicraft()
    server.picture_image = _real_jpeg_base64()
    server.picture_error = "上一张还在拍，稍后再试"
    agent, _llm, _bus = await make_minecraft_agent(
        server,
        lambda messages: (
            _resp(calls=[_call("minecraft_problem_feedback", _GOOD_ARGS)])
            if not _texts(messages).count("已记录")
            else Response(success=True, content="记好了，继续干活")
        ),
        config=offline_config(events_wait_ms=1000),
        problem_feedback_repo=store.game_problem_feedback,
    )
    try:
        agent.receive_delegation(instruction="把遇到的问题记下来", task_id="d-1")
        await _wait_until(lambda: _has_row(store))
        rows, total = await store.game_problem_feedback.list_feedback()
        assert total == 1
        assert not any(item["type"] == "snapshot" for item in rows[0].evidence)
    finally:
        await agent.stop()


async def test_no_mod_connection_records_row_without_snapshot(store: Any) -> None:
    """没连 Mod（provider 为 None）：工具直接调一次，记录照常落库，证据里没有 snapshot。

    没连 Mod 时委派会被拒收（游戏没连上），所以不经委派流程，直接经注册表调工具。
    """
    from src.modules.tools.models import ToolInvocation

    agent, _llm, _bus = await make_minecraft_agent(
        None,
        lambda messages: Response(success=True, content="好"),
        config=offline_config(events_wait_ms=1000),
        problem_feedback_repo=store.game_problem_feedback,
    )
    try:
        result = await agent._tool_registry.invoke(
            ToolInvocation(
                tool_name="minecraft_problem_feedback",
                arguments=_GOOD_ARGS,
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        assert result.success is True
        assert result.structured_content["success"] is True
        rows, total = await store.game_problem_feedback.list_feedback()
        assert total == 1
        assert not any(item["type"] == "snapshot" for item in rows[0].evidence)
    finally:
        await agent.stop()
