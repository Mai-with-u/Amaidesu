"""同目标/同类操作的重复失败保护：区分原样重复、新信息尝试、状态变化与失败类型。"""

from __future__ import annotations

from typing import Any, Dict

from src.agents.minecraft.maicraft import GoalRun
from src.agents.minecraft.repeat_failures import RepeatFailureGuard


def _run(
    goal_id: int,
    *,
    status: str = "failed",
    summary: str = "machine_configure 失败：目标方块不支持",
    problem: Dict[str, Any] | None = None,
    ability: str = "maicraft:machine_configure",
    purpose: str = "配置电解分离器",
) -> GoalRun:
    result: Dict[str, Any] = {"status": status, "summary": summary}
    if problem:
        result["problem"] = problem
    return GoalRun(
        goal_id=goal_id,
        ability=ability,
        purpose=purpose,
        state="finished",
        question=None,
        result=result,
        doing="",
        data={"goal_id": goal_id, "ability": ability, "state": "finished", "result": result},
    )


def _args(ability: str = "maicraft:machine_configure", *, value: str = "a") -> Dict[str, Any]:
    return {
        "goal": {
            "ability": ability,
            "target": {"kind": "block", "name": "electrolyzer"},
            "parameters": {"setting": value},
        }
    }


def test_same_operation_same_error_triggers_switch_guidance_without_blocking() -> None:
    guard = RepeatFailureGuard()
    first = guard.on_goal_finished(_run(1), _args())
    assert first == ""
    second = guard.on_goal_finished(_run(2), _args())
    assert "重复失败保护" in second and "不要原样再试" in second
    # 目标参数变化（新信息）不再按原样重复计数
    third = guard.on_goal_finished(_run(3), _args(value="b"))
    assert third == ""
    fourth = guard.on_goal_finished(_run(4), _args(value="c"))
    assert "重复失败保护" in fourth and "同一对象/能力" in fourth

    # 成功或状态变化后允许重新尝试
    success = _run(5, status="done", summary="配置完成", ability="maicraft:machine_configure")
    guard.on_goal_finished(success, _args())
    retry = guard.on_goal_finished(_run(6), _args())
    assert retry == ""


def test_failure_type_guidance_distinguishes_unsupported_args_permission_and_unreachable() -> None:
    cases = [
        ("UNSUPPORTED", "能力不支持", "不支持"),
        ("INVALID_ARGS", "参数无效", "参数或用法"),
        ("PERMISSION_DENIED", "无权操作", "授权"),
        ("TARGET_UNREACHABLE", "目标到不了", "到不了"),
    ]
    for index, (kind, message, expected) in enumerate(cases, start=1):
        guard = RepeatFailureGuard()
        notice = guard.on_goal_finished(
            _run(index, summary=message, problem={"kind": kind, "message": message}),
            _args(),
        )
        assert expected in notice, notice


def test_state_change_resets_repeat_count_and_partial_wrong_time_is_not_failure() -> None:
    guard = RepeatFailureGuard()
    assert guard.on_goal_finished(_run(1), _args()) == ""
    guard.note_state_change()
    assert guard.on_goal_finished(_run(2), _args()) == ""
    assert guard.on_goal_finished(_run(3), _args()).startswith("【重复失败保护】")

    cooking = _run(
        4,
        status="partial",
        summary="炉子装好了，还在烧",
        problem={"kind": "WRONG_TIME", "message": "还在烧"},
        ability="maicraft:obtain",
        purpose="烧铁",
    )
    assert guard.on_goal_finished(cooking, {"goal": {"ability": "maicraft:obtain"}}) == ""
