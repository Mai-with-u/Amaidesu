"""场次复盘聚合服务

把复盘单场的机械聚合代码化：库表计数（live_chat / gifts / super_chats /
viewer_visits / game_events / tool_calls）、LLM 请求统计窗口切片（llm_requests
统计列）、诊断事件流按事件名常量过滤后的决策分布、任务终态账目、语音链路
健康与游戏身体事件计数。纯计算 + 仓储读取编排，不含 HTTP 语义；全部指标来自
结构化数据，不做日志文本匹配。

对照分节（compare）走轻量逐场路径：只出头行指标（发言/弹幕/决策/游戏
事件/费用/失败/慢调用/缓存命中率），不对每场跑全量聚合。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol, Sequence, Tuple

from src.modules.dashboard.schemas.review import (
    CompareMetricsItem,
    DecisionLatency,
    GameEventItem,
    InputTokenPoint,
    InputTokenSeries,
    LLMDomainStats,
    ReviewChips,
    ReviewCompare,
    ReviewDecisions,
    ReviewGame,
    ReviewGaps,
    ReviewLLM,
    ReviewSessionBrief,
    ReviewSpeech,
    ReviewTasks,
    ReviewTts,
    ReviewToolItem,
    ReviewToolSideStats,
    ReviewTools,
    ReviewViewers,
    SessionReviewResponse,
    SpeechGap,
    TTSLatency,
    ViewerSpeakerItem,
)
from src.modules.dashboard.services.llm_stats import cache_hit_rate
from src.modules.dashboard.services.session_events import SessionEventReader
from src.modules.events.names import CoreEvents
from src.modules.logging import get_logger
from src.modules.storage.models.chat import SessionSpeaker, SessionSpeechMoment
from src.modules.storage.models.events import GameEventRecord, GameEventTypeCount
from src.modules.storage.repos.tool_calls import ToolCallRepo
from src.modules.tools.tasks import TERMINAL_TASK_STATES
from src.modules.types.currency import to_cny

if TYPE_CHECKING:
    from src.modules.events.event_history import EventRecord
    from src.modules.storage.repos.viewers import ViewerRepo

logger = get_logger("SessionReviewService")

# 单笔输入 tokens 图单 profile 采样点上限：超限按等步长抽样保形（一场数千笔
# 请求时折线形状不变，载荷可控）
_MAX_INPUT_TOKEN_POINTS = 2_000

# 游戏明细单场返回上限（超出截断并以 truncated 标记）
_MAX_GAME_ITEMS = 100

# 发言空窗段阈值与列表上限（count 始终为全量）
_GAP_THRESHOLD_MS = 60_000
_MAX_GAP_SEGMENTS = 200

# 对照分布的场次上限：当前场 + 最多 9 场先前正式已结束场
_COMPARE_SESSION_LIMIT = 9

# 任务失败原因归组的文案截断长度（摘要可能很长，归组只需前段）
_FAILURE_REASON_MAX_LEN = 120

# 任务终态快照里"部分达成"的标记值（执行侧 result_status：done/partial/failed/cancelled）
_PARTIAL_RESULT_STATUS = "partial"

# 失败原因分布里无原因信息的兜底归组键
_FAILURE_REASON_UNKNOWN = "未知"


class ChatReviewReader(Protocol):
    """复盘聚合需要的对话侧读口：``ChatRepo`` 满足它，测试可换内存假件。"""

    async def summarize_sessions(self, *, live_session_ids: List[int]) -> Dict[str, Any]: ...

    async def list_assistant_speech_by_session(self, *, live_session_ids: List[int]) -> List[SessionSpeechMoment]: ...

    async def count_danmaku_by_session(self, *, live_session_ids: List[int]) -> Dict[int, int]: ...

    async def count_session_viewer_cohorts(self, *, live_session_id: int, started_at_ms: int) -> Dict[str, int]: ...

    async def list_session_speakers(self, *, live_session_id: int, limit: int = ...) -> List[SessionSpeaker]: ...


class LLMReviewStatsReader(Protocol):
    """复盘聚合需要的 LLM 统计读口：``LLMRepo`` 满足它，测试可换内存假件。"""

    async def review_window_stats(
        self,
        *,
        windows: List[Tuple[int, int]],
        slow_thresholds: Optional[Dict[str, int]] = ...,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]: ...

    async def review_session_stats(
        self,
        *,
        live_session_ids: List[int],
        slow_thresholds: Optional[Dict[str, int]] = ...,
    ) -> Dict[int, Dict[str, Any]]: ...


class GameEventReviewReader(Protocol):
    """复盘聚合需要的游戏事件读口：``EventRepo`` 满足它，测试可换内存假件。"""

    async def count_game_events_by_type(self, *, live_session_ids: List[int]) -> List[GameEventTypeCount]: ...

    async def list_session_game_events(self, *, live_session_id: int, limit: int = ...) -> List[GameEventRecord]: ...

    async def count_game_events_by_session(self, *, live_session_ids: Sequence[int]) -> Dict[int, int]: ...


def percentile(sorted_values: Sequence[float], q: float) -> Optional[float]:
    """升序样本的 q 分位（0<=q<=1，线性插值）；空样本返回 None。"""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    frac = pos - low
    return float(sorted_values[low]) * (1 - frac) + float(sorted_values[high]) * frac


def longest_silence(speech_ts: Sequence[int], start_ms: int, end_ms: int) -> Tuple[int, Optional[int]]:
    """最长沉默（毫秒）与其起点：相邻发言时刻的最大间隔，场次首尾计入边界。

    场内零发言时整场时长即沉默（起点=场次开始）；单点发言时取两端到边界的
    较大者。沉默起点 = 区间左端（上一条发言或场次开始），供复盘页跳转回看。
    """
    if end_ms <= start_ms:
        return 0, None
    bounds = [start_ms, *sorted(speech_ts), end_ms]
    best_gap = 0
    best_start: Optional[int] = None
    for a, b in zip(bounds, bounds[1:], strict=False):
        if b - a > best_gap:
            best_gap = b - a
            best_start = a
    return best_gap, best_start


def longest_silence_ms(speech_ts: Sequence[int], start_ms: int, end_ms: int) -> int:
    """最长沉默（毫秒）：相邻发言时刻的最大间隔，场次首尾计入边界。"""
    return longest_silence(speech_ts, start_ms, end_ms)[0]


def speech_gaps(speech_ts: Sequence[int], threshold_ms: int = _GAP_THRESHOLD_MS) -> List[SpeechGap]:
    """发言空窗段：相邻发言时刻间隔超过阈值的区间（场次首尾边界不计入）。"""
    ordered = sorted(speech_ts)
    gaps: List[SpeechGap] = []
    for a, b in zip(ordered, ordered[1:], strict=False):
        if b - a > threshold_ms:
            gaps.append(SpeechGap(start_ms=a, end_ms=b, duration_ms=b - a))
    return gaps


def cny_total(by_currency: Dict[str, int]) -> Optional[float]:
    """按币种分组的金额原值 → 可折算人民币合计（元）。

    银瓜子等免费/未知币种 ``to_cny`` 返回 None，自然不计入；全部不可折算时
    返回 None（与"未发生付费"区分开，避免 0 元误导）。
    """
    total: Optional[float] = None
    for currency, amount in by_currency.items():
        cny = to_cny(int(amount), currency)
        if cny is None:
            continue
        total = (total or 0.0) + cny
    return total


def _to_brief(row: Dict[str, object], now_ms: Optional[int] = None) -> ReviewSessionBrief:
    """live_sessions 行 → 基本信息。

    进行中场次（ended 缺失）以当前时刻为聚合窗口右端：时长取
    ``now_ms - started``，保证聚合窗与派生指标（速率/沉默）不为零宽。
    now_ms 由调用方注入以便测试；缺省取系统当前毫秒。
    """
    started = int(row["started_at_ms"])  # type: ignore[index]
    ended_raw = row.get("ended_at_ms")
    ended = int(ended_raw) if ended_raw is not None else None
    right = ended if ended is not None else (now_ms if now_ms is not None else int(time.time() * 1000))
    return ReviewSessionBrief(
        live_session_id=int(row["id"]),  # type: ignore[index]
        title=row.get("title"),  # type: ignore[arg-type]
        source=str(row.get("source") or "manual"),
        started_at_ms=started,
        ended_at_ms=ended,
        duration_ms=max(0, right - started),
        heat=int(row.get("heat") or 0),  # type: ignore[arg-type]
        viewer_count=int(row.get("viewer_count") or 0),  # type: ignore[arg-type]
        audience_total=int(row.get("audience_total") or 0),  # type: ignore[arg-type]
    )


class SessionReviewAggregator:
    """复盘聚合编排：依赖仓储注入，逐数据源取数后拼一份单场聚合响应。"""

    def __init__(
        self,
        *,
        chat_repo: Optional[ChatReviewReader] = None,
        llm_repo: Optional[LLMReviewStatsReader] = None,
        event_repo: Optional[GameEventReviewReader] = None,
        event_reader: Optional[SessionEventReader] = None,
        tool_repo: Optional[ToolCallRepo] = None,
        viewer_repo: Optional["ViewerRepo"] = None,
        slow_thresholds: Optional[Dict[str, int]] = None,
        reviews_dir: Optional[Path] = None,
    ) -> None:
        self.chat_repo = chat_repo
        self.llm_repo = llm_repo
        self.event_repo = event_repo
        self.event_reader = event_reader
        self.tool_repo = tool_repo
        # 进房明细读取（到场人数）；未装配时该格保持 0
        self.viewer_repo = viewer_repo
        # 每 profile 慢调用阈值（毫秒；来自 [llm_profiles.<name>].slow_threshold_ms，
        # 与运行期慢调用告警同源同值），未配置的 profile 落全局缺省
        self.slow_thresholds = slow_thresholds or {}
        # 复盘可视化页目录（logs/reviews）；未装配时报告字段恒为 None
        self.reviews_dir = reviews_dir
        self.default_slow_threshold_ms = 15_000

    # ------------------------------------------------------------------ #
    # 对外入口                                                            #
    # ------------------------------------------------------------------ #

    async def build(
        self,
        session_row: Dict[str, object],
        *,
        compare_rows: Optional[List[Dict[str, object]]] = None,
    ) -> SessionReviewResponse:
        """聚合单场（诊断/对照数据按需附加）。

        ``compare_rows`` 为先前正式已结束场的轻量行（id / started_at_ms /
        ended_at_ms，开始时间倒序），给出时产出对照分节；None 时不产出。
        """
        # 进行中场次的窗口右端取当前时刻，保证聚合窗与派生指标不为零宽
        now_ms = int(time.time() * 1000)
        brief = _to_brief(session_row, now_ms=now_ms)
        sid = brief.live_session_id
        window_start = brief.started_at_ms
        window_end = brief.ended_at_ms if brief.ended_at_ms is not None else brief.started_at_ms + brief.duration_ms

        chips, speech, speech_ts = await self._chat_section(sid, window_start, window_end)
        llm, input_token_series = await self._llm_section((window_start, window_end), sid)
        records, degraded = await self._collect_event_records(sid, window_start, window_end)
        decisions = self._decisions_from_records(records)
        game = await self._game_section(sid, records)
        viewers = await self._viewers_section(brief)
        tasks = self._tasks_section(records)
        tts = self._tts_section(records)
        gaps = self._gaps_section(speech_ts)
        tools = await self._tools_section(sid)
        compare = await self._compare_section(brief, compare_rows) if compare_rows is not None else None

        return SessionReviewResponse(
            session=brief,
            window_start_ms=window_start,
            window_end_ms=window_end,
            chips=chips,
            speech=speech,
            decisions=decisions,
            llm=llm,
            default_slow_threshold_ms=self.default_slow_threshold_ms,
            input_token_series=input_token_series,
            game=game,
            viewers=viewers,
            tasks=tasks,
            tts=tts,
            tools=tools,
            compare=compare,
            gaps=gaps,
            report_file=self._find_report_file(brief),
            degraded=degraded,
        )

    def _find_report_file(self, brief: ReviewSessionBrief) -> Optional[str]:
        """复盘可视化页文件名（logs/reviews 下 session-{id}- 前缀）。

        目录未装配或报告未生成时 None；同前缀多文件按文件名取首个。
        """
        if self.reviews_dir is None:
            return None
        pattern = f"session-{brief.live_session_id}-*.html"
        try:
            matches = sorted(self.reviews_dir.glob(pattern))
        except OSError:
            return None
        return matches[0].name if matches else None

    # ------------------------------------------------------------------ #
    # 各数据源分节                                                        #
    # ------------------------------------------------------------------ #

    async def _chat_section(
        self, sid: int, window_start: int, window_end: int
    ) -> Tuple[ReviewChips, ReviewSpeech, List[int]]:
        """对话侧计数 + 发言节奏；同时带回发言时刻序列（空窗段分节复用）。"""
        chips = ReviewChips()
        speech = ReviewSpeech()
        speech_ts: List[int] = []
        if self.chat_repo is None:
            return chips, speech, speech_ts

        summary = await self.chat_repo.summarize_sessions(live_session_ids=[sid])
        chips = ReviewChips(
            danmaku_count=int(summary.get("danmaku_count") or 0),
            enter_count=int(summary.get("enter_count") or 0),
            gift_count=int(summary.get("gift_count") or 0),
            super_chat_count=int(summary.get("super_chat_count") or 0),
            gift_total_cny=cny_total(dict(summary.get("gift_total_by_currency") or {})),
            super_chat_total_cny=cny_total(dict(summary.get("super_chat_total_by_currency") or {})),
        )
        if self.viewer_repo is not None:
            try:
                visitors = await self.viewer_repo.count_session_visitors(live_session_ids=[sid])
                chips.distinct_visitor_count = int(visitors.get(sid, 0))
            except Exception as exc:  # noqa: BLE001 - 到场人数缺失不阻断聚合，按 0 降级
                logger.warning(f"读取到场人数失败（场次 {sid}）: {exc}", exc=True)

        speech_rows = await self.chat_repo.list_assistant_speech_by_session(live_session_ids=[sid])
        speech_ts = sorted(moment.timestamp_ms for moment in speech_rows)
        silence, silence_start = longest_silence(speech_ts, window_start, window_end)
        speech = ReviewSpeech(
            count=len(speech_ts),
            rate_per_min=round(len(speech_ts) / (max(window_end - window_start, 1) / 60_000), 2)
            if window_end > window_start
            else None,
            longest_silence_ms=silence,
            longest_silence_start_ms=silence_start,
        )
        return chips, speech, speech_ts

    async def _llm_section(self, window: Tuple[int, int], sid: int) -> Tuple[ReviewLLM, List[InputTokenSeries]]:
        review_llm = ReviewLLM()
        series: List[InputTokenSeries] = []
        if self.llm_repo is None:
            return review_llm, series

        stats = await self.llm_repo.review_window_stats(windows=[window], slow_thresholds=self.slow_thresholds)
        overall_row, profile_rows, series_rows = stats
        review_llm.overall = self._domain_from_row(overall_row, profile_name="")
        review_llm.by_profile = [
            self._domain_from_row(row, profile_name=str(row.get("profile_name") or "")) for row in profile_rows
        ]
        review_llm.slow_thresholds = dict(self.slow_thresholds)

        points_by_profile: Dict[str, List[InputTokenPoint]] = {}
        for row in series_rows:
            profile = str(row.get("profile_name") or "")
            points_by_profile.setdefault(profile, []).append(
                InputTokenPoint(
                    timestamp_ms=int(row["timestamp_ms"]),
                    prompt_tokens=int(row["prompt_tokens"] or 0),
                    session_id=sid,
                )
            )
        for profile in sorted(points_by_profile):
            points = points_by_profile[profile]
            if len(points) > _MAX_INPUT_TOKEN_POINTS:
                stride = len(points) / _MAX_INPUT_TOKEN_POINTS
                points = [points[int(i * stride)] for i in range(_MAX_INPUT_TOKEN_POINTS)]
            series.append(InputTokenSeries(profile_name=profile, points=points))
        return review_llm, series

    @staticmethod
    def _domain_from_row(row: Dict[str, object], profile_name: str) -> LLMDomainStats:
        hit = int(row.get("cache_hit_tokens") or 0)  # type: ignore[arg-type]
        miss = int(row.get("cache_miss_tokens") or 0)  # type: ignore[arg-type]
        return LLMDomainStats(
            profile_name=profile_name,
            calls=int(row.get("calls") or 0),  # type: ignore[arg-type]
            failed_calls=int(row.get("failed_calls") or 0),  # type: ignore[arg-type]
            slow_calls=int(row.get("slow_calls") or 0),  # type: ignore[arg-type]
            prompt_tokens=int(row.get("prompt_tokens") or 0),  # type: ignore[arg-type]
            completion_tokens=int(row.get("completion_tokens") or 0),  # type: ignore[arg-type]
            cache_hit_rate=cache_hit_rate(hit, miss),
            cost=float(row.get("cost") or 0.0),  # type: ignore[arg-type]
            max_prompt_tokens=int(row.get("max_prompt_tokens") or 0),  # type: ignore[arg-type]
        )

    async def _collect_event_records(
        self, sid: int, window_start: int, window_end: int
    ) -> Tuple[List["EventRecord"], bool]:
        """收集单场诊断事件记录（决策/任务/TTS/游戏身体事件分节共用一次读取）。"""
        if self.event_reader is None:
            return [], False
        window = await asyncio.to_thread(
            lambda: self.event_reader.collect(  # type: ignore[union-attr]
                live_session_id=sid,
                started_at_ms=window_start,
                ended_at_ms=window_end,
            )
        )
        return list(window.records), window.days_pruned

    def _decisions_from_records(self, records: List["EventRecord"]) -> ReviewDecisions:
        decisions = ReviewDecisions()
        distribution: Dict[str, int] = {}
        verdict_at: Dict[str, int] = {}
        speech_at: Dict[str, int] = {}
        for record in records:
            data = record.data if isinstance(record.data, dict) else {}
            if record.type == CoreEvents.PLANNER_DECISION:
                trigger = str(data.get("trigger_reason") or "unknown")
                distribution[trigger] = distribution.get(trigger, 0) + 1
                if data.get("silent_reason"):
                    decisions.silent_count += 1
                if data.get("error"):
                    decisions.failed_count += 1
                continue
            # 决策定稿→开口：verdict 在表达生成之前发出，与 speech 按 round_id
            # 关联（轮内事件共用关联键，不依赖事件流先后顺序）
            round_id = str(data.get("round_id") or "")
            if not round_id:
                continue
            if record.type == CoreEvents.PLANNER_VERDICT:
                verdict_at[round_id] = int(record.timestamp_ms)
            elif record.type == CoreEvents.STREAMER_SPEECH:
                speech_at[round_id] = int(record.timestamp_ms)
        decisions.total = sum(distribution.values())
        decisions.distribution = dict(sorted(distribution.items(), key=lambda kv: -kv[1]))
        # 时延样本带开口时刻，最慢一次的时刻供复盘页锚定跳转回看
        latencies: List[Tuple[int, int]] = []
        for rid, spoken_at in speech_at.items():
            decided_at = verdict_at.get(rid)
            if decided_at is not None and spoken_at >= decided_at:
                latencies.append((spoken_at - decided_at, spoken_at))
        latencies.sort()
        decisions.latency = DecisionLatency(
            sample_count=len(latencies),
            p50_ms=int(percentile([v for v, _ in latencies], 0.5)) if latencies else None,
            p90_ms=int(percentile([v for v, _ in latencies], 0.9)) if latencies else None,
            max_ms=latencies[-1][0] if latencies else None,
            max_at_ms=latencies[-1][1] if latencies else None,
        )
        return decisions

    async def _game_section(self, sid: int, records: List["EventRecord"]) -> ReviewGame:
        game = ReviewGame()
        if self.event_repo is not None:
            rows = await self.event_repo.count_game_events_by_type(live_session_ids=[sid])
            by_type = {row.event_type: row.n for row in rows}
            game = ReviewGame(total=sum(by_type.values()), by_type=by_type)
            detail_rows = await self.event_repo.list_session_game_events(live_session_id=sid, limit=_MAX_GAME_ITEMS)
            game.items = [
                GameEventItem(
                    game=row.game,
                    event_type=row.event_type,
                    message=row.message or "",
                    timestamp_ms=int(row.timestamp_ms),
                )
                for row in detail_rows
            ]
            game.truncated = game.total > len(game.items)
        # 阵亡/跨维度计数取诊断事件流的身体事件：``game.body.*`` 是三层事件名，
        # 落库订阅（单层 game.*）接不住，game_events 表里没有 died 的事实；
        # dimension_changed 虽有落库行，但两个计数同源同口径（诊断流）一起出
        for record in records:
            if record.type == CoreEvents.GAME_BODY_DIED:
                game.died_count += 1
            elif record.type == CoreEvents.GAME_BODY_DIMENSION_CHANGED:
                game.dimension_changed_count += 1
        return game

    def _tasks_section(self, records: List["EventRecord"]) -> ReviewTasks:
        """任务终态账目：task.changed 终态事件计数 + 失败原因归组。

        失败原因取终态载荷里可得的字段：快照的 reason / error，缺了退回
        summary（截断归组）；再没有归入"未知"。快照 result_status=partial
        的终态另计"部分达成"（部分达成不是独立状态，跨 succeeded/failed 出现）。
        """
        tasks = ReviewTasks()
        for record in records:
            if record.type != CoreEvents.TASK_CHANGED:
                continue
            data = record.data if isinstance(record.data, dict) else {}
            status = str(data.get("status") or "")
            if status not in TERMINAL_TASK_STATES:
                continue
            tasks.total += 1
            tasks.status_counts[status] = tasks.status_counts.get(status, 0) + 1
            snapshot = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
            if str(snapshot.get("result_status") or "") == _PARTIAL_RESULT_STATUS:
                tasks.partial_count += 1
            if status == "succeeded":
                tasks.succeeded_count += 1
            elif status == "closed_by_initiator":
                tasks.closed_by_initiator_count += 1
            elif status == "failed":
                tasks.failed_count += 1
            elif status == "cancelled":
                tasks.cancelled_count += 1
            elif status == "timeout":
                tasks.timeout_count += 1
            elif status == "undelivered":
                tasks.undelivered_count += 1
            # 失败原因归组：failed / timeout / undelivered 都算没把事做成
            if status in ("failed", "timeout", "undelivered"):
                reason = str(snapshot.get("reason") or snapshot.get("error") or data.get("summary") or "").strip()
                reason = reason[:_FAILURE_REASON_MAX_LEN] or _FAILURE_REASON_UNKNOWN
                tasks.failure_reasons[reason] = tasks.failure_reasons.get(reason, 0) + 1
        return tasks

    def _tts_section(self, records: List["EventRecord"]) -> ReviewTts:
        """语音链路健康：开声/失败/丢弃计数 + 发言→出声时延。

        发言（streamer.speech）与出声（tts.utterance.started）经编排层生成的
        utterance_id 关联（names.py 两侧共用同一关联键）；时延样本 = started
        时刻 − speech 时刻，配不上对或时刻倒挂的发言不进样本。
        """
        tts = ReviewTts()
        utterance_ids: set[str] = set()
        started_at: Dict[str, int] = {}
        spoken_at: Dict[str, int] = {}
        for record in records:
            data = record.data if isinstance(record.data, dict) else {}
            if record.type == CoreEvents.TTS_UTTERANCE_STARTED:
                uid = str(data.get("utterance_id") or "")
                if uid:
                    utterance_ids.add(uid)
                    started_at[uid] = int(record.timestamp_ms)
            elif record.type == CoreEvents.TTS_UTTERANCE_FAILED:
                tts.failed_count += 1
            elif record.type == CoreEvents.TTS_UTTERANCE_DROPPED:
                tts.dropped_count += 1
            elif record.type == CoreEvents.STREAMER_SPEECH:
                uid = str(data.get("utterance_id") or "")
                if uid:
                    spoken_at[uid] = int(record.timestamp_ms)
        tts.utterance_count = len(utterance_ids)
        latencies = sorted(
            started_at[uid] - spoken_at[uid]
            for uid in started_at
            if uid in spoken_at and started_at[uid] >= spoken_at[uid]
        )
        # 开声样本中发言时刻未知的兜底：诊断流缺失 speech 记录时按发言序列
        # 位置配对不可靠，不硬凑样本——样本只收两侧 utterance_id 都在的发言
        tts.speak_latency = TTSLatency(
            sample_count=len(latencies),
            p50_ms=int(percentile([float(v) for v in latencies], 0.5)) if latencies else None,
            p90_ms=int(percentile([float(v) for v in latencies], 0.9)) if latencies else None,
            max_ms=latencies[-1] if latencies else None,
        )
        return tts

    def _gaps_section(self, speech_ts: Sequence[int]) -> ReviewGaps:
        gaps = speech_gaps(speech_ts)
        return ReviewGaps(
            threshold_ms=_GAP_THRESHOLD_MS,
            count=len(gaps),
            segments=gaps[:_MAX_GAP_SEGMENTS],
        )

    async def _tools_section(self, sid: int) -> ReviewTools:
        tools = ReviewTools()
        if self.tool_repo is None:
            return tools
        side_rows = await self.tool_repo.aggregate_by_side(live_session_id=sid)
        tool_rows = await self.tool_repo.aggregate_by_tool(live_session_id=sid)
        tools.by_side = [
            ReviewToolSideStats(
                side=row.side,
                total=row.total,
                success_count=row.success_count,
                error_count=row.error_count,
                rejected_count=row.unknown_tool_count + row.disabled_count + row.circuit_tripped_count,
                unknown_tool_count=row.unknown_tool_count,
                disabled_count=row.disabled_count,
                circuit_tripped_count=row.circuit_tripped_count,
                avg_duration_ms=row.avg_duration_ms,
                slowest_duration_ms=row.slowest_duration_ms,
            )
            for row in side_rows
        ]
        tools.total = sum(row.total for row in side_rows)
        tools.by_tool = [
            ReviewToolItem(
                tool_name=row.tool_name,
                total=row.total,
                success_count=row.success_count,
                error_count=row.error_count,
                rejected_count=row.rejected_count,
                avg_duration_ms=row.avg_duration_ms,
                slowest_duration_ms=row.slowest_duration_ms,
            )
            for row in tool_rows
        ]
        tools.unknown_tool_names = await self.tool_repo.list_unknown_tool_names(live_session_id=sid)
        # 分侧小计兜底：只装了 by_tool 查询的替身仓储（无分侧行）时从明细推总量
        if not side_rows and tool_rows:
            tools.total = sum(row.total for row in tool_rows)
        return tools

    async def _compare_section(
        self, current: ReviewSessionBrief, rows: List[Dict[str, object]]
    ) -> Optional[ReviewCompare]:
        """对照分节：轻量逐场头行指标（不对每场跑全量聚合）。

        数据源按场次主键归组（发言/弹幕/游戏事件/LLM 逐场一次批查询；决策
        逐场读诊断事件流）。分布条目 = 当前场 + 最多 9 场先前正式已结束场，
        新场在前；``rows[0]`` 即上一场。
        """
        entries = [(current.live_session_id, current.started_at_ms, current.ended_at_ms)]
        prior: List[Tuple[int, int, Optional[int]]] = []
        for row in rows[:_COMPARE_SESSION_LIMIT]:
            entry = (
                int(row["id"]),  # type: ignore[index]
                int(row["started_at_ms"]),  # type: ignore[index]
                int(row["ended_at_ms"]) if row.get("ended_at_ms") is not None else None,  # type: ignore[index]
            )
            prior.append(entry)
            entries.append(entry)
        metrics = await self._header_metrics(entries)

        def item_of(sid: int, started: int, _ended: Optional[int]) -> CompareMetricsItem:
            return CompareMetricsItem(live_session_id=sid, started_at_ms=started, **metrics.get(sid, {}))

        distribution = [item_of(*entry) for entry in entries]
        previous = item_of(*prior[0]) if prior else None
        return ReviewCompare(previous=previous, distribution=distribution)

    async def _header_metrics(self, entries: Sequence[Tuple[int, int, Optional[int]]]) -> Dict[int, Dict[str, object]]:
        """逐场头行指标轻量聚合：发言/弹幕/游戏事件/LLM 批查询，决策逐场读诊断流。

        ``entries`` 为 (场次主键, 开播时刻, 结束时刻可空)；决策读取以开播时刻
        为扫描起点（读口按场次主键过滤、晚于结束时刻的记录自行丢弃）。
        """
        sids = [sid for sid, _, _ in entries]
        result: Dict[int, Dict[str, object]] = {sid: {} for sid in sids}
        if self.chat_repo is not None:
            danmaku = await self.chat_repo.count_danmaku_by_session(live_session_ids=sids)
            speech_rows = await self.chat_repo.list_assistant_speech_by_session(live_session_ids=sids)
            speech_count: Dict[int, int] = {}
            for moment in speech_rows:
                speech_count[moment.live_session_id] = speech_count.get(moment.live_session_id, 0) + 1
            for sid in sids:
                result[sid]["danmaku_count"] = int(danmaku.get(sid, 0))
                result[sid]["speech_count"] = int(speech_count.get(sid, 0))
        if self.event_repo is not None:
            game_counts = await self.event_repo.count_game_events_by_session(live_session_ids=sids)
            for sid in sids:
                result[sid]["game_event_count"] = int(game_counts.get(sid, 0))
        if self.llm_repo is not None:
            llm_stats = await self.llm_repo.review_session_stats(
                live_session_ids=sids, slow_thresholds=self.slow_thresholds
            )
            for sid in sids:
                row = llm_stats.get(sid, {})
                hit = int(row.get("cache_hit_tokens") or 0)
                miss = int(row.get("cache_miss_tokens") or 0)
                result[sid].update(
                    {
                        "llm_cost": float(row.get("cost") or 0.0),
                        "llm_failed_calls": int(row.get("failed_calls") or 0),
                        "llm_slow_calls": int(row.get("slow_calls") or 0),
                        "cache_hit_rate": cache_hit_rate(hit, miss),
                    }
                )
        if self.event_reader is not None:
            # 决策轮数只能从诊断事件流数（逐场读取）；未装配读取面时保持 None
            windows = await asyncio.to_thread(
                lambda: [
                    self.event_reader.collect(  # type: ignore[union-attr]
                        live_session_id=sid, started_at_ms=started, ended_at_ms=ended
                    )
                    for sid, started, ended in entries
                ]
            )
            for sid, window in zip(sids, windows, strict=True):
                count = sum(1 for record in window.records if record.type == CoreEvents.PLANNER_DECISION)
                result[sid]["decision_count"] = count
        return result

    async def _viewers_section(self, brief: ReviewSessionBrief) -> Optional[ReviewViewers]:
        """单场观众构成：发言观众数 / 新·回头观众 / 发言条数 top。"""
        if self.chat_repo is None:
            return None
        try:
            cohorts = await self.chat_repo.count_session_viewer_cohorts(
                live_session_id=brief.live_session_id, started_at_ms=brief.started_at_ms
            )
            speaker_rows = await self.chat_repo.list_session_speakers(live_session_id=brief.live_session_id, limit=5)
        except Exception as exc:  # noqa: BLE001 - 观众侧缺失不阻断聚合，按无数据降级
            logger.warning(f"读取观众构成失败（场次 {brief.live_session_id}）: {exc}", exc=True)
            return None
        active_total = int(cohorts.get("active_total") or 0)
        new_viewers = int(cohorts.get("new_viewers") or 0)
        return ReviewViewers(
            active_total=active_total,
            new_viewers=new_viewers,
            returning_viewers=max(0, active_total - new_viewers),
            top_speakers=[
                ViewerSpeakerItem(
                    viewer_id=row.viewer_id,
                    platform=row.platform or "",
                    user_name=row.user_name or "",
                    message_count=row.message_count or 0,
                )
                for row in speaker_rows
            ],
        )


__all__ = [
    "SessionReviewAggregator",
    "cny_total",
    "longest_silence",
    "longest_silence_ms",
    "percentile",
    "speech_gaps",
]
