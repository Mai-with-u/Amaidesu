"""同目标/同类操作的重复失败保护：识别无变化重试，按失败类型给出下一步方向。

游戏 Agent 在同一对象、同一操作、同一失败原因上反复原样重试时，模型很容易把
"再试一次"当成办法；这里记录目标参数与终态结果，在不阻止复杂任务继续试错的
前提下，把无变化重复和有新信息的尝试分开：参数或错误变了算新信息；任何成功
结果或死亡/重生/换维度等状态变化会重置无进展计数。连续相同失败或同一对象
多次无进展时，返回一条给模型的提示，要求换办法、查说明、暂缓或记录问题反馈。
不按固定次数禁止模型继续行动，也不针对任何具体机器或能力写死规则。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Deque, Dict, Optional, Set
from collections import deque

from src.agents.minecraft.maicraft import GoalRun

__all__ = ["RepeatFailureGuard", "failure_guidance"]

_MAX_SEEN = 128
_MAX_ARGUMENTS = 128
_MAX_ATTEMPTS_BEFORE_NOTICE = 2
_MAX_TOTAL_FAILURES_BEFORE_NOTICE = 4

_UNSUPPORTED_MARKERS = ("unsupported", "not_supported", "unknown_ability", "no_such_ability", "unavailable")
_INVALID_ARG_MARKERS = ("invalid_arg", "invalid_param", "invalid_parameter", "bad_request", "schema")
_PERMISSION_MARKERS = ("permission", "not_permitted", "forbidden", "unauthorized", "denied")
_UNREACHABLE_MARKERS = ("unreachable", "not_possible_here", "path_not_found", "out_of_range", "blocked")


def _canonical(value: Any) -> str:
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001 无法序列化时退回字符表示
            return str(value)
    return str(value or "")


def _problem_text(run: GoalRun) -> str:
    result = run.result if isinstance(run.result, dict) else {}
    problem = result.get("problem") if isinstance(result.get("problem"), dict) else {}
    parts = [
        str(problem.get("kind") or ""),
        str(problem.get("code") or ""),
        str(problem.get("message") or ""),
        str(result.get("error") or ""),
        str(run.summary or ""),
    ]
    return " ".join(part for part in parts if part).strip()


def failure_guidance(problem_text: str) -> str:
    """按失败原因的方向给出处理建议；不针对具体能力或机器硬编码。"""
    lowered = (problem_text or "").lower()
    if any(marker in lowered for marker in _UNSUPPORTED_MARKERS):
        return (
            "这个能力或操作当前不支持/不可用，不要原样重试；换一种已支持的做法，"
            "确认是能力缺口时用 minecraft_problem_feedback 记下来。"
        )
    if any(marker in lowered for marker in _INVALID_ARG_MARKERS):
        return "参数或用法被拒收；先查对应能力说明/签名核对字段和必填项，改对参数再试。"
    if any(marker in lowered for marker in _PERMISSION_MARKERS):
        return "当前缺少授权或权限被拒；不要反复重试，按现场改找许可途径或请主播/同伴确认。"
    if any(marker in lowered for marker in _UNREACHABLE_MARKERS):
        return "目标当前到不了或位置不合适；先换位置/换目标对象或确认通路，再决定是否重试。"
    return ""


@dataclass
class _FailureState:
    object_key: str
    operation_key: str
    error_sig: str
    state_epoch: int
    identical_attempts: int
    total_failures: int
    last_notice_at: int = 0


class RepeatFailureGuard:
    """目标结果记忆：非线程安全，只在游戏 Agent 事件循环内使用。"""

    def __init__(self) -> None:
        self._arguments: Dict[int, Dict[str, Any]] = {}
        self._states: Dict[str, _FailureState] = {}
        self._processed: Deque[int] = deque(maxlen=_MAX_SEEN)
        self._processed_set: Set[int] = set()
        self._state_epoch = 0

    def note_arguments(self, goal_id: int, arguments: Dict[str, Any]) -> None:
        goal = arguments.get("goal") if isinstance(arguments.get("goal"), dict) else {}
        if not goal:
            return
        if len(self._arguments) >= _MAX_ARGUMENTS:
            oldest = next(iter(self._arguments))
            self._arguments.pop(oldest, None)
        self._arguments[int(goal_id)] = dict(goal)

    def note_state_change(self) -> None:
        """死亡/重生/换维度等世界状态变化后，允许把下一次失败当作新的尝试。"""
        self._state_epoch += 1

    def _keys(self, run: GoalRun, goal_arg: Optional[Dict[str, Any]]) -> tuple[str, str]:
        goal = goal_arg if isinstance(goal_arg, dict) else {}
        ability = str(goal.get("ability") or run.ability or "").strip().lower()
        target = goal.get("target") if isinstance(goal.get("target"), dict) else {}
        params = goal.get("parameters") if isinstance(goal.get("parameters"), dict) else {}
        target_key = _canonical(target)
        if not target_key and run.purpose:
            target_key = str(run.purpose).strip()
        object_key = f"{ability}|{target_key}"
        operation_key = f"{object_key}|{_canonical(params)}"
        return object_key, operation_key

    def on_goal_finished(self, run: GoalRun, arguments: Optional[Dict[str, Any]] = None) -> str:
        """记录一个终态目标，返回给模型的提示（没有需要提示的返回空串）。"""
        if run.goal_id in self._processed_set:
            return ""
        self._processed.append(run.goal_id)
        self._processed_set.add(run.goal_id)
        stored = self._arguments.pop(run.goal_id, None)
        goal_arg = (
            arguments.get("goal") if isinstance(arguments, dict) and isinstance(arguments.get("goal"), dict) else stored
        )
        if run.finished and run.result_status == "done":
            self._state_epoch += 1
            object_key, _ = self._keys(run, goal_arg)
            self._states.pop(object_key, None)
            return ""
        if run.finished and run.result_status == "partial":
            result = run.result if isinstance(run.result, dict) else {}
            problem = result.get("problem") if isinstance(result.get("problem"), dict) else {}
            if str(problem.get("kind") or "").upper() == "WRONG_TIME":
                return ""
        object_key, operation_key = self._keys(run, goal_arg)
        error_text = _problem_text(run)
        error_sig = f"{run.result_status}|{error_text[:160]}"
        guiding = failure_guidance(error_text)
        previous = self._states.get(object_key)
        if previous is None or previous.state_epoch != self._state_epoch:
            state = _FailureState(
                object_key=object_key,
                operation_key=operation_key,
                error_sig=error_sig,
                state_epoch=self._state_epoch,
                identical_attempts=1,
                total_failures=1,
            )
        elif previous.error_sig == error_sig and previous.operation_key == operation_key:
            previous.identical_attempts += 1
            previous.total_failures += 1
            state = previous
        elif previous.error_sig == error_sig:
            # 参数/操作变了但失败原因没变：属于有新信息的尝试，不按原样重复计数
            previous.operation_key = operation_key
            previous.identical_attempts = 1
            previous.total_failures += 1
            state = previous
        else:
            # 错误变了（拿到新反馈）或状态已变化：算新的尝试，不把上次失败当原样重复
            previous.operation_key = operation_key
            previous.error_sig = error_sig
            previous.identical_attempts = 1
            previous.total_failures += 1
            state = previous
        state.state_epoch = self._state_epoch
        self._states[object_key] = state
        if guiding and state.last_notice_at != state.total_failures:
            state.last_notice_at = state.total_failures
            return f"【失败类型提示】目标 {run.goal_id}（{run.ability}）失败：{error_text[:160]}。{guiding}"
        if state.identical_attempts >= _MAX_ATTEMPTS_BEFORE_NOTICE and state.last_notice_at != state.identical_attempts:
            state.last_notice_at = state.identical_attempts
            return (
                f"【重复失败保护】同一对象、同一操作、同一失败原因已经连续 {state.identical_attempts} 次没有变化："
                f"{error_text[:160]}。不要原样再试；先换方法或换目标/对象；若仍无路可走，暂缓这一步、"
                "用 minecraft_problem_feedback 记录问题或向主播上报卡点。"
            )
        if state.total_failures >= _MAX_TOTAL_FAILURES_BEFORE_NOTICE and state.last_notice_at != state.total_failures:
            state.last_notice_at = state.total_failures
            return (
                f"【重复失败保护】同一对象/能力已经失败 {state.total_failures} 次且期间没有进展。"
                "先停下重复尝试，评估换做法、先做前置、换任务，或把卡点和试过的办法记进问题反馈/上报主播。"
            )
        return ""

    def clear(self) -> None:
        self._arguments.clear()
        self._states.clear()
        self._processed.clear()
        self._processed_set.clear()
        self._state_epoch += 1
