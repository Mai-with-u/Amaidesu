"""场次回看的事件侧读取面：内存环形缓冲 ∪ 诊断事件流文件。

回看时间线的事件事实源：``EventHistoryRecorder`` 订阅全部事件并经
``DiagnosticsWriter`` 逐小时落盘（``logs/events/YYYY-MM-DD/HH.jsonl``），
覆盖重启前的完整场次；内存环形缓冲只保留本次运行的一段，作诊断用。本模块把两个
来源按记录 id 去重合并、按白名单过滤后交给时间线装配，使回看与实时视图
呈现同一卡面。

诊断文件是可删除的旁路数据（用户手动管理空间）：目录缺失、文件损坏、
单行解析失败一律按"无数据"跳过并如实回报（``days_pruned``），回看相应
降级为明细行视图，绝不抛错阻断。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional

from src.modules.dashboard.websocket.broadcaster import (
    BROADCAST_SUBSCRIPTIONS,
    ROOM_MESSAGE_EVENTS,
    ROOM_STATE_EVENTS,
)
from src.modules.events.event_history import EventRecord
from src.modules.events.event_type_map import ROOM_MESSAGE_TYPE
from src.modules.events.names import CoreEvents
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

if TYPE_CHECKING:
    from src.modules.events.event_history import EventHistoryService

logger = get_logger("SessionEventReader")

# 回看时间线收录的事件词汇（与实时 WS 订阅词汇对齐）：不再手写名单，从
# EventBroadcaster 的实时订阅词汇派生——实时能广播到前端的卡面，回看就应能
# 还原同一卡面；对齐由派生机制保证，新增订阅漂移即自动补齐。派生输出锁定
# 见 tests/modules/dashboard/services/test_session_events.py。
# 消息/礼物/SC 由明细行承载，不重复收录；发言是双源特例——事件侧收录以承载
# 富卡语义（情绪/Replier 统计/轮次关联），装配处与明细行按同文本同时刻一对
# 一去重，诊断流缺失时明细行兜底为裸卡。

# 通配订阅键 → 回看收录前缀（订阅键是 MQTT 风格通配，不是落盘的具体事件名；
# 诊断文件里存的是逐事件具体名，按族前缀匹配）
_WILDCARD_TO_PREFIX = {
    CoreEvents.GAME_BODY_WILDCARD: "game.body.",
    CoreEvents.GAME_CHAT_WILDCARD: "game.chat.",
    CoreEvents.TOOL_RESULT_WILDCARD: "tool.result.",
    CoreEvents.TOOL_HEALTH_WILDCARD: "tool.health.",
}

# 对应物表：实时订阅词汇里不属于回看时间线卡面的条目（每族一句理由）。
# 注意 task.changed **不在此列**：它本身不出卡，但任务是只读观察者推导「游戏侧记录」
# （任务区间、终态、时长）的唯一数据源，回看必须收进归档才能复现那层分组。
# 注意 room.message 先折叠为诊断 record type "room.message" 再比对。
_REPLAY_EXCLUDED = frozenset(
    {
        # 消息/礼物/SC/上舰/进场由 live_chat 明细行承载出卡，事件收录会与之重复出卡
        ROOM_MESSAGE_TYPE,
        # 顶栏数值快照非时间线卡（回看顶栏走 REST 会话数据）
        CoreEvents.ROOM_STATE_WATCHED_COUNT,
        # 后台任务现状是底栏任务条与终态通知的数据源：载荷无场次归属字段，
        # 按场次过滤不可达，且实时侧也不是时间线卡
        CoreEvents.BACKGROUND_TASK_CHANGED,
        # 备忘录面板刷新触发，非时间线卡
        # 系统生命线：无场次归属字段，按场次过滤不可达，非时间线卡
        CoreEvents.CORE_STARTUP,
        CoreEvents.CORE_SHUTDOWN,
        CoreEvents.CORE_ERROR,
        # 「观众在聊」话题行只消费实时推送刷新（回看时该行整体隐藏，无历史卡）
        CoreEvents.STREAMER_AUDIENCE_TOPIC_SUMMARY,
    }
)


def _derive_replay_vocabularies() -> tuple[frozenset[str], tuple[str, ...]]:
    """从实时订阅词汇派生回看收录名单（精确名集合 + 前缀元组）。

    实时侧 = ``BROADCAST_SUBSCRIPTIONS`` 键集 + room.message 五名与
    room.state 折叠族常量；room.message 五名在诊断文件折叠为单一 record type
    "room.message"（见 event_recorder.infer_record_type），其余精确名直通。
    """
    exact: set[str] = set()
    prefixes: set[str] = set()
    all_names = set(BROADCAST_SUBSCRIPTIONS) | set(ROOM_MESSAGE_EVENTS) | set(ROOM_STATE_EVENTS)
    for name in all_names:
        if name in _REPLAY_EXCLUDED:
            continue
        if name in _WILDCARD_TO_PREFIX:
            prefixes.add(_WILDCARD_TO_PREFIX[name])
            continue
        record_type = ROOM_MESSAGE_TYPE if name.startswith("room.message.") else name
        if record_type not in _REPLAY_EXCLUDED:
            exact.add(record_type)
    return frozenset(exact), tuple(sorted(prefixes))


REPLAY_EVENT_TYPES, REPLAY_EVENT_PREFIXES = _derive_replay_vocabularies()

# 单条记录 data 内超长字符串的截断上限（工具结果正文可达数百 KB，回看卡片
# 只展示预览；截断只发生在返回侧，不改动落盘文件）
MAX_FIELD_STRING_LEN = 8_000
_TRUNCATION_SUFFIX = "…[已截断]"

# 扫描的天数上界：防异常长场次（如忘结束的进行中场次）把日期枚举拖成灾
_MAX_SCAN_DAYS = 370


def is_replay_event_type(event_type: str) -> bool:
    """事件类型是否在回看时间线收录范围（精确名单或工具结果动态族）。"""
    if event_type in REPLAY_EVENT_TYPES:
        return True
    return event_type.startswith(REPLAY_EVENT_PREFIXES)


def trim_long_strings(value: Any) -> Any:
    """递归截断载荷中的超长字符串（返回新结构，不改入参）。"""
    if isinstance(value, str) and len(value) > MAX_FIELD_STRING_LEN:
        return value[:MAX_FIELD_STRING_LEN] + _TRUNCATION_SUFFIX
    if isinstance(value, list):
        return [trim_long_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: trim_long_strings(item) for key, item in value.items()}
    return value


@dataclass
class SessionEventWindow:
    """一次场次事件收集的结果（升序、去重、白名单过滤后）。"""

    records: List[EventRecord] = field(default_factory=list)
    """场次时间范围内存在缺失的诊断天目录（被清理或从未落盘）——事件侧降级信号"""
    days_pruned: bool = False


class SessionEventReader:
    """合并环形缓冲与诊断文件的场次事件收集器。

    两个来源可任缺其一：``events_dir`` 为 None（诊断未装配）时只读环形缓冲，
    ``event_history`` 为 None（极简装配）时只读文件；两者都缺则返回空窗口。
    """

    def __init__(
        self,
        event_history: Optional["EventHistoryService"] = None,
        events_dir: Optional[Path] = None,
    ) -> None:
        self.event_history = event_history
        self.events_dir = events_dir

    def collect(
        self,
        *,
        live_session_id: int,
        started_at_ms: int,
        ended_at_ms: Optional[int],
        before_timestamp_ms: Optional[int] = None,
        after_timestamp_ms: Optional[int] = None,
    ) -> SessionEventWindow:
        """收集单场事件记录（时间升序）。

        ``before_timestamp_ms`` 游标只保留严格早于该时刻的记录（向前翻页）；
        ``after_timestamp_ms`` 只保留严格晚于该时刻的记录（范围查询下界）。
        环形缓冲与文件两侧按记录 id 去重（id 为空的记录退回
        ``type@timestamp_ms`` 键），当前运行中的事件两侧并存时不重复。

        记录时刻晚于场次结束时刻的一律丢弃：场次关闭后写入的条目仍可能带着
        该场次的 id（收尾事件、或诊断文件在同一小时段落盘的后继条目），不过
        滤会让回看尾部混入关闭之后的事件。
        """
        merged: dict[str, EventRecord] = {}
        window_end_ms = ended_at_ms if ended_at_ms is not None else now_ms()

        if self.event_history is not None:
            # 环形缓冲容量即上限：按场过滤后全量取出，与文件侧去重合并
            for record in self.event_history.get_by_session(live_session_id, limit=10_000):
                if record.timestamp_ms > window_end_ms:
                    continue
                if self._in_window(record, before_timestamp_ms, after_timestamp_ms):
                    merged[self._dedupe_key(record)] = record

        days_pruned = False
        if self.events_dir is not None:
            records, days_pruned = self._collect_from_files(
                live_session_id=live_session_id,
                started_at_ms=started_at_ms,
                ended_at_ms=ended_at_ms,
                before_timestamp_ms=before_timestamp_ms,
                after_timestamp_ms=after_timestamp_ms,
                window_end_ms=window_end_ms,
            )
            for record in records:
                merged[self._dedupe_key(record)] = record

        ordered = sorted(merged.values(), key=lambda record: record.timestamp_ms)
        return SessionEventWindow(records=ordered, days_pruned=days_pruned)

    # ------------------------------------------------------------------ #
    # 内部实现                                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _in_window(
        record: EventRecord,
        before_timestamp_ms: Optional[int],
        after_timestamp_ms: Optional[int] = None,
    ) -> bool:
        if before_timestamp_ms is not None and record.timestamp_ms >= before_timestamp_ms:
            return False
        if after_timestamp_ms is not None and record.timestamp_ms <= after_timestamp_ms:
            return False
        return True

    @staticmethod
    def _dedupe_key(record: EventRecord) -> str:
        if record.id:
            return record.id
        return f"{record.type}@{record.timestamp_ms}"

    def _collect_from_files(
        self,
        *,
        live_session_id: int,
        started_at_ms: int,
        ended_at_ms: Optional[int],
        before_timestamp_ms: Optional[int],
        after_timestamp_ms: Optional[int],
        window_end_ms: int,
    ) -> tuple[List[EventRecord], bool]:
        events_dir = self.events_dir
        if events_dir is None or not events_dir.is_dir():
            # 诊断根目录都不存在：视为全部缺失（降级信号），非错误
            return [], True

        first_day = datetime.fromtimestamp(started_at_ms / 1000).date()
        last_day = datetime.fromtimestamp(window_end_ms / 1000).date()
        if (last_day - first_day).days > _MAX_SCAN_DAYS:
            last_day = first_day + timedelta(days=_MAX_SCAN_DAYS)
            logger.warning(f"场次 {live_session_id} 时间跨度超过 {_MAX_SCAN_DAYS} 天，事件扫描截断至该上界")

        records: List[EventRecord] = []
        days_pruned = False
        day = first_day
        while day <= last_day:
            day_dir = events_dir / day.strftime("%Y-%m-%d")
            if not day_dir.is_dir():
                days_pruned = True
            else:
                for hour_file in sorted(day_dir.glob("*.jsonl")):
                    records.extend(
                        self._read_hour_file(
                            hour_file,
                            live_session_id=live_session_id,
                            before_timestamp_ms=before_timestamp_ms,
                            after_timestamp_ms=after_timestamp_ms,
                            window_end_ms=window_end_ms,
                        )
                    )
            day += timedelta(days=1)

        records.sort(key=lambda record: record.timestamp_ms)
        return records, days_pruned

    def _read_hour_file(
        self,
        path: Path,
        *,
        live_session_id: int,
        before_timestamp_ms: Optional[int],
        after_timestamp_ms: Optional[int],
        window_end_ms: int,
    ) -> List[EventRecord]:
        records: List[EventRecord] = []
        malformed = 0
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("记录行不是 JSON 对象")
                        data = row.get("data")
                        if not isinstance(data, dict) or data.get("live_session_id") != live_session_id:
                            continue
                        timestamp_ms = int(row.get("timestamp_ms", 0))
                        if timestamp_ms > window_end_ms:
                            continue
                        if before_timestamp_ms is not None and timestamp_ms >= before_timestamp_ms:
                            continue
                        if after_timestamp_ms is not None and timestamp_ms <= after_timestamp_ms:
                            continue
                        if not is_replay_event_type(str(row.get("type", ""))):
                            continue
                        records.append(EventRecord.model_validate(row))
                    except Exception:
                        malformed += 1
        except OSError as e:
            logger.warning(f"读取诊断事件文件失败，跳过: {path} ({e})")
            return records
        if malformed:
            logger.debug(f"诊断事件文件存在无法解析的行（已跳过 {malformed} 行）: {path}")
        return records


def _payload_matches(value: Any, needle: str) -> bool:
    """载荷里是否出现关键词（字典的键与值都算，字符串大小写不敏感）。"""
    if isinstance(value, str):
        return needle in value.lower()
    if isinstance(value, dict):
        for key, item in value.items():
            if needle in str(key).lower():
                return True
            if _payload_matches(item, needle):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_payload_matches(item, needle) for item in value)
    return False


def record_matches_keyword(record: EventRecord, keyword: str) -> bool:
    """事件记录是否命中关键词：事件名、摘要或载荷里出现关键词。

    载荷逐层展开，工具调用的入参与结果因此可被搜到；键名也参与匹配，
    搜参数名（如 "reply"）能命中对应调用。
    """
    needle = keyword.strip().lower()
    if not needle:
        return False
    if needle in record.type.lower():
        return True
    if needle in (record.summary or "").lower():
        return True
    return _payload_matches(record.data, needle)


__all__ = [
    "SessionEventReader",
    "SessionEventWindow",
    "is_replay_event_type",
    "trim_long_strings",
    "record_matches_keyword",
    "REPLAY_EVENT_TYPES",
    "REPLAY_EVENT_PREFIXES",
    "MAX_FIELD_STRING_LEN",
]
