"""问题反馈（minecraft_problem_feedback 工具）的证据模型、记录服务与证据采集。

游戏 Agent 遇到工具或能力层面的问题时自己调工具记下来：她填三项（类型 kind、
想做成什么 intent、实际怎样 observed），程序自动附上证据（最近的工具回执、当时的
任务原话、近期目标的 purpose、位置、运行环境），经 :class:`ProblemFeedbackService`
存进 ``game_problem_feedback`` 表并向事件总线发一条
``game.problem_feedback.recorded``。只落本地库、只发进程内事件，不对外发送。

分工：本模块只收数据——不持有 Minecraft Agent 的任何对象、不 import agent.py；
Agent 侧的采集与接线在 agent.py（回调注入）。
"""

from __future__ import annotations

import json
from typing import (
    Annotated,
    Any,
    Awaitable,
    Callable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Union,
)

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GameProblemFeedbackPayload
from src.modules.logging import get_logger

logger = get_logger("ProblemFeedback")

# 问题类型（与工具参数枚举、事件载荷 Literal 一致）
VALID_KINDS: tuple[str, str] = ("blocked", "unexpected")
# 她填的两项的长度上限（工具参数说明、服务校验、事件口径共用这两个数）
INTENT_MAX_CHARS = 200
OBSERVED_MAX_CHARS = 500

# 工具回执的缩减阈值：序列化前先替换超长字符串值（多半是图片的 base64），
# JSON 文本再按 arguments/result 各自的上限截断
_LONG_STRING_VALUE_LIMIT = 4000
_LONG_STRING_PLACEHOLDER = "<长文本已省略：{n} 字符>"
ARGUMENTS_MAX_CHARS = 1000
RESULT_MAX_CHARS = 3000

# 证据采集的额度：最近回执最多带几条、目标 purpose 最多取几条
RECENT_RECEIPTS_MAX = 6
GOAL_PURPOSE_MAX = 5


# ---------------------------------------------------------------------------
# 证据条目模型（按 type 判别联合；采集时按模型组装，落库与接口返回用同形的字典）
# ---------------------------------------------------------------------------


class ToolReceiptEvidence(BaseModel):
    """一次工具调用的回执（``arguments`` 与 ``result`` 一律是 JSON 文本字符串，截断后仍是合法文本）。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["tool_receipt"]
    tool: str = Field(..., description="工具全名（如 maicraft_execute）")
    arguments: str = Field(..., description="调用参数的 JSON 文本（超上限截断）")
    result: str = Field(..., description="工具回执的 JSON 文本（超上限截断）")
    at_ms: int = Field(..., description="执行时刻（Unix 毫秒）")
    arguments_truncated: bool = Field(default=False, description="arguments 是否被截断")
    result_truncated: bool = Field(default=False, description="result 是否被截断")


class TaskInstructionEvidence(BaseModel):
    """当前任务的原话；自主领航（没有委派任务号）时 ``task_id`` 为 null。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["task_instruction"]
    text: str = Field(..., description="任务原话")
    task_id: Optional[str] = Field(default=None, description="委派任务号；自主领航时为 null")


class GoalPurposeEvidence(BaseModel):
    """一条目标的目的说明，取自最近一条含目标列表的 ``maicraft_goal`` 回执。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["goal_purpose"]
    goal_id: int = Field(..., description="目标编号（Mod 侧）")
    purpose: str = Field(..., description="目标的目的（她当时想做成什么）")
    status: str = Field(default="", description="目标状态（回执没报时为空串）")
    at_ms: int = Field(..., description="所据回执的时刻（Unix 毫秒）")


class SelfStateEvidence(BaseModel):
    """记录那一刻的自身状态（位置与手上拿的），取自 Mod 的 ``observe(what="self")``。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["self_state"]
    x: float = Field(..., description="位置 x")
    y: float = Field(..., description="位置 y")
    z: float = Field(..., description="位置 z")
    dimension: str = Field(..., description="所在维度")
    held_item: Optional[str] = Field(default=None, description="手上拿的物品；空手或 Mod 没报时为 null")
    at_ms: int = Field(..., description="观测时刻（Unix 毫秒）")


class EnvironmentEvidence(BaseModel):
    """记录那一刻两边的代码版本标识（Amaidesu 侧 + 游戏 Mod 侧）。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["environment"]
    amaidesu: str = Field(..., description="Amaidesu 侧代码版本标识（发布版本+提交短哈希）")
    maicraft: str = Field(..., description="游戏 Mod（MaiCraft）侧版本标识；没握上手时为空串")
    at_ms: int = Field(..., description="读取时刻（Unix 毫秒）")


class SnapshotEvidence(BaseModel):
    """画面截图证据，由截图采集步骤写入。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["snapshot"]
    path: str = Field(..., description="截图文件路径")
    width: int = Field(..., description="图宽（像素）")
    height: int = Field(..., description="图高（像素）")
    at_ms: int = Field(..., description="截图时刻（Unix 毫秒）")


Evidence = Annotated[
    Union[
        ToolReceiptEvidence,
        TaskInstructionEvidence,
        GoalPurposeEvidence,
        SelfStateEvidence,
        EnvironmentEvidence,
        SnapshotEvidence,
    ],
    Field(discriminator="type"),
]

_evidence_adapter: TypeAdapter[Any] = TypeAdapter(Evidence)


def validate_evidence(item: Any) -> Any:
    """校验一条证据（不合法抛 ``ValueError``——pydantic 校验错误也是 ValueError），返回模型实例。"""
    return _evidence_adapter.validate_python(item)


# ---------------------------------------------------------------------------
# 工具回执的缩减
# ---------------------------------------------------------------------------


def _replace_long_strings(value: Any) -> Any:
    """递归替换对象里超长字符串值（多半是图片的 base64）为占位文本，其余原样。"""
    if isinstance(value, str):
        if len(value) > _LONG_STRING_VALUE_LIMIT:
            return _LONG_STRING_PLACEHOLDER.format(n=len(value))
        return value
    if isinstance(value, Mapping):
        return {key: _replace_long_strings(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_replace_long_strings(item) for item in value]
    return value


def _json_text_with_limit(value: Any, limit: int) -> tuple[str, bool]:
    """对象序列化成紧凑 JSON 文本；超过上限保留前缀截到上限，并报告是否截断。"""
    text = json.dumps(_replace_long_strings(value), ensure_ascii=False, separators=(",", ":"))
    if len(text) > limit:
        return text[:limit], True
    return text, False


def receipt_evidence_from(receipt: Mapping[str, Any]) -> ToolReceiptEvidence:
    """把一条原始回执 ``{tool, arguments, result, at_ms}`` 缩减成证据条目。"""
    arguments_text, arguments_truncated = _json_text_with_limit(receipt.get("arguments"), ARGUMENTS_MAX_CHARS)
    result_text, result_truncated = _json_text_with_limit(receipt.get("result"), RESULT_MAX_CHARS)
    return ToolReceiptEvidence(
        type="tool_receipt",
        tool=str(receipt.get("tool") or ""),
        arguments=arguments_text,
        result=result_text,
        at_ms=int(receipt.get("at_ms") or 0),
        arguments_truncated=arguments_truncated,
        result_truncated=result_truncated,
    )


# ---------------------------------------------------------------------------
# 记录服务（这条功能唯一的新接缝：校验、落库、发事件）
# ---------------------------------------------------------------------------


class ProblemFeedbackService:
    """问题反馈记录服务：校验她填的三项与证据 → 落库 → 发记录事件。

    构造器注入仓库（``GameProblemFeedbackRepo`` 鸭子类型）、事件总线与时钟；
    只收数据，不持有 Minecraft Agent 的任何对象。
    """

    def __init__(
        self,
        *,
        repo: Any,
        event_bus: EventBus,
        clock_ms: Callable[[], int],
    ) -> None:
        self._repo = repo
        self._event_bus = event_bus
        self._clock_ms = clock_ms

    async def record(
        self,
        *,
        kind: str,
        intent: str,
        observed: str,
        evidence: Sequence[Any],
        source: str = "minecraft",
        live_session_id: Optional[int] = None,
        game: str = "minecraft",
        save_id: str = "",
        save_name: str = "",
        snapshot_taker: Optional[Callable[[int, int], Awaitable[Optional[bytes]]]] = None,
    ) -> int:
        """校验并落库一条问题反馈，返回记录编号；不合法抛 ``ValueError``（工具层兜住）。

        ``snapshot_taker`` 是取当场画面的回调（参数是记录编号与记录时刻，返回图片
        字节；取不到返回 ``None``），由调用方注入——本服务只收数据，不认识游戏 Agent。

        顺序是先落库再取画面：记录一落库就不会丢；画面是锦上添花，取画面或存画面
        任何一步出错都只是"这条记录没有画面"，记日志照常发事件。事件的
        ``has_snapshot`` 按最终有没有附上画面计算，反映记录的最终状态。
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"kind 必须是 {' 或 '.join(VALID_KINDS)}，收到 {kind!r}")
        intent = intent.strip()
        observed = observed.strip()
        if not intent:
            raise ValueError("intent 不能为空：写清你当时想做成什么")
        if len(intent) > INTENT_MAX_CHARS:
            raise ValueError(f"intent 超过 {INTENT_MAX_CHARS} 字上限（本次 {len(intent)} 字）")
        if not observed:
            raise ValueError("observed 不能为空：写清实际怎样、和预期差在哪")
        if len(observed) > OBSERVED_MAX_CHARS:
            raise ValueError(f"observed 超过 {OBSERVED_MAX_CHARS} 字上限（本次 {len(observed)} 字）")

        validated = [validate_evidence(item) for item in evidence]
        evidence_dicts = [item.model_dump(mode="json") for item in validated]

        created_at_ms = int(self._clock_ms())
        feedback_id = await self._repo.create_feedback(
            game=game,
            source=source,
            kind=kind,
            intent=intent,
            observed=observed,
            evidence=evidence_dicts,
            save_id=save_id,
            save_name=save_name,
            live_session_id=live_session_id,
            created_at_ms=created_at_ms,
        )

        has_snapshot = False
        if snapshot_taker is not None:
            image: Optional[bytes] = None
            try:
                image = await snapshot_taker(feedback_id, created_at_ms)
            except Exception as exc:  # noqa: BLE001 - 截图失败只是这条记录没有画面
                logger.warning(f"问题反馈 #{feedback_id} 的当场截图失败，这条记录不带画面", exc=exc)
            if image:
                try:
                    await self._repo.attach_snapshot(feedback_id, created_at_ms, image)
                    has_snapshot = True
                except Exception as exc:  # noqa: BLE001 - 存画面失败只是这条记录没有画面
                    logger.warning(f"问题反馈 #{feedback_id} 的截图落盘失败，这条记录不带画面", exc=exc)

        payload = GameProblemFeedbackPayload(
            game=game,
            feedback_id=feedback_id,
            kind=kind,  # type: ignore[arg-type]  # 上方已校验只可能是两种字面量
            intent=intent,
            observed=observed,
            has_snapshot=has_snapshot or any(item.type == "snapshot" for item in validated),
            timestamp_ms=created_at_ms,
        )
        await self._event_bus.emit(CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED, payload, source=source)
        return feedback_id


# ---------------------------------------------------------------------------
# 证据采集（游戏 Agent 一侧：拿到数据再交给记录服务）
# ---------------------------------------------------------------------------


class ProblemFeedbackEvidenceCollector:
    """记录那一刻的证据采集：环境、任务原话、最近回执、目标 purpose、自身状态。

    全部数据源经构造器注入回调；任何一类证据的采集出错只影响这一类——记日志、
    跳过，不让整次记录失败。
    """

    def __init__(
        self,
        *,
        recent_receipts: Callable[[], Sequence[Mapping[str, Any]]],
        current_task: Callable[[], Optional[tuple[str, Optional[str]]]],
        observe_self: Callable[[], Awaitable[Optional[Mapping[str, Any]]]],
        code_version: Callable[[], str],
        mod_version: Callable[[], str],
        clock_ms: Callable[[], int],
    ) -> None:
        self._recent_receipts = recent_receipts
        self._current_task = current_task
        self._observe_self = observe_self
        self._code_version = code_version
        self._mod_version = mod_version
        self._clock_ms = clock_ms

    async def collect(self) -> List[Any]:
        """按固定顺序采集证据：environment、task_instruction、回执、goal_purpose、self_state。"""
        now_ms = int(self._clock_ms())
        evidence: List[Any] = []

        try:
            evidence.append(
                EnvironmentEvidence(
                    type="environment",
                    amaidesu=self._code_version(),
                    maicraft=self._mod_version(),
                    at_ms=now_ms,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 单类证据失败不挡整次记录
            logger.warning("问题反馈证据 environment 采集失败，跳过", exc=exc)

        try:
            task = self._current_task()
            if task is not None:
                text, task_id = task
                evidence.append(TaskInstructionEvidence(type="task_instruction", text=text, task_id=task_id))
        except Exception as exc:  # noqa: BLE001 - 单类证据失败不挡整次记录
            logger.warning("问题反馈证据 task_instruction 采集失败，跳过", exc=exc)

        receipts: List[Mapping[str, Any]] = []
        try:
            receipts = list(self._recent_receipts())[-RECENT_RECEIPTS_MAX:]
        except Exception as exc:  # noqa: BLE001 - 单类证据失败不挡整次记录
            logger.warning("问题反馈证据 tool_receipt 采集失败，跳过", exc=exc)
        for receipt in receipts:
            try:
                evidence.append(receipt_evidence_from(receipt))
            except Exception as exc:  # noqa: BLE001 - 单条回执失败不挡其余
                logger.warning("问题反馈证据单条回执缩减失败，跳过", exc=exc)

        try:
            evidence.extend(self._goal_purposes(reversed(receipts)))
        except Exception as exc:  # noqa: BLE001 - 单类证据失败不挡整次记录
            logger.warning("问题反馈证据 goal_purpose 采集失败，跳过", exc=exc)

        try:
            self_state = self._self_state(await self._observe_self(), now_ms=now_ms)
            if self_state is not None:
                evidence.append(self_state)
        except Exception as exc:  # noqa: BLE001 - 单类证据失败不挡整次记录
            logger.warning("问题反馈证据 self_state 采集失败，跳过", exc=exc)

        return evidence

    def _goal_purposes(self, receipts_newest_first: Any) -> List[GoalPurposeEvidence]:
        """从新到旧找第一条能解出目标列表的 ``maicraft_goal`` 回执，取至多 5 条有 purpose 的目标。"""
        for receipt in receipts_newest_first:
            if not str(receipt.get("tool") or "").startswith("maicraft_goal"):
                continue
            purposes = self._purpose_entries(receipt)
            if purposes:
                return purposes
        return []

    def _purpose_entries(self, receipt: Mapping[str, Any]) -> List[GoalPurposeEvidence]:
        """一条回执里能解出的目标 purpose 条目；解不出（没有目标列表）返回空列表。"""
        result = receipt.get("result") if isinstance(receipt.get("result"), Mapping) else {}
        data = result.get("data") if isinstance(result.get("data"), Mapping) else {}
        goals = data.get("goals")
        if not isinstance(goals, list):
            return []
        at_ms = int(receipt.get("at_ms") or 0)
        entries: List[GoalPurposeEvidence] = []
        for goal in goals:
            if not isinstance(goal, Mapping):
                continue
            purpose = str(goal.get("purpose") or "").strip()
            if not purpose:
                continue
            goal_id = goal.get("goal_id")
            if not isinstance(goal_id, int) or isinstance(goal_id, bool):
                continue
            entries.append(
                GoalPurposeEvidence(
                    type="goal_purpose",
                    goal_id=goal_id,
                    purpose=purpose,
                    status=str(goal.get("status") or ""),
                    at_ms=at_ms,
                )
            )
            if len(entries) >= GOAL_PURPOSE_MAX:
                break
        return entries

    def _self_state(self, data: Optional[Mapping[str, Any]], *, now_ms: int) -> Optional[SelfStateEvidence]:
        """``observe(what="self")`` 的回复 → 自身状态证据；没读到位置时不带这一类。"""
        if not isinstance(data, Mapping):
            return None
        position = data.get("position") if isinstance(data.get("position"), Mapping) else {}
        x, y, z = position.get("x"), position.get("y"), position.get("z")
        dimension = str(position.get("dimension") or "")
        if dimension == "" or not all(
            isinstance(value, (int, float)) and not isinstance(value, bool) for value in (x, y, z)
        ):
            return None
        held = data.get("held")
        held_item = str(held) if isinstance(held, str) and held else None
        return SelfStateEvidence(
            type="self_state",
            x=float(x),
            y=float(y),
            z=float(z),
            dimension=dimension,
            held_item=held_item,
            at_ms=now_ms,
        )


__all__ = [
    "ARGUMENTS_MAX_CHARS",
    "GOAL_PURPOSE_MAX",
    "INTENT_MAX_CHARS",
    "OBSERVED_MAX_CHARS",
    "RECENT_RECEIPTS_MAX",
    "RESULT_MAX_CHARS",
    "VALID_KINDS",
    "EnvironmentEvidence",
    "GoalPurposeEvidence",
    "ProblemFeedbackEvidenceCollector",
    "ProblemFeedbackService",
    "SelfStateEvidence",
    "SnapshotEvidence",
    "TaskInstructionEvidence",
    "ToolReceiptEvidence",
    "receipt_evidence_from",
    "validate_evidence",
]
