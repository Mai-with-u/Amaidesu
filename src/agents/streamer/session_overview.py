"""场次概览与场次标题：下播后给这一场写一段"发生了什么"，并把概览压成一句标题。

与下播整理（``memory/settle.py``）是两回事：

- 整理写的是跨场记忆——承诺表与场次档案行，那是要进主播记忆、要在下次开播被
  想起的，模型写错要有人纠错；
- 这里只写 ``live_sessions.overview`` 一列：给人快速回看与查找这场的内容。
  不进任何记忆表，不进回忆索引，主播说话时看不到它。

概览写完后再把概览压成一句标题覆盖 ``live_sessions.title``：标题是比概览更短的
一句话，给运营者在场次列表里一眼认出这一场。覆盖只发生在下播收尾这一次。

原料是后台循环本来就在写的窗口摘要（``timeline_summary``，每分钟一段"观众在聊
什么"）、游戏里程碑事件（``game_events``），以及游戏工作文档里她收工时的待办清单
终态（``game_work_docs``）。前两样不含观众昵称；待办清单来自工作文档表，已请求遗忘
的昵称在下播清理时从该表源头上擦除，因此同样不依赖遮名集合，可以排在下播清理之后跑。

失败只记日志：概览缺了不影响任何记忆表，也不挡下一场的开场。
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Callable, List, Optional, Sequence, Tuple

from src.modules.background import BackgroundTaskRegistry
from src.modules.logging import get_logger
from src.modules.prompts import PromptManager
from src.modules.storage.models.sessions import LiveSession
from src.modules.storage.models.topics import TimelineSummaryEntry
from src.modules.storage.repos.events import OVERVIEW_HIGH_SIGNAL_EVENT_TYPES, TASK_SUCCEEDED_EVENT, sample_game_events
from src.modules.storage.delivery_evidence import counted_receipt, has_failed_word
from src.modules.storage.evidence import asserted_claim_clauses, has_positive_match, meaningful_tokens
from src.modules.storage.task_summary import split_task_summary
from src.modules.utils.time_utils import now_ms

logger = get_logger("SessionOverviewWriter")

# 用途 profile：与后台摘要同一个（短文本生成；不新增 profile，不动配置里的封闭集合）
_OVERVIEW_PROFILE = "summary"

# 标题与概览同用短文本生成档位
_TITLE_PROFILE = "summary"

# 系统提示词模板名（src/agents/streamer/prompts/session_overview_system.md）
_OVERVIEW_TEMPLATE = "session_overview_system"

# 标题的系统提示词模板名（src/agents/streamer/prompts/session_title_system.md）
_TITLE_TEMPLATE = "session_title_system"

# 窗口摘要取多少段（每段一分钟，一场三小时约 180 段）
_SUMMARY_SEGMENTS_MAX = 600

# 本场成果段头（材料来源=游戏工作文档里她收工时的待办清单终态）
_TODO_OUTCOMES_HEADER = "【本场成果（她收工时的待办清单）】"
# 待办状态的前置标记（纯文本；未知状态按未开始处理，不夸大成果）
_TODO_STATUS_MARKS = {"done": "[已完成]", "in_progress": "[进行中]", "pending": "[未开始]"}
# 成果段里 done 排最前、进行中次之、未开始殿后；同组内保持库内原序
_TODO_STATUS_ORDER = {"done": 0, "in_progress": 1, "pending": 2}

# 场次概览注入的游戏事件上限（跨全时段分阶段抽样后的条数，兼顾前中后段主线与输入预算）
_GAME_EVENTS_MAX = 120
# 兼容未实现分桶采样读口的仓储桩时，按较大上限读取后再本地分阶段采样
_GAME_EVENTS_FALLBACK_SCAN = 500

# 任务面板里的任务名（与整理任务区分开）
_TASK_ID_PREFIX = "session-overview"

# 概览最长字数（给人快速扫读，不写成多段流水账）
_OVERVIEW_MAX_CHARS = 320
_OVERVIEW_HEADING_RE = re.compile(r"^\s*#{1,6}\s*[^\n]*\n+")
_OVERVIEW_PREFIX_RE = re.compile(r"^\s*(?:场次概览|本场概览|直播概览|概览|概括)\s*[：:]\s*")

# 标题最长字数（标题是场次列表里一眼扫读的短句，比概览更短）
_TITLE_MAX_CHARS = 24
# 标题行首的外壳前缀（模型偶尔会带上"标题："）
_TITLE_PREFIX_RE = re.compile(r"^\s*(?:场次标题|标题)\s*[：:]\s*")
# 标题超长时的回退截断点（中英文逗号、顿号、分号、冒号与空格）
_TITLE_SEPARATORS = ("，", "、", "；", "：", ",", ";", " ")
_FINAL_FACTS_MAX = 12
_FINAL_FACT_HINT_RE = re.compile(
    r"拿到|获得|压出|炼出|烧出|做成|做完|建成|搭起|接通|连通|找到|存进|放进|完成|做好|烤好|取出|新增|已有|转起来|运行"
)
_FINAL_FACT_INVALIDATION_RE = re.compile(
    r"拆掉|拆除|拆了|破坏|打碎|移走|移除|丢失|丢掉|丢弃|耗尽|用完|消耗完|断开|断掉|停转|停止运行|失效|取消|作废|坏了|没了"
)


def _sanitize_overview(text: str) -> str:
    """清洗概览外壳并收口到紧凑篇幅：剥去标题前缀与成对引号、折叠多余空行、超限按句末标点回退截断。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _OVERVIEW_HEADING_RE.sub("", cleaned).strip()
    for _ in range(2):
        for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」")):
            if len(cleaned) >= 2 and cleaned.startswith(left) and cleaned.endswith(right):
                cleaned = cleaned[1:-1].strip()
        cleaned = _OVERVIEW_HEADING_RE.sub("", cleaned).strip()
        cleaned = _OVERVIEW_PREFIX_RE.sub("", cleaned).strip()
    lines = [" ".join(line.split()) for line in cleaned.splitlines() if line.strip()]
    cleaned = "\n\n".join(lines).strip()
    if len(cleaned) <= _OVERVIEW_MAX_CHARS:
        return cleaned
    window = cleaned[:_OVERVIEW_MAX_CHARS]
    pos = max(window.rfind(mark) for mark in ("。", "！", "？"))
    if pos > 0:
        return window[: pos + 1].rstrip()
    return f"{cleaned[: _OVERVIEW_MAX_CHARS - 1].rstrip()}…"


def _sanitize_title(text: str) -> str:
    """清洗标题外壳并收口到短句：只取第一行，剥掉包裹引号、"标题："前缀与句末标点，超长时按分隔符回退截断。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    lines = [" ".join(line.split()) for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return ""
    cleaned = lines[0].lstrip("#").strip()
    for _ in range(2):
        for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("《", "》")):
            if len(cleaned) >= 2 and cleaned.startswith(left) and cleaned.endswith(right):
                cleaned = cleaned[1:-1].strip()
        cleaned = _TITLE_PREFIX_RE.sub("", cleaned).strip()
        cleaned = cleaned.rstrip("。！!").strip()
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= _TITLE_MAX_CHARS:
        return cleaned
    window = cleaned[:_TITLE_MAX_CHARS]
    pos = max(window.rfind(mark) for mark in _TITLE_SEPARATORS)
    if pos >= 8:
        return window[:pos].strip()
    return window


def _task_id(live_session_id: int) -> str:
    return f"{_TASK_ID_PREFIX}-{live_session_id}"


def _final_state_facts(events: Sequence[Any], delegations: Sequence[Any]) -> List[str]:
    """抽取最终可核实的成功事实：过滤被否定或后来被明确拆除/失效的旧成功状态。"""
    rows: List[Tuple[int, int, str]] = []
    for idx, event in enumerate(events or ()):
        event_type = str(getattr(event, "event_type", "") or "")
        msg = " ".join(str(getattr(event, "message", "") or "").split())
        if not msg or has_failed_word(msg):
            continue
        if not any(has_positive_match(_FINAL_FACT_HINT_RE, clause) for clause in asserted_claim_clauses(msg)):
            continue
        if event_type == TASK_SUCCEEDED_EVENT:
            result, _ = split_task_summary(msg)
            if not counted_receipt(result) and not any(
                has_positive_match(_FINAL_FACT_HINT_RE, clause) for clause in asserted_claim_clauses(result)
            ):
                continue
            label = msg if msg.startswith(("完成", "交付", "委派")) else f"完成：{msg}"
        elif event_type in ("milestone", "item_delivery"):
            label = msg
        else:
            continue
        rows.append((int(getattr(event, "timestamp_ms", 0) or 0), idx, label))
    base = len(rows)
    report_messages = [
        " ".join(str(getattr(item, "message", "") or "").split())
        for item in events or ()
        if str(getattr(item, "event_type", "") or "") == "report"
    ]
    for offset, item in enumerate(delegations or ()):
        summary = " ".join(str(getattr(item, "summary", "") or "").split()).removeprefix("delivery:").strip()
        if not summary:
            continue
        if any(summary == rep or (len(summary) >= 6 and summary in rep) for rep in report_messages):
            continue
        instruction = " ".join(str(getattr(item, "instruction", "") or "").split())
        label = f"委派完成「{instruction}」：{summary}" if instruction else f"委派完成：{summary}"
        rows.append((int(getattr(item, "ended_ms", 0) or 0), base + offset, label))
    rows.sort(key=lambda row: (row[0], row[1]))
    invalidations: List[Tuple[int, set[str]]] = []
    for event in events or ():
        msg = " ".join(str(getattr(event, "message", "") or "").split())
        if not msg or not any(
            has_positive_match(_FINAL_FACT_INVALIDATION_RE, clause) for clause in asserted_claim_clauses(msg)
        ):
            continue
        tokens = meaningful_tokens(msg)
        if tokens:
            invalidations.append((int(getattr(event, "timestamp_ms", 0) or 0), tokens))
    unique: List[str] = []
    seen: set[str] = set()
    for ts, _, label in rows:
        fact_tokens = meaningful_tokens(label)
        if fact_tokens and any(inv_ts >= ts and fact_tokens & inv_tokens for inv_ts, inv_tokens in invalidations):
            continue
        if label in seen:
            continue
        seen.add(label)
        unique.append(f"{_format_clock(ts)} {label}")
    return unique[-_FINAL_FACTS_MAX:]


def _format_clock(ms: int) -> str:
    """毫秒 → HH:MM（本地时区）。"""
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M")


def _format_day_clock(ms: int) -> str:
    """毫秒 → MM-DD HH:MM（本地时区）。"""
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M")


class SessionOverviewWriter:
    """下播后给一场写一句概览：取料 → 一次模型调用 → 写 ``live_sessions.overview``；再把概览压成一句标题覆盖 ``live_sessions.title``。"""

    def __init__(
        self,
        *,
        sessions_repo: Any,
        topic_repo: Any,
        event_repo: Optional[Any] = None,
        work_docs_repo: Optional[Any] = None,
        llm_service: Any,
        prompt_manager: PromptManager,
        task_registry: Optional[BackgroundTaskRegistry] = None,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        """仓储、模型与提示词由主播 Agent 构造时注入。

        event_repo 缺失时原料里没有游戏这一路，概览只按话题摘要写；work_docs_repo
        缺失时原料里没有本场成果段，概览照常生成；task_registry 是后台任务登记处
        （缺省 None 时概览不在任务面板里显示，其余行为一致）。
        """
        self._sessions = sessions_repo
        self._topics = topic_repo
        self._events = event_repo
        self._work_docs = work_docs_repo
        self._llm = llm_service
        self._prompt_manager = prompt_manager
        self._task_registry = task_registry
        self._clock = clock

    # ------------------------------------------------------------------
    # 对外
    # ------------------------------------------------------------------

    async def write_overview(self, live_session_id: int) -> bool:
        """给这一场写概览，并接着把概览压成一句标题覆盖原标题；成功返回 True（没料可写或失败返回 False）。"""
        session = await self._sessions.get_live_session(live_session_id=live_session_id)
        if session is None:
            return False
        summaries = await self._topics.list_session_summaries(
            live_session_id=live_session_id, limit=_SUMMARY_SEGMENTS_MAX
        )
        events = await self._load_game_events(live_session_id)
        delegations = await self._load_succeeded_delegations(live_session_id)
        outcomes = await self._load_todo_outcomes(live_session_id)
        if not summaries and not events and not delegations:
            # 没有话题摘要也没有游戏事实记录：这场没留下可概括的东西，不白花一次模型调用
            return False

        if self._task_registry is not None:
            await self._task_registry.begin(
                _task_id(live_session_id), f"场次概览 #{live_session_id}", progress_text="取料中"
            )
        try:
            prompt = self._build_prompt(session, summaries, events, delegations, outcomes)
            system = self._prompt_manager.render(_OVERVIEW_TEMPLATE)
            response = await self._llm.generate(prompt, profile=_OVERVIEW_PROFILE, system=system)
            content = getattr(response, "content", None)
            if not getattr(response, "ok", False) or not content:
                raise RuntimeError("模型调用失败或返回空内容")
            overview = _sanitize_overview(str(content))
            if not overview:
                raise RuntimeError("模型返回空概览")
            written = await self._sessions.update_live_session_overview(
                live_session_id=live_session_id, overview=overview, updated_at_ms=int(self._clock())
            )
            if not written:
                raise RuntimeError("场次行已不在，写概览没落处")
            await self._write_title(live_session_id, overview, events, delegations)
        except Exception as exc:  # noqa: BLE001 - 概览失败只记日志，不牵连任何记忆表
            if self._task_registry is not None:
                await self._task_registry.finish(_task_id(live_session_id), success=False, failure_reason=str(exc))
            raise
        if self._task_registry is not None:
            await self._task_registry.finish(_task_id(live_session_id), success=True)
        return True

    # ------------------------------------------------------------------
    # 写标题
    # ------------------------------------------------------------------

    async def _write_title(
        self, live_session_id: int, overview: str, events: List[Any], delegations: Sequence[Any] = ()
    ) -> None:
        """把已写好的概览压成一句标题，覆盖这场原有的标题；失败只记日志，概览与收尾链不受影响。"""
        try:
            if self._task_registry is not None:
                await self._task_registry.update(_task_id(live_session_id), "起标题中")
            system = self._prompt_manager.render(_TITLE_TEMPLATE)
            prompt = f"这场直播的概览：\n{overview}"
            final_facts = _final_state_facts(events, delegations)
            if final_facts:
                prompt += "\n\n【已核实的最终状态（按时间；优先于早先失败尝试与中途计划）】\n" + "\n".join(final_facts)
            response = await self._llm.generate(prompt, profile=_TITLE_PROFILE, system=system)
            content = getattr(response, "content", None)
            if not getattr(response, "ok", False) or not content:
                raise RuntimeError("模型调用失败或返回空内容")
            title = _sanitize_title(str(content))
            if not title:
                logger.info(f"场次 {live_session_id} 的标题洗出来是空的，保留原标题")
                return
            written = await self._sessions.update_live_session_title(
                live_session_id=live_session_id, title=title, updated_at_ms=int(self._clock())
            )
            if not written:
                raise RuntimeError("场次行已不在，写标题没落处")
            logger.info(f"场次 {live_session_id} 的标题已写入：{title}")
        except Exception as exc:  # noqa: BLE001 - 标题失败只记日志，概览已经落库
            logger.warning(f"场次 {live_session_id} 的标题没写成（保留原标题）: {exc}", exc=True)

    # ------------------------------------------------------------------
    # 取料与拼装
    # ------------------------------------------------------------------

    async def _load_game_events(self, live_session_id: int) -> List[Any]:
        """跨全时段分阶段读取游戏事件，避免长场次前半段主线被只取末尾事件截断。"""
        if self._events is None:
            return []
        try:
            sampled_fn = getattr(self._events, "list_session_game_events_sampled", None)
            if callable(sampled_fn):
                return list(
                    await sampled_fn(
                        live_session_id=live_session_id,
                        limit=_GAME_EVENTS_MAX,
                        high_signal_types=OVERVIEW_HIGH_SIGNAL_EVENT_TYPES,
                    )
                )
            rows = list(
                await self._events.list_session_game_events(
                    live_session_id=live_session_id,
                    limit=_GAME_EVENTS_FALLBACK_SCAN,
                )
            )
            return sample_game_events(
                rows,
                limit=_GAME_EVENTS_MAX,
                high_signal_types=OVERVIEW_HIGH_SIGNAL_EVENT_TYPES,
            )
        except Exception as exc:  # noqa: BLE001 - 少了游戏这一路就只按话题摘要写
            logger.warning(f"场次 #{live_session_id} 读取游戏事件失败，概览将只按话题摘要生成: {exc}", exc=True)
            return []

    async def _load_succeeded_delegations(self, live_session_id: int) -> List[Any]:
        """读取本场成功交付的委派终态记录，补足概览事实源中缺失的完成结果。"""
        if self._events is None:
            return []
        list_fn = getattr(self._events, "list_session_delegations", None)
        if not callable(list_fn):
            return []
        try:
            records = await list_fn(live_session_id=live_session_id)
        except Exception as exc:  # noqa: BLE001 - 委派读不到时只按游戏事件与话题摘要生成概览
            logger.warning(f"场次 #{live_session_id} 读取委派交付记录失败，概览将跳过委派项: {exc}", exc=True)
            return []
        return [
            item
            for item in records
            if str(getattr(item, "status", "") or "") == "succeeded" and int(getattr(item, "ended_ms", 0) or 0) > 0
        ]

    async def _load_todo_outcomes(self, live_session_id: int) -> str:
        """读取她收工时的待办清单终态，排成本场成果段材料；拿不到时返回空串（材料里就没有这一段）。

        存档按这一场记下的存档段解析；只认"最后写它的场次就是本场"的记录，这样清单才是
        本场收工时的样子。别的场次后来写过、没写过待办、仓储缺失或读取失败都不带段，
        概览照常生成。
        """
        if self._work_docs is None or self._events is None:
            return ""
        spans_fn = getattr(self._events, "list_session_save_spans", None)
        if not callable(spans_fn):
            return ""
        try:
            spans = await spans_fn(live_session_id=live_session_id)
        except Exception as exc:  # noqa: BLE001 - 解析不出本场存档就只少成果段，不牵连概览
            logger.debug(f"场次 #{live_session_id} 读取存档段失败，概览材料不带本场成果段: {exc}", exc=True)
            return ""
        pairs = {(str(span.game), str(span.save_id)) for span in spans if str(span.game) and str(span.save_id)}
        latest: Optional[Any] = None
        for game, save_id in sorted(pairs):
            try:
                record = await self._work_docs.get_work_docs(game=game, save_id=save_id)
            except Exception as exc:  # noqa: BLE001 - 这份文档读不到就跳过这个存档，不牵连概览
                logger.warning(
                    f"场次 #{live_session_id} 读取 {game} 存档 {save_id!r} 的工作文档失败，成果段跳过该存档: {exc}",
                    exc=True,
                )
                continue
            if record is None:
                continue
            if record.updated_session_id != live_session_id:
                logger.debug(
                    f"场次 #{live_session_id} 的 {game} 存档 {save_id!r} 工作文档不是本场最后写的，成果段跳过该存档"
                )
                continue
            if latest is None or int(record.updated_at_ms or 0) >= int(latest.updated_at_ms or 0):
                latest = record
        if latest is None:
            return ""
        todos = [item for item in (latest.todos or ()) if str(item.get("content", "")).strip()]
        if not todos:
            return ""
        ordered = sorted(
            todos,
            key=lambda item: _TODO_STATUS_ORDER.get(str(item.get("status", "pending")), len(_TODO_STATUS_ORDER)),
        )
        lines = [
            f"{_TODO_STATUS_MARKS.get(str(item.get('status', 'pending')), '[未开始]')}"
            f" {' '.join(str(item.get('content', '')).split())}"
            for item in ordered
        ]
        return _TODO_OUTCOMES_HEADER + "\n" + "\n".join(lines)

    def _build_prompt(
        self,
        session: LiveSession,
        summaries: List[TimelineSummaryEntry],
        events: List[Any],
        delegations: Optional[List[Any]] = None,
        outcomes: str = "",
    ) -> str:
        """把这一场的原料拼成给模型的一段话（昵称层面的约定见模块说明）。"""
        parts: List[str] = []
        started = _format_day_clock(int(session.started_at_ms))
        if session.ended_at_ms is not None:
            ended = _format_day_clock(int(session.ended_at_ms))
            duration_ms = int(session.ended_at_ms) - int(session.started_at_ms)
            parts.append(f"【这场的基本情况】\n开播 {started}，下播 {ended}，时长约 {duration_ms // 60000} 分钟。")
        else:
            parts.append(f"【这场的基本情况】\n开播 {started}，还没下播。")

        if summaries:
            lines = [f"{_format_clock(int(item.end_ms))} {item.summary}" for item in summaries if item.summary]
            parts.append("【按时间顺序的观众话题摘要】\n" + "\n".join(lines))

        # 成果段排前面：她先读到这份收工时自己核对过的终态，再看可能被采样稀释的事件流，
        # 避免把已跑通的成果写反
        if outcomes:
            parts.append(outcomes)

        # 合并游戏进展事件与成功交付的委派终态按时间正序排列，避免只看到失败里程碑而把已跑通的成果写反
        game_items: List[Tuple[int, int, str]] = []
        report_messages: List[str] = []
        for idx, event in enumerate(events):
            ts = int(getattr(event, "timestamp_ms", 0) or 0)
            event_type = str(getattr(event, "event_type", "") or "")
            msg = " ".join(str(getattr(event, "message", "") or "").split()) or event_type
            if event_type == "report":
                report_messages.append(msg)
            if event_type == TASK_SUCCEEDED_EVENT and not msg.startswith(("完成", "交付", "委派")):
                line_text = f"完成：{msg}"
            else:
                line_text = msg
            game_items.append((ts, idx, f"{_format_clock(ts)} {line_text}"))

        base_order = len(game_items)
        for offset, item in enumerate(delegations or ()):
            ended_ms = int(getattr(item, "ended_ms", 0) or 0)
            instruction = " ".join(str(getattr(item, "instruction", "") or "").split())
            summary = " ".join(str(getattr(item, "summary", "") or "").split()).removeprefix("delivery:").strip()
            # 过短的委派摘要容易被无关 report 误子串命中：仅完全相等或长度至少 6 字时才按子串去重
            if summary and any(summary == rep or (len(summary) >= 6 and summary in rep) for rep in report_messages):
                continue
            if instruction and summary:
                text = f"委派完成「{instruction}」：{summary}"
            elif summary:
                text = f"委派完成：{summary}"
            elif instruction:
                text = f"委派完成「{instruction}」"
            else:
                continue
            game_items.append((ended_ms, base_order + offset, f"{_format_clock(ended_ms)} {text}"))

        if game_items:
            game_items.sort(key=lambda entry: (entry[0], entry[1]))
            parts.append("【游戏里发生的事】\n" + "\n".join(line for _, _, line in game_items))
        final_facts = _final_state_facts(events, delegations or ())
        if final_facts:
            parts.append("【已核实的最终状态（按时间；优先于早先失败尝试与中途计划）】\n" + "\n".join(final_facts))
        return "\n\n".join(parts)


__all__ = ["SessionOverviewWriter"]
