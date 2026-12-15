"""MaiGO 同步内容的旁路留档：签入成功载荷留档与接收内容留档。

「Maigo 同步」页同步内容页签的数据源。两类内容都是随时间变化的瞬时状态，
事后无法从本地库诚实重建：签入推送的承诺/事实集合取决于签入当时的库内容，
直播期收到的简报、话头与跨端便条只驻内存——所以在动作发生的当下按行追加
JSONL 留档。文件与 SQLite 库同目录（运行时数据，不入库）；条数超上限时原子
重写裁最旧，写失败只记警告、绝不阻断直播链路。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.modules.logging import get_logger

__all__ = ["CheckinSentLog", "JsonlLog", "ReceivedItemLog"]

logger = get_logger("MaiGOSyncLog")

# 留档条数上限：签入每场一条且载荷较大（百 KB 量级），接收条目小而频繁
_MAX_CHECKIN_ENTRIES = 100
_MAX_RECEIVED_ENTRIES = 500


class JsonlLog:
    """JSONL 追加留档基类（追加一行 / 读全文件逐行解析并吞坏行 / 全量重写）。

    ``max_entries=None`` 表示不设条数上限；传正整数时每次追加后超限即原子重写
    裁最旧。写失败只记警告、绝不阻断直播链路。
    """

    # 日志与警告消息里的文件族称呼，子类可换成自己的叫法（如待补推队列）
    log_label: str = "MaiGO 留档"

    def __init__(self, path: Optional[Path], *, max_entries: Optional[int] = None) -> None:
        self._path = Path(path) if path is not None else None
        self._max_entries = max(1, int(max_entries)) if max_entries is not None else None
        # 读缓存：文件 (mtime_ns, size) 键 → 解析行列表；追加/重写必改 size，键自然失效
        self._read_cache_key: Optional[Tuple[int, int]] = None
        self._read_cache: List[Dict[str, Any]] = []

    @property
    def enabled(self) -> bool:
        """是否已配置磁盘留档路径。"""
        return self._path is not None

    def stamp(self) -> Optional[Tuple[int, int]]:
        """落盘文件的 ``(mtime_ns, size)`` 缓存键；未配置路径或文件缺席时为 None。

        供观测面以同键缓存派生摘要——统计须与 ``read_all`` 针对同一文件、同一时刻
        取键，放在本类内而不是让调用方摸私有路径属性。
        """
        if self._path is None:
            return None
        try:
            stat = self._path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def read_all(self) -> List[Dict[str, Any]]:
        """读取全部留档行（自动跳过损坏 JSON 行并记录警告）。

        解析结果按 ``(mtime_ns, size)`` 缓存，键不变时不再重读文件（浏览页轮询每次
        请求都全量读取，签入载荷百 KB 量级）。返回列表浅拷贝：调用方（清单过滤、
        reverse、摘要派生）只改列表结构不就地改条目字典，条目可安全共享；粗粒度
        mtime 文件系统上同秒同长的追加可能漏失效，本机盘部署下不成立。
        """
        if self._path is None:
            return []
        stamp = self.stamp()
        if stamp is None:
            return []
        if stamp != self._read_cache_key:
            self._read_cache = self._parse_file()
            self._read_cache_key = stamp
        return list(self._read_cache)

    def _append_raw(self, record: Dict[str, Any]) -> None:
        """追加一行 JSONL（处理半行结尾并创建父目录）；OSError 交调用方处置。"""
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)  # type: ignore[union-attr]
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._path.open("a+b") as handle:  # type: ignore[union-attr]
            handle.seek(0, os.SEEK_END)
            if handle.tell() > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    line = "\n" + line
            handle.write(line.encode("utf-8"))

    def _append_record(self, record: Dict[str, Any]) -> None:
        """追加一行留档；写失败只记警告，不向直播链路抛出。"""
        if self._path is None:
            return
        try:
            self._append_raw(record)
            self._trim_if_exceeded()
        except OSError as exc:
            logger.warning(f"写入 {self.log_label} 失败（忽略，不影响同步）: {exc}", exc=exc)

    def _trim_if_exceeded(self) -> None:
        if self._max_entries is None or self._path is None:
            return
        records = self.read_all()
        if len(records) <= self._max_entries:
            return
        self._rewrite(records[-self._max_entries :])

    def _rewrite(self, records: Sequence[Dict[str, Any]]) -> None:
        """原子重写整个留档文件；写失败只记警告，保留旧文件内容。"""
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            text = "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n"
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning(f"重写 {self.log_label} 失败（忽略，不影响同步）: {exc}", exc=exc)

    def _parse_file(self) -> List[Dict[str, Any]]:
        try:
            raw = self._path.read_text(encoding="utf-8")  # type: ignore[union-attr]
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning(f"读取 {self.log_label} 失败: {exc}", exc=exc)
            return []
        records: List[Dict[str, Any]] = []
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                logger.warning(f"跳过损坏的 {self.log_label} 行: {stripped[:80]}")
                continue
            if isinstance(item, dict):
                records.append(item)
        return records


class CheckinSentLog(JsonlLog):
    """下播签入提交成功后的实际载荷留档（每场一条，丢弃场也留标记）。"""

    def __init__(self, path: Optional[Path], *, max_entries: int = _MAX_CHECKIN_ENTRIES) -> None:
        super().__init__(path, max_entries=max_entries)

    def append_sent(
        self,
        *,
        live_session_id: int,
        title: str,
        checkout_id: str,
        sent_at_ms: int,
        discarded: bool,
        payload: Dict[str, Any],
    ) -> None:
        """签入成功后追加一条留档；载荷即当次实际提交给 MaiGO 的请求体。"""
        self._append_record(
            {
                "live_session_id": int(live_session_id),
                "title": title,
                "checkout_id": checkout_id,
                "sent_at_ms": int(sent_at_ms),
                "discarded": bool(discarded),
                "payload": payload,
            }
        )


class ReceivedItemLog(JsonlLog):
    """直播期从 MaiGO 收到内容的留档（开播简报 / 跨端便条 / 话头选用）。"""

    def __init__(self, path: Optional[Path], *, max_entries: int = _MAX_RECEIVED_ENTRIES) -> None:
        super().__init__(path, max_entries=max_entries)

    def append_checkout_brief(
        self,
        *,
        live_session_id: int,
        title: str,
        stable_brief: str,
        live_context: str,
        save_brief: str,
        open_promises: List[Dict[str, Any]],
        topic_cards: List[Dict[str, Any]],
        person_count: int,
        received_at_ms: int,
    ) -> None:
        """开播签出成功后留档当次收到的简报、未了结承诺与鲜活话头。"""
        self._append_record(
            {
                "kind": "checkout_brief",
                "live_session_id": int(live_session_id),
                "title": title,
                "stable_brief": stable_brief,
                "live_context": live_context,
                "save_brief": save_brief,
                "open_promises": open_promises,
                "topic_cards": topic_cards,
                "person_count": int(person_count),
                "received_at_ms": int(received_at_ms),
            }
        )

    def append_signal(
        self,
        *,
        live_session_id: int,
        signal_id: int,
        kind: str,
        requester: str,
        content: str,
        status: str,
        reply_back: bool,
        reply_note: str,
        created_at_ms: int,
        received_at_ms: int,
    ) -> None:
        """收到跨端便条时留档（重复投递去重后只记首次）。"""
        self._append_record(
            {
                "kind": "signal",
                "live_session_id": int(live_session_id),
                "signal_id": int(signal_id),
                "signal_kind": kind,
                "requester": requester,
                "content": content,
                "status": status,
                "reply_back": bool(reply_back),
                "reply_note": reply_note,
                "created_at_ms": int(created_at_ms),
                "received_at_ms": int(received_at_ms),
            }
        )

    def append_board_messages(
        self,
        *,
        live_session_id: int,
        messages: List[Dict[str, Any]],
        received_via: str,
        received_at_ms: int,
    ) -> None:
        """收到留言板留言时留档（一条留言一行），``received_via`` 标明接收通道。"""
        base_session_id = int(live_session_id)
        base_at_ms = int(received_at_ms)
        for item in messages:
            record = dict(item)
            # 留言条目的编号字段在留言板协议里叫 id，留档行统一叫 message_id
            if "id" in record:
                record.setdefault("message_id", record.pop("id"))
            record["kind"] = "board_message"
            record["received_via"] = received_via
            record["live_session_id"] = base_session_id
            record["received_at_ms"] = base_at_ms
            self._append_record(record)

    def append_topic_used(
        self,
        *,
        live_session_id: int,
        seed_id: int,
        title: str,
        used_at_ms: int,
    ) -> None:
        """选用一条 MaiGO 鲜活话头时留档。"""
        self._append_record(
            {
                "kind": "topic_used",
                "live_session_id": int(live_session_id),
                "seed_id": int(seed_id),
                "title": title,
                "received_at_ms": int(used_at_ms),
            }
        )
