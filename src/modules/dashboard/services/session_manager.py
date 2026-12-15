"""场次读取模型（场次管理页与单场记录的数据来源）。

清单页回答的是"有哪些场、每场什么状态"——以全部场次为单位，不是一场。
状态判定只在这里做一次（``derive_session_state``），列表、汇总、单场记录
与整理状态页都消费同一批判定结果；SQL 侧只做来源 / 类型 / 关键字 / 开播
区间这些行内条件，状态筛选拉出 SQL 命中行后在 Python 里逐行判定再分页。

量级前提：场次约每天一场（本机现存 59 场），拉全量行在 Python 里过滤是
可接受的；场次量到十万级时这个前提要重估。

``is_active`` 以 ``LiveSessionManager.active_pk`` 为准（管理器是场次归属的
唯一事实源），经构造器注入的取值函数读取。本模块只做取数、判定与拼装，
不含场次生命周期语义。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, NamedTuple, Optional, Protocol, Set

from pydantic import BaseModel, Field

from src.modules.dashboard.schemas.session import SessionItem
from src.modules.logging import get_logger
from src.modules.session.manager import default_session_title
from src.modules.storage.models.memory import SettleReport
from src.modules.storage.models.sessions import LiveSessionListItem
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind
from src.modules.types.session_state import (
    MAX_SETTLE_ATTEMPTS,
    SessionState,
    derive_session_state,
)

logger = get_logger("SessionReadModel")

# 拉全量行的上限：读取模型在 Python 里做状态筛选与分页，需要 SQL 侧给全集；
# 场次量级见模块 docstring
_ALL_ROWS_LIMIT = 100_000


class SessionQuery(BaseModel):
    """场次清单的一次查询：筛选条件 + 分页。

    ``state`` 是解析后的状态集合（``needs_attention`` 由调用方经
    ``parse_session_state_filter`` 展开为需要处理的两档），``None`` 表示不按
    状态筛。``q`` 对标题 / 概览 / 备注三列做包含匹配。
    """

    q: Optional[str] = Field(default=None, description="关键字：标题 / 概览 / 备注任一包含即命中")
    kind: Optional[SessionKind] = Field(default=None, description="类型筛选；None 不过滤")
    source: Optional[str] = Field(default=None, description="来源筛选；None 不过滤")
    started_after_ms: Optional[int] = Field(default=None, description="开播时刻下界（含）")
    started_before_ms: Optional[int] = Field(default=None, description="开播时刻上界（含）")
    state: Optional[Set[SessionState]] = Field(default=None, description="状态筛选集合；None 不过滤")
    limit: int = Field(default=50, ge=1, description="最多返回条数")
    offset: int = Field(default=0, ge=0, description="跳过前多少场")

    def sql_keyword(self) -> Optional[str]:
        """``q`` 规范化成 SQL 关键字（空白剔除，空串当不过滤）。"""
        keyword = (self.q or "").strip()
        return keyword or None

    def sql_kwargs(self) -> Dict[str, object]:
        """SQL 侧行内条件的仓储入参（状态不在此列）。"""
        return {
            "source": self.source or None,
            "kind": self.kind,
            "keyword": self.sql_keyword(),
            "started_after": self.started_after_ms,
            "started_before": self.started_before_ms,
        }


class SessionRowReader(Protocol):
    """读取模型需要的场次行读口：``SessionRepo`` 满足它，测试可换内存假件。"""

    async def list_live_sessions(
        self,
        *,
        limit: int = ...,
        offset: int = ...,
        source: Optional[str] = ...,
        kind: Optional[SessionKind] = ...,
        keyword: Optional[str] = ...,
        started_after: Optional[int] = ...,
        started_before: Optional[int] = ...,
    ) -> List[LiveSessionListItem]: ...


def parse_settle_report(raw: Optional[str]) -> Optional[SettleReport]:
    """整理报告是 JSON 文本：读不懂就当没有报告（页面少显示一块，不影响其余字段）。"""
    if not raw:
        return None
    try:
        return SettleReport.model_validate_json(raw)
    except Exception as exc:  # noqa: BLE001 - 历史数据或半写状态都可能读不懂，降级即可
        logger.warning(f"整理报告读不懂（按无报告展示）: {exc}", exc=exc)
        return None


def settle_failure_of(row: LiveSessionListItem) -> Optional[str]:
    """整理报告里的失败原因；没有报告或报告读不懂时 None。"""
    report = parse_settle_report(row.settle_report)
    return report.failure_reason if report is not None else None


def derive_row_state(row: LiveSessionListItem, active_pk: Optional[int]) -> SessionState:
    """一行场次读模型 + 进行中归属 → 状态（判定的唯一入口，行外信息只有归属）。"""
    return derive_session_state(
        kind=row.kind,
        ended_at_ms=row.ended_at_ms,
        is_active=active_pk is not None and row.id == active_pk,
        reviewed_at_ms=row.reviewed_at_ms,
        settled_at_ms=row.settled_at_ms,
        settle_attempts=int(row.settle_attempts or 0),
    )


def is_default_title(title: Optional[str], started_at_ms: int) -> bool:
    """标题是否正好是开播时刻的默认时间名（读模型置空默认标题时的判定单点）。

    ``title`` 为空不算；按派生时刻的现值算，下播模型覆盖或手动改名后自然为 False。
    """
    return bool(title) and title == default_session_title(started_at_ms)


class SettleStateCounts(NamedTuple):
    """整理状态页的全集计数：待整理 / 已失败重试 / 待复盘审阅 三类场数。"""

    pending: int
    failed: int
    review_pending: int


def count_settle_states(rows: List[LiveSessionListItem]) -> SettleStateCounts:
    """按状态判定单一入口把已结束正式场行折成三类计数（全部已结束正式场全集）。"""
    pending = 0
    failed = 0
    review_pending = 0
    for row in rows:
        state = derive_row_state(row, None)
        if state == "settling":
            pending += 1
        elif state == "retries_exhausted":
            failed += 1
        elif state in ("settled", "migration_marked") and row.reviewed_at_ms is None:
            review_pending += 1
    return SettleStateCounts(pending=pending, failed=failed, review_pending=review_pending)


def build_session_item(row: LiveSessionListItem, active_pk: Optional[int]) -> SessionItem:
    """live_sessions 列表行 → 列表条目（状态判定走本模块的单一入口）。"""
    ended = row.ended_at_ms
    started = int(row.started_at_ms)
    # 开播默认时间名只是日期的另一种写法，不是真名字：读模型直接置空，下游一律当未命名
    title = None if is_default_title(row.title, started) else row.title
    return SessionItem(
        live_session_id=row.id,
        source=row.source or "manual",
        kind=row.kind,
        state=derive_row_state(row, active_pk),
        settle_failure=settle_failure_of(row),
        title=title,
        notes=row.notes,
        overview=row.overview,
        room_id=row.stream_id or "",
        platform=row.platform or "",
        started_at_ms=int(row.started_at_ms),
        ended_at_ms=int(ended) if ended is not None else None,
        message_count=int(row.message_count or 0),
        is_active=active_pk is not None and row.id == active_pk,
        settled_at_ms=int(row.settled_at_ms) if row.settled_at_ms is not None else None,
        settle_attempts=int(row.settle_attempts or 0),
        reviewed_at_ms=int(row.reviewed_at_ms) if row.reviewed_at_ms is not None else None,
    )


class SessionRecordPage(NamedTuple):
    """场次清单的一页：条目（带状态）与筛选后总场次数。"""

    items: List[SessionItem]
    total: int


class SessionDailyBucket(NamedTuple):
    """场次汇总的按日桶：该开播日的场次数与时长合计（date 为 yyyy-MM-DD，本地时区）。"""

    date: str
    count: int
    duration_ms: int


class SessionSummaryStats(NamedTuple):
    """场次清单汇总：同一套筛选条件下命中的全集统计（不随分页）。

    进行中场次的时长按传入的 ``now_ms`` 截到该时刻；``kind_counts`` /
    ``source_counts`` 的键是 kind / source 的原值（只含实际出现的取值）。
    """

    total: int
    total_duration_ms: int
    longest_duration_ms: int
    message_total: int
    kind_counts: Dict[str, int]
    source_counts: Dict[str, int]
    daily: List[SessionDailyBucket]


class SessionRecordSummary(NamedTuple):
    """场次清单汇总：全集统计加上由它算出的平均时长。"""

    stats: SessionSummaryStats
    average_duration_ms: int


@dataclass
class SessionFilteredReader:
    """SQL 条件命中、状态判定过的行集（列表与汇总共用同一次读取与判定）。"""

    rows: List[LiveSessionListItem]
    active_pk: Optional[int]

    @classmethod
    async def fetch(
        cls, repo: SessionRowReader, active_pk_provider: Callable[[], Optional[int]], query: SessionQuery
    ) -> "SessionFilteredReader":
        """按查询条件拉全量 SQL 命中行，逐行判状态后按状态集合过滤（保持倒序）。"""
        rows = await repo.list_live_sessions(limit=_ALL_ROWS_LIMIT, offset=0, **query.sql_kwargs())
        active_pk = active_pk_provider()
        states = query.state
        if states is not None:
            rows = [row for row in rows if derive_row_state(row, active_pk) in states]
        return cls(rows=rows, active_pk=active_pk)

    def page_items(self, limit: int, offset: int) -> List[SessionItem]:
        """筛选后全集切出一页并转条目。"""
        window = self.rows[max(0, offset) : max(0, offset) + max(1, limit)]
        return [build_session_item(row, self.active_pk) for row in window]

    def summarize(self, now_ms: int) -> SessionRecordSummary:
        """对筛选后全集算汇总（进行中场次的时长截到 ``now_ms``）。"""
        total = 0
        total_duration_ms = 0
        longest_duration_ms = 0
        message_total = 0
        kind_counts: Dict[str, int] = {}
        source_counts: Dict[str, int] = {}
        by_day: Dict[str, SessionDailyBucket] = {}
        for row in self.rows:
            total += 1
            kind = str(row.kind)
            source = str(row.source or "manual")
            kind_counts[kind] = kind_counts.get(kind, 0) + 1
            source_counts[source] = source_counts.get(source, 0) + 1
            message_total += int(row.message_count or 0)
            duration = max(0, int(row.ended_at_ms if row.ended_at_ms is not None else now_ms) - int(row.started_at_ms))
            total_duration_ms += duration
            longest_duration_ms = max(longest_duration_ms, duration)
            date = datetime.fromtimestamp(int(row.started_at_ms) / 1000).strftime("%Y-%m-%d")
            day = by_day.get(date)
            by_day[date] = (
                SessionDailyBucket(date=date, count=day.count + 1, duration_ms=day.duration_ms + duration)
                if day is not None
                else SessionDailyBucket(date=date, count=1, duration_ms=duration)
            )
        stats = SessionSummaryStats(
            total=total,
            total_duration_ms=total_duration_ms,
            longest_duration_ms=longest_duration_ms,
            message_total=message_total,
            kind_counts=kind_counts,
            source_counts=source_counts,
            daily=[by_day[date] for date in sorted(by_day)],
        )
        average = round(stats.total_duration_ms / stats.total) if stats.total else 0
        return SessionRecordSummary(stats=stats, average_duration_ms=average)


class SessionReadModel:
    """场次读取模型：列表、汇总与全部已结束正式场的状态判定结果。

    依赖经构造器注入：场次行仓储读行，``active_pk_provider`` 读进行中场次
    归属（``LiveSessionManager.active_pk``）。
    """

    def __init__(
        self,
        session_repo: SessionRowReader,
        active_pk_provider: Callable[[], Optional[int]],
    ) -> None:
        self._repo = session_repo
        self._active_pk_provider = active_pk_provider

    async def list_page(self, query: SessionQuery) -> SessionRecordPage:
        """一页场次清单（筛选 + 分页，状态判定单一入口）。"""
        reader = await SessionFilteredReader.fetch(self._repo, self._active_pk_provider, query)
        return SessionRecordPage(items=reader.page_items(query.limit, query.offset), total=len(reader.rows))

    async def summarize(self, query: SessionQuery, *, now_ms: int) -> SessionRecordSummary:
        """筛选条件命中的全集汇总（与 :meth:`list_page` 同一次读取与判定）。"""
        reader = await SessionFilteredReader.fetch(self._repo, self._active_pk_provider, query)
        return reader.summarize(now_ms=now_ms)

    async def all_ended_live_rows(self) -> List[LiveSessionListItem]:
        """全部已结束的正式场（整理状态页的全集计数用），开始时间倒序。"""
        rows = await self._repo.list_live_sessions(
            limit=_ALL_ROWS_LIMIT,
            offset=0,
            kind=SESSION_KIND_LIVE,
            started_after=None,
            started_before=None,
            source=None,
            keyword=None,
        )
        return [row for row in rows if row.ended_at_ms is not None]


__all__ = [
    "MAX_SETTLE_ATTEMPTS",
    "SessionFilteredReader",
    "SessionRecordPage",
    "SessionRecordSummary",
    "SessionQuery",
    "SessionReadModel",
    "SessionSummaryStats",
    "build_session_item",
    "count_settle_states",
    "derive_row_state",
    "is_default_title",
    "parse_settle_report",
    "settle_failure_of",
]
