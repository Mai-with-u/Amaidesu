"""MaiCraft v1 对外接口的宿主侧知识：五个工具的注册名、统一返回格式与目标运行状态。

v1 的每个工具都回一份 JSON：成功是 ``{ok: true, data, notes?, next?}``，失败是
``{ok: false, error: {code, message, fields?}}``。需要后台推进的目标由 ``execute`` 下达后
返回 ``goal_id`` 与 ``state``；目标的处境（进行中 / 等回答 / 暂停 / 结束）与结束后的结果
都在 ``goal(get)`` 里，变化经 ``events`` 推送。这些格式只在本模块解读一次，Agent 其余部分
按这里给出的含义使用，不各自猜字段。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from src.modules.tools.models import ToolExecutionResult

# MCP 工具经 ToolRegistry 注册后的全名：provider 名 maicraft 加上服务端原名。
PROVIDER = "maicraft"
OBSERVE = "maicraft_observe"
LOOKUP = "maicraft_lookup"
EXECUTE = "maicraft_execute"
GOAL = "maicraft_goal"
EVENTS = "maicraft_events"

# 记地点能力在目标运行里的 ID：它当场改世界记忆，宿主据此作废速览里记住的地点的缓存。
REMEMBER = "maicraft:remember"

# 事件流只给宿主自己读：模型看到的是宿主整理后的通知，不需要自己长轮询。
HOST_ONLY_TOOLS = frozenset({EVENTS})

# 目标运行的处境（task 与 execute 里的 state）
RUNNING = "running"
AWAITING_ANSWER = "awaiting_answer"
PAUSED = "paused"
FINISHED = "finished"

# 结果的达成情况 → 通用任务记录的终态。记录没有"部分完成"，记成失败并在摘要里写明部分完成。
_LEDGER_TERMINAL = {"done": "succeeded", "partial": "failed", "failed": "failed", "cancelled": "cancelled"}


@dataclass(slots=True)
class MaicraftReply:
    """一次 MaiCraft 工具调用的回复：成败、数据与错误，原样保留整份回复供模型阅读。"""

    ok: bool
    data: Dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    error_message: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


# MCP 客户端把服务端的业务错误（isError）包成异常，异常文字前缀是这个；后面跟着服务端原样的回复。
_BUSINESS_ERROR_PREFIX = "MCP 业务错误:"


def envelope_of(result: ToolExecutionResult) -> Dict[str, Any]:
    """找回 MaiCraft 原样的那份 JSON 回复：结构化结果、正文，或业务错误异常里带着的原文。"""
    if isinstance(result.structured_content, dict):
        return result.structured_content
    for text in (result.content, result.error_message):
        body = (text or "").strip()
        if body.startswith(_BUSINESS_ERROR_PREFIX):
            body = body[len(_BUSINESS_ERROR_PREFIX) :].strip()
        if body.startswith("{"):
            try:
                value = json.loads(body)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    return {}


def reply_of(result: ToolExecutionResult) -> MaicraftReply:
    """把工具执行结果读成 MaiCraft 的统一回复；连接失败等拿不到回复的情况按失败如实记下。"""
    raw = envelope_of(result)
    if "ok" not in raw:
        # 没拿到 MaiCraft 自己的回复：连接断开、超时，或者服务端不是 v1 接口。
        message = result.error_message or result.content or "没有收到 MaiCraft 的回复"
        return MaicraftReply(
            ok=False, error_code="no_reply", error_message=message, raw={"ok": False, "error": message}
        )
    if raw.get("ok") is True:
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        return MaicraftReply(ok=True, data=data, raw=raw)
    error = raw.get("error") if isinstance(raw.get("error"), dict) else {}
    return MaicraftReply(
        ok=False,
        error_code=str(error.get("code") or ""),
        error_message=str(error.get("message") or ""),
        raw=raw,
    )


def model_view_of(raw: Dict[str, Any]) -> Dict[str, Any]:
    """回执交给模型前的视图：去掉指向宿主专用工具的 ``next`` 下一步建议，其余原样。

    Mod 对动手目标常在回执里带 ``next``，建议调用方接着调 ``events`` 等结果；events 只给
    宿主自己读、不注册给模型，模型照建议找工具会落空。把 ``next.tool`` 按注册名换算
    （provider 名加服务端原名）后属于 ``HOST_ONLY_TOOLS`` 的整条 ``next`` 去掉；其余建议
    （如 lookup 的翻页）原样保留，没有 ``next`` 或形状不对时返回内容相同的副本。不改传入的 dict。
    """
    view = dict(raw)
    hint = view.get("next")
    if not isinstance(hint, dict):
        return view
    if f"{PROVIDER}_{hint.get('tool')}" in HOST_ONLY_TOOLS:
        del view["next"]
    return view


def doc_key_of(name: str, arguments: Mapping[str, Any], observation: Mapping[str, Any]) -> str:
    """查阅类工具成功结果的文档键（topic 加 id，来自调用参数）；其余工具或失败回执返回空串。

    ``maicraft_lookup`` 返回的是 Mod 侧整场不变的静态说明书（物品与机器说明、配方、能力
    清单等），宿主按这个键给回执消息打 ``DOC_KEY`` 标记，同一篇文档在历史里只保最新一份，
    最新一份豁免按请求预算移出；observe / goal / execute 等回执是实时世界状态，不打标，
    失败回执也不打标。键里 topic 与 id 用 ``#`` 连接，无 id 时就是 topic，两者都没有
    （能力清单）用 ``lookup``。
    """
    if name != LOOKUP or observation.get("ok") is not True:
        return ""
    topic = str(arguments.get("topic") or "")
    doc_id = str(arguments.get("id") or "")
    if doc_id:
        return f"{topic}#{doc_id}" if topic else doc_id
    return topic if topic else "lookup"


@dataclass(slots=True)
class GoalRun:
    """一个目标运行此刻的样子（``goal(get)`` / ``execute`` 的 data）。"""

    goal_id: int
    ability: str
    purpose: str
    state: str
    question: Optional[Dict[str, Any]]
    result: Optional[Dict[str, Any]]
    doing: str
    data: Dict[str, Any]

    @property
    def finished(self) -> bool:
        return self.state == FINISHED

    @property
    def result_status(self) -> str:
        """结束后的达成情况：done / partial / failed / cancelled；没结束时为空串。"""
        return str((self.result or {}).get("status") or "")

    @property
    def summary(self) -> str:
        """一句话：结束了就是结果的结论，在等回答就是问题，其余是此刻在做什么。"""
        if self.result:
            return str(self.result.get("summary") or "")
        if self.question:
            return str(self.question.get("text") or "")
        return self.doing


def goal_run_of(data: Dict[str, Any]) -> Optional[GoalRun]:
    """从 execute / goal(get) 的 data 读出目标运行；不是目标运行的形状时为 None。"""
    goal_id = data.get("goal_id")
    state = data.get("state")
    if not isinstance(goal_id, int) or isinstance(goal_id, bool) or not isinstance(state, str):
        return None
    question = data.get("question") if isinstance(data.get("question"), dict) else None
    # 序列的当前步骤可以挂着问题。暂停仍保持暂停，恢复或答复以后按本次修订推进。
    if question and state == "running":
        state = AWAITING_ANSWER
        data = {**data, "state": state}
    result = data.get("result") if isinstance(data.get("result"), dict) else None
    return GoalRun(
        goal_id=goal_id,
        ability=str(data.get("ability") or ""),
        purpose=str(data.get("purpose") or ""),
        state=state,
        question=question,
        result=result,
        doing=str(data.get("doing") or ""),
        data=data,
    )


def goal_status_of(run: GoalRun) -> str:
    """目标运行在通用任务记录里的状态：等回答是决策点，结束按结果定终态，其余算进行中。

    暂停不在记录词表里：记录仍是进行中，"身体停着"由 Agent 自己另外记下并处理。
    """
    if run.finished:
        return _LEDGER_TERMINAL.get(run.result_status, "failed")
    if run.state == AWAITING_ANSWER:
        return "waiting_for_decision"
    return "running"


def task_id_of_goal(goal_id: int, play: str = "") -> str:
    """现场和目标号一起定位，裸编号没有跨现场的含义。"""
    return f"maicraft-goal-{play}/{goal_id}"


def goal_ref_of_task(task_id: str) -> tuple[str, int] | None:
    prefix = "maicraft-goal-"
    play, sep, gid = task_id.removeprefix(prefix).rpartition("/")
    if task_id.startswith(prefix) and sep and gid.isdigit():
        return play, int(gid)
    return None


@dataclass(slots=True)
class EventsPage:
    """一页任务事件：流编号、读到哪、这一页的事件、后面还有没有、游标是否还有效，以及角色所在的存档。

    ``world_fields`` 原样留着这一页的 ``world`` 键（``{"world": ...}``）；旧版 Mod 不报存档时为空字典，
    交给 ``WorldIdentity.absorb`` 区分"旧版 Mod"与"不在世界里"。
    """

    stream_id: str
    cursor: int
    events: List[Dict[str, Any]]
    has_more: bool
    cursor_status: str
    world_fields: Dict[str, Any] = field(default_factory=dict)


def events_page_of(data: Dict[str, Any]) -> Optional[EventsPage]:
    """读 events 的 data；形状不对时为 None。"""
    stream_id = data.get("stream_id")
    cursor = data.get("cursor")
    events = data.get("events")
    if not isinstance(stream_id, str) or not isinstance(cursor, int) or not isinstance(events, list):
        return None
    return EventsPage(
        stream_id=stream_id,
        cursor=cursor,
        events=[event for event in events if isinstance(event, dict)],
        has_more=bool(data.get("has_more")),
        cursor_status=str(data.get("cursor_status") or "valid"),
        world_fields={"world": data.get("world")} if "world" in data else {},
    )


__all__ = [
    "AWAITING_ANSWER",
    "EVENTS",
    "EXECUTE",
    "EventsPage",
    "FINISHED",
    "GoalRun",
    "HOST_ONLY_TOOLS",
    "LOOKUP",
    "MaicraftReply",
    "OBSERVE",
    "PAUSED",
    "PROVIDER",
    "RUNNING",
    "GOAL",
    "doc_key_of",
    "envelope_of",
    "events_page_of",
    "goal_ref_of_task",
    "goal_run_of",
    "goal_status_of",
    "model_view_of",
    "task_id_of_goal",
    "reply_of",
]
