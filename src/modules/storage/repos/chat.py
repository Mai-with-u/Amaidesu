"""ChatRepo —— 直播明细表仓储（live_chat + gifts + super_chats + guards）。

四张明细表均带 simulated 贯穿列，详见 schema.py "命名硬规则"。本仓储承接
RoomMessagePayload → 表的写入入口与常见读路径；表结构权威在 schema.py，
本层不复制。付费三表（gifts / super_chats / guards）金额单位 = 平台最小
虚拟货币单位（B 站金瓜子），跨表聚合直接 SUM。

排序不变量：所有时间序列查询以 ``timestamp_ms`` 排序，禁止依赖 INSERT 顺序。
取"最近 N 条"必须先 DESC LIMIT，再 Python 内反转；直接 ASC LIMIT 会取到
最老的一批，破坏时间线回看的正确性。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, time as dt_time, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.modules.storage.models.chat import (
    ChatDateCount,
    ChatDensityBucket,
    DailyDanmakuCount,
    GiftRecord,
    GuardRecord,
    LiveChatMessage,
    SessionSpeaker,
    SessionSpeechMoment,
    SettleSpeechLine,
    SpeechDeleteResult,
    SuperChatRecord,
    ViewerSessionParticipation,
)
from src.modules.storage.repos._base import BaseRepo


def _like_contains(keyword: str) -> str:
    """把关键词包成 ``LIKE`` 的包含模式：``%`` / ``_`` / \\`` 按字面匹配。"""
    escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class ChatRepo(BaseRepo):
    """live_chat / gifts / super_chats 三张明细表的读写。"""

    async def insert_live_chat(
        self,
        *,
        live_session_id: int,
        timestamp_ms: int,
        sender_role: str,
        content: str,
        message_type: str,
        sender_id: Optional[str] = None,
        sender_name: Optional[str] = None,
        platform: str = "",
        message_id: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
        simulated: bool = False,
        viewer_id: Optional[int] = None,
        id_kind: str = "",
        utterance_id: Optional[str] = None,
        dropped_at_ms: Optional[int] = None,
        memory_refs: Optional[str] = None,
        emotion: Optional[str] = None,
        emotion_intensity: Optional[float] = None,
        reply_player_id: Optional[int] = None,
    ) -> int:
        """插入一条 live_chat 行，返回 lastrowid。

        ``message_id``（观众行）/ ``reply_to_message_id``（主播行）构成
        "主播发言回复了哪条弹幕"的关联键（互动分析数据来源）。观众行带
        ``viewer_id``（内部观众 ID）与 ``id_kind``（``sender_id`` 的 ID 种类）。
        ``emotion`` / ``emotion_intensity`` 仅主播发言行写入（回放按句复现
        情绪合成的数据来源），观众行保持默认 NULL。
        """

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO live_chat ("
                    "live_session_id, timestamp_ms, platform, sender_role, sender_id, sender_name,"
                    " content, message_type, message_id, reply_to_message_id, simulated, viewer_id, id_kind,"
                    " utterance_id, dropped_at_ms, memory_refs, emotion, emotion_intensity, reply_player_id"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        live_session_id,
                        timestamp_ms,
                        platform,
                        sender_role,
                        sender_id,
                        sender_name,
                        content,
                        message_type,
                        message_id,
                        reply_to_message_id,
                        1 if simulated else 0,
                        viewer_id,
                        id_kind,
                        utterance_id,
                        dropped_at_ms,
                        memory_refs,
                        emotion,
                        emotion_intensity,
                        reply_player_id,
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def mark_utterance_dropped(self, *, utterance_id: str, dropped_at_ms: int) -> bool:
        """按 ``utterance_id`` 给主播台词行写上没送达标记；命中台词行返回 True，未找到返回 False。"""

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "UPDATE live_chat SET dropped_at_ms = COALESCE(dropped_at_ms, ?) WHERE utterance_id = ?",
                    (int(dropped_at_ms), utterance_id),
                )
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def delete_speech_and_references(self, *, chat_id: int) -> Optional[SpeechDeleteResult]:
        """删除一句主播台词，并清掉挂在它上面的记录表引用（运营者从台词列表删句）。

        只处理 `sender_role='assistant'` 的行；观众弹幕的删除走隐私删除入口，不在这里。
        三张表在同一个事务里改完：场次档案行整行删除（它的唯一证据就是这句台词），承诺保留
        但清空原话（承诺本身仍是承诺，证据没了就只留标题），最后才删台词行本身。
        行不存在或不是主播台词时返回 None，调用方据此回 404。
        """

        def _exec() -> Optional[SpeechDeleteResult]:
            with self._manager.transaction() as conn:
                row = conn.execute("SELECT sender_role FROM live_chat WHERE id=?", (int(chat_id),)).fetchone()
                if row is None or str(row["sender_role"]) != "assistant":
                    return None
                archive_cur = conn.execute("DELETE FROM archive_lines WHERE evidence_chat_id=?", (int(chat_id),))
                commitments_cur = conn.execute(
                    "UPDATE commitments SET quote = CASE WHEN evidence_chat_id=? THEN '' ELSE quote END,"
                    " close_quote = CASE WHEN close_chat_id=? THEN '' ELSE close_quote END"
                    " WHERE evidence_chat_id=? OR close_chat_id=?",
                    (int(chat_id), int(chat_id), int(chat_id), int(chat_id)),
                )
                conn.execute("DELETE FROM live_chat WHERE id=?", (int(chat_id),))
                return SpeechDeleteResult(
                    deleted=True,
                    archive_lines_removed=int(archive_cur.rowcount or 0),
                    commitments_cleared=int(commitments_cur.rowcount or 0),
                )

        return await self._run_in_executor(_exec)

    async def insert_gift(
        self,
        *,
        live_session_id: int,
        timestamp_ms: int,
        platform: str = "",
        user_id: str,
        user_name: str,
        gift_name: str,
        quantity: int,
        gift_id: int = 0,
        unit_price: int = 0,
        total_price: int = 0,
        paid_price: int = 0,
        currency: str = "",
        guard_level: int = 0,
        fans_medal_level: int = 0,
        fans_medal_name: str = "",
        combo_id: str = "",
        combo_count: int = 0,
        combo_gift: bool = False,
        blind_gift_id: int = 0,
        msg_id: str = "",
        raw_data: Optional[str] = None,
        simulated: bool = False,
        viewer_id: Optional[int] = None,
        id_kind: str = "",
    ) -> int:
        """插入一条 gifts 行（付费明细全字段），返回 lastrowid。

        金额单位 = 平台最小虚拟货币单位（B 站金瓜子）；``total_price`` 取
        标价口径，实付另记 ``paid_price``；银瓜子（免费礼物）照常落库，
        付费统计按 ``currency`` 过滤。``raw_data`` 兜底完整原始 JSON。
        """

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO gifts ("
                    "live_session_id, timestamp_ms, platform, user_id, user_name,"
                    " gift_id, gift_name, quantity, unit_price, total_price, paid_price, currency,"
                    " guard_level, fans_medal_level, fans_medal_name,"
                    " combo_id, combo_count, combo_gift, blind_gift_id, msg_id, raw_data, simulated, viewer_id, id_kind"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        live_session_id,
                        timestamp_ms,
                        platform,
                        user_id,
                        user_name,
                        gift_id,
                        gift_name,
                        quantity,
                        unit_price,
                        total_price,
                        paid_price,
                        currency,
                        guard_level,
                        fans_medal_level,
                        fans_medal_name,
                        combo_id,
                        combo_count,
                        1 if combo_gift else 0,
                        blind_gift_id,
                        msg_id,
                        raw_data,
                        1 if simulated else 0,
                        viewer_id,
                        id_kind,
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def insert_super_chat(
        self,
        *,
        live_session_id: int,
        timestamp_ms: int,
        platform: str = "",
        user_id: str,
        user_name: str,
        message: str,
        total_price: int = 0,
        currency: str = "",
        start_time: int = 0,
        end_time: int = 0,
        guard_level: int = 0,
        fans_medal_level: int = 0,
        fans_medal_name: str = "",
        message_id: str = "",
        raw_data: Optional[str] = None,
        simulated: bool = False,
        viewer_id: Optional[int] = None,
        id_kind: str = "",
    ) -> int:
        """插入一条 super_chats 行（付费明细全字段），返回 lastrowid。

        ``total_price`` 单位 = 平台最小虚拟货币单位（B 站金瓜子）；
        ``start_time`` / ``end_time`` 为 SC 置顶周期（平台原值，Unix 秒）。
        """

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO super_chats ("
                    "live_session_id, timestamp_ms, platform, user_id, user_name, message,"
                    " total_price, currency, start_time, end_time,"
                    " guard_level, fans_medal_level, fans_medal_name, message_id, raw_data, simulated, viewer_id, id_kind"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        live_session_id,
                        timestamp_ms,
                        platform,
                        user_id,
                        user_name,
                        message,
                        total_price,
                        currency,
                        start_time,
                        end_time,
                        guard_level,
                        fans_medal_level,
                        fans_medal_name,
                        message_id,
                        raw_data,
                        1 if simulated else 0,
                        viewer_id,
                        id_kind,
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def insert_guard(
        self,
        *,
        live_session_id: int,
        timestamp_ms: int,
        platform: str = "",
        user_id: str,
        user_name: str,
        guard_level: int = 0,
        guard_num: int = 0,
        guard_unit: str = "",
        total_price: int = 0,
        currency: str = "",
        fans_medal_level: int = 0,
        fans_medal_name: str = "",
        msg_id: str = "",
        raw_data: Optional[str] = None,
        simulated: bool = False,
        viewer_id: Optional[int] = None,
        id_kind: str = "",
    ) -> int:
        """插入一条 guards 行（大航海开通/续费购买事件），返回 lastrowid。

        每次上舰/续费一条记录；"当前舰长"由应用层从最后记录 + 周期派生，
        周期存平台原值（``guard_num`` / ``guard_unit``）。
        """

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO guards ("
                    "live_session_id, timestamp_ms, platform, user_id, user_name,"
                    " guard_level, guard_num, guard_unit, total_price, currency,"
                    " fans_medal_level, fans_medal_name, msg_id, raw_data, simulated, viewer_id, id_kind"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        live_session_id,
                        timestamp_ms,
                        platform,
                        user_id,
                        user_name,
                        guard_level,
                        guard_num,
                        guard_unit,
                        total_price,
                        currency,
                        fans_medal_level,
                        fans_medal_name,
                        msg_id,
                        raw_data,
                        1 if simulated else 0,
                        viewer_id,
                        id_kind,
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def list_danmaku_by_date(
        self,
        date_str: str,
        *,
        simulated_only: bool = False,
    ) -> List[LiveChatMessage]:
        """取指定本地日期的全部弹幕行（``message_type='danmaku'``，时间正序）。

        回放引擎的数据源：业务表 ``live_chat`` 是消息流的单一事实源，录制
        回放不再依赖事件历史副本。``simulated_only=True`` 时仅返回录制时已
        标记 simulated 的行。
        """

        def _exec() -> List[LiveChatMessage]:
            clauses = [
                "message_type='danmaku'",
                "date(timestamp_ms / 1000, 'unixepoch', 'localtime') = ?",
            ]
            params: List[Any] = [date_str]
            if simulated_only:
                clauses.append("simulated=1")
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM live_chat WHERE " + " AND ".join(clauses) + " ORDER BY timestamp_ms ASC",
                    params,
                )
                return [LiveChatMessage.model_validate(dict(row)) for row in cur.fetchall()]

        return await self._run_in_executor(_exec)

    async def list_chat_dates_with_counts(self) -> List[ChatDateCount]:
        """列出 live_chat 有弹幕记录的本地日期及各日弹幕条数（``YYYY-MM-DD``，时间正序）。

        回放日期选择器的数据源：日期 + 条数一起返回，选择器可预告"这天有多少
        可回放内容"；无场次数据则返回空列表。
        """

        def _exec() -> List[ChatDateCount]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT date(timestamp_ms / 1000, 'unixepoch', 'localtime') AS d,"
                    " COUNT(*) AS n"
                    " FROM live_chat WHERE message_type='danmaku' GROUP BY d ORDER BY d"
                ).fetchall()
            return [
                ChatDateCount(date=str(row["d"]), danmaku_count=int(row["n"])) for row in rows if row["d"] is not None
            ]

        return await self._run_in_executor(_exec)

    async def list_recent_live_chat(
        self,
        *,
        live_session_id: int,
        limit: Optional[int] = 30,
        before_timestamp_ms: Optional[int] = None,
        after_timestamp_ms: Optional[int] = None,
        sender_role: Optional[str] = None,
    ) -> List[LiveChatMessage]:
        """按时间正序返回场次消息；limit=None 时完整读取，分页调用可指定条数。

        ``after_timestamp_ms`` 只保留严格晚于该时刻的行（范围查询下界，与
        before 游标对称）；范围超限时取靠窗口侧（新）的 ``limit`` 行。
        """

        def _exec() -> List[LiveChatMessage]:
            clauses = ["live_session_id=?"]
            params: List[Any] = [live_session_id]
            if sender_role is not None:
                clauses.append("sender_role=?")
                params.append(sender_role)
            if before_timestamp_ms is not None:
                clauses.append("timestamp_ms<?")
                params.append(before_timestamp_ms)
            if after_timestamp_ms is not None:
                clauses.append("timestamp_ms>?")
                params.append(after_timestamp_ms)
            # LLM 上下文读取完整场次；需要分页的界面仍可显式指定读取数量。
            suffix = ""
            if limit is not None:
                suffix = " LIMIT ?"
                params.append(limit)
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM live_chat WHERE " + " AND ".join(clauses) + " ORDER BY timestamp_ms DESC" + suffix,
                    params,
                )
                rows = [LiveChatMessage.model_validate(dict(row)) for row in cur.fetchall()]
            # DESC 取到的是 [新→旧]，反转回 [旧→新] 满足调用方约定
            return list(reversed(rows))

        return await self._run_in_executor(_exec)

    async def list_messages_by_user(
        self,
        *,
        user_id: str,
        since_timestamp_ms: int,
        limit: int = 50,
    ) -> List[LiveChatMessage]:
        """按用户过滤其发言历史（时间正序）。

        ``sender_id`` 只匹配 viewer 行；assistant 行的 sender_id 是主播名，
        不会混入该查询。
        """

        def _exec() -> List[LiveChatMessage]:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM live_chat WHERE sender_id=? AND timestamp_ms >= ? ORDER BY timestamp_ms ASC LIMIT ?",
                    (user_id, since_timestamp_ms, limit),
                )
                return [LiveChatMessage.model_validate(dict(row)) for row in cur.fetchall()]

        return await self._run_in_executor(_exec)

    async def count_session_details(self, *, live_session_id: int) -> int:
        """统计场次明细行数（live_chat + gifts + super_chats），供空场次判定。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT ("
                    "(SELECT COUNT(*) FROM live_chat WHERE live_session_id=?) + "
                    "(SELECT COUNT(*) FROM gifts WHERE live_session_id=?) + "
                    "(SELECT COUNT(*) FROM super_chats WHERE live_session_id=?)"
                    ") AS n",
                    (live_session_id, live_session_id, live_session_id),
                ).fetchone()
                return int(row["n"]) if row else 0

        return await self._run_in_executor(_exec)

    async def session_feed_totals(self, *, live_session_id: int) -> Dict[str, Any]:
        """本场累计三计数：主播发言条数、观众弹幕条数（排除模拟注入）、付费明细按币种金额合计。

        - 发言 = live_chat 中 sender_role='assistant' 的行（与单场记录的
          发言条数同一口径，见 ``list_assistant_speech_by_session``）
        - 弹幕 = sender_role='viewer' 且 message_type='danmaku' 且
          simulated=0 的行——模拟注入的观众消息不是观众（口径同
          dashboard inject-message）
        - 金额 = gifts ∪ super_chats 的 total_price 按币种分组合计（平台
          最小货币单位原值），付费折算由聚合层经 ``to_cny`` 处理
        - live_chat 子查询按 ``idx_live_chat_session_ts``（live_session_id
          前缀）取行；gifts / super_chats 按场次列过滤
        """

        def _exec() -> Dict[str, Any]:
            with self._manager.transaction() as conn:
                counts = conn.execute(
                    "SELECT"
                    " (SELECT COUNT(*) FROM live_chat WHERE live_session_id=? AND sender_role='assistant')"
                    "   AS speech_count,"
                    " (SELECT COUNT(*) FROM live_chat WHERE live_session_id=? AND sender_role='viewer'"
                    "   AND message_type='danmaku' AND simulated=0) AS danmaku_count",
                    (live_session_id, live_session_id),
                ).fetchone()
                totals: Dict[str, int] = {}
                for table in ("gifts", "super_chats"):
                    rows = conn.execute(
                        f"SELECT currency, COALESCE(SUM(total_price), 0) AS total FROM {table}"  # noqa: S608 表名为代码内常量
                        " WHERE live_session_id=? GROUP BY currency",
                        (live_session_id,),
                    ).fetchall()
                    for row in rows:
                        key = str(row["currency"] or "")
                        totals[key] = totals.get(key, 0) + int(row["total"])
                return {
                    "speech_count": int(counts["speech_count"]) if counts else 0,
                    "danmaku_count": int(counts["danmaku_count"]) if counts else 0,
                    "paid_total_by_currency": totals,
                }

        return await self._run_in_executor(_exec)

    async def session_feed_totals_batch(self, *, live_session_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """逐场累计三计数（``session_feed_totals`` 的多场批量版，场次列表页回填用）。

        口径与单场版一致（发言 = assistant 行；弹幕排除模拟注入；金额按
        币种分组合计原值）；请求里的每个场次都在返回里，无明细行的场次
        三项为零/空。调用方（页大小量级）一次 GROUP BY 取全，不逐场查询。
        """
        if not live_session_ids:
            return {}
        ids = [int(sid) for sid in live_session_ids]

        def _exec() -> Dict[int, Dict[str, Any]]:
            placeholders = ",".join("?" for _ in ids)
            result: Dict[int, Dict[str, Any]] = {
                sid: {"speech_count": 0, "danmaku_count": 0, "paid_total_by_currency": {}} for sid in ids
            }
            with self._manager.transaction() as conn:
                count_rows = conn.execute(
                    "SELECT live_session_id AS sid,"
                    " SUM(CASE WHEN sender_role='assistant' THEN 1 ELSE 0 END) AS speech_count,"
                    " SUM(CASE WHEN sender_role='viewer' AND message_type='danmaku' AND simulated=0"
                    "   THEN 1 ELSE 0 END) AS danmaku_count"
                    f" FROM live_chat WHERE live_session_id IN ({placeholders}) GROUP BY live_session_id",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchall()
                for row in count_rows:
                    totals = result[int(row["sid"])]
                    totals["speech_count"] = int(row["speech_count"] or 0)
                    totals["danmaku_count"] = int(row["danmaku_count"] or 0)
                for table in ("gifts", "super_chats"):
                    rows = conn.execute(
                        "SELECT live_session_id AS sid, currency, COALESCE(SUM(total_price), 0) AS total"
                        f" FROM {table} WHERE live_session_id IN ({placeholders})"
                        f" GROUP BY live_session_id, currency",  # noqa: S608 表名为代码内常量
                        ids,
                    ).fetchall()
                    for row in rows:
                        by_currency = result[int(row["sid"])]["paid_total_by_currency"]
                        key = str(row["currency"] or "")
                        by_currency[key] = by_currency.get(key, 0) + int(row["total"])
            return result

        return await self._run_in_executor(_exec)

    async def summarize_sessions(self, *, live_session_ids: List[int]) -> Dict[str, Any]:
        """场次复盘 chips 计数：弹幕/进入/礼物/SC 计数与金额（多场 IN 合并）。

        - 弹幕 = live_chat 中 sender_role='viewer' 且 message_type='danmaku' 的行
        - 进入 = live_chat 中 message_type='enter' 的行（进场提示）
        - 礼物/SC 计数取 gifts / super_chats 行数；金额按 currency 分组合计
          （平台最小货币单位原值），付费折算由聚合层经 ``to_cny`` 处理——
          银瓜子等免费币种自然落不进人民币合计
        """

        def _exec() -> Dict[str, Any]:
            placeholders = ",".join("?" for _ in live_session_ids)
            ids = [int(sid) for sid in live_session_ids]
            with self._manager.transaction() as conn:
                chat_row = conn.execute(
                    "SELECT"
                    " COALESCE(SUM(CASE WHEN sender_role='viewer' AND message_type='danmaku' THEN 1 ELSE 0 END), 0) AS danmaku_count,"
                    " COALESCE(SUM(CASE WHEN message_type='enter' THEN 1 ELSE 0 END), 0) AS enter_count"
                    f" FROM live_chat WHERE live_session_id IN ({placeholders})",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchone()
                gift_rows = conn.execute(
                    "SELECT currency, COALESCE(SUM(total_price), 0) AS total"
                    f" FROM gifts WHERE live_session_id IN ({placeholders}) GROUP BY currency",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchall()
                sc_rows = conn.execute(
                    "SELECT currency, COALESCE(SUM(total_price), 0) AS total"
                    f" FROM super_chats WHERE live_session_id IN ({placeholders}) GROUP BY currency",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchall()
                gift_count = conn.execute(
                    f"SELECT COUNT(*) AS n FROM gifts WHERE live_session_id IN ({placeholders})",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchone()
                sc_count = conn.execute(
                    f"SELECT COUNT(*) AS n FROM super_chats WHERE live_session_id IN ({placeholders})",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchone()
                return {
                    "danmaku_count": int(chat_row["danmaku_count"]) if chat_row else 0,
                    "enter_count": int(chat_row["enter_count"]) if chat_row else 0,
                    "gift_count": int(gift_count["n"]) if gift_count else 0,
                    "gift_total_by_currency": {str(r["currency"] or ""): int(r["total"]) for r in gift_rows},
                    "super_chat_count": int(sc_count["n"]) if sc_count else 0,
                    "super_chat_total_by_currency": {str(r["currency"] or ""): int(r["total"]) for r in sc_rows},
                }

        return await self._run_in_executor(_exec)

    async def count_danmaku_by_session(self, *, live_session_ids: List[int]) -> Dict[int, int]:
        """逐场弹幕计数（复盘对照分节用：多场一次查询，各场一行计数）。

        与 :meth:`summarize_sessions` 同口径（sender_role='viewer' 且
        message_type='danmaku'），但按 live_session_id 分组返回，不做跨场合并。
        """

        def _exec() -> Dict[int, int]:
            placeholders = ",".join("?" for _ in live_session_ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id, COUNT(*) AS n FROM live_chat"
                    " WHERE sender_role='viewer' AND message_type='danmaku'"
                    f" AND live_session_id IN ({placeholders}) GROUP BY live_session_id",  # noqa: S608 子句为代码内常量
                    [int(sid) for sid in live_session_ids],
                ).fetchall()
            return {int(row["live_session_id"]): int(row["n"]) for row in rows}

        return await self._run_in_executor(_exec)

    async def list_assistant_speech_by_session(self, *, live_session_ids: List[int]) -> List[SessionSpeechMoment]:
        """取场内主播发言时刻（sender_role='assistant'，时间正序），供节奏/沉默计算。"""

        def _exec() -> List[SessionSpeechMoment]:
            placeholders = ",".join("?" for _ in live_session_ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id, timestamp_ms FROM live_chat"
                    f" WHERE sender_role='assistant' AND live_session_id IN ({placeholders})"
                    " ORDER BY timestamp_ms",  # noqa: S608 子句为代码内常量
                    [int(sid) for sid in live_session_ids],
                ).fetchall()
                return [SessionSpeechMoment.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_session_memory_refs(self, *, live_session_id: int) -> List[str]:
        """本场她说过的台词里点名引用过的记忆编号（memory_refs 非空的行）。

        线索推送每批查一次：某个承诺的编号已经出现在本场台词的引用里，就是被用上了，
        本场不再推这张卡。确知没送到观众面前的台词不算"用上了"——`dropped_at_ms`
        非空的行排除，与回忆、下播整理的送达口径一致。
        """

        def _exec() -> List[str]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT memory_refs FROM live_chat"
                    " WHERE live_session_id=? AND sender_role='assistant'"
                    " AND memory_refs IS NOT NULL AND dropped_at_ms IS NULL",
                    (int(live_session_id),),
                ).fetchall()
                return [str(row[0]) for row in rows if row and row[0]]

        return await self._run_in_executor(_exec)

    async def list_session_replied_viewer_ids(self, *, live_session_id: int) -> List[int]:
        """本场她回应过的观众（内部观众 ID 去重；按回复关联键反查弹幕的发言人）。

        老观众在场一行只在"她本场还没回应过 ta"时出现，所以每批查一次。只有确知
        送到观众面前的台词才算回应（`dropped_at_ms` 非空的那几句没被听见）。
        """

        def _exec() -> List[int]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT v.viewer_id FROM live_chat c"
                    " JOIN live_chat v ON v.live_session_id = c.live_session_id"
                    "   AND v.message_id = c.reply_to_message_id AND v.sender_role='viewer'"
                    " WHERE c.live_session_id=? AND c.sender_role='assistant'"
                    "   AND c.dropped_at_ms IS NULL AND v.viewer_id IS NOT NULL",
                    (int(live_session_id),),
                ).fetchall()
                return [int(row[0]) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_session_speech_for_settle(self, *, live_session_id: int) -> List[SettleSpeechLine]:
        """本场她说过的全部台词（时间正序），附被回应弹幕的原文与发言人。

        下播整理的取料口：不抽样、不截断，先由整理侧按台词编号决定保留多少。
        被回应的弹幕取同场第一条同消息 ID 的观众行——回放数据里同一条弹幕可能落多行，
        取最早那行保证发言人稳定。
        """

        def _exec() -> List[SettleSpeechLine]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT c.id, c.timestamp_ms, c.content, c.dropped_at_ms, c.reply_to_message_id,"
                    " c.memory_refs, c.emotion, c.emotion_intensity,"
                    " v.content AS reply_content, v.viewer_id AS reply_viewer_id,"
                    " v.simulated AS reply_simulated, v.id AS reply_chat_id, c.reply_player_id"
                    " FROM live_chat c"
                    " LEFT JOIN live_chat v ON v.id = ("
                    "   SELECT MIN(v2.id) FROM live_chat v2"
                    "   WHERE v2.live_session_id = c.live_session_id"
                    "     AND v2.message_id = c.reply_to_message_id"
                    "     AND v2.sender_role = 'viewer'"
                    " )"
                    " WHERE c.live_session_id=? AND c.sender_role='assistant'"
                    " ORDER BY c.timestamp_ms ASC, c.id ASC",
                    (int(live_session_id),),
                ).fetchall()
                return [SettleSpeechLine.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_session_speech_utterance_ids(self, *, live_session_id: int) -> Dict[int, str]:
        """本场送到观众面前的台词行的发声编号（``live_chat`` 行主键 → ``utterance_id``）；没编号的行不返回。"""

        def _exec() -> Dict[int, str]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT id, utterance_id FROM live_chat"
                    " WHERE live_session_id=? AND sender_role='assistant'"
                    " AND dropped_at_ms IS NULL AND utterance_id IS NOT NULL AND utterance_id<>''",
                    (int(live_session_id),),
                ).fetchall()
            return {int(row["id"]): str(row["utterance_id"]) for row in rows}

        return await self._run_in_executor(_exec)

    async def count_session_viewer_cohorts(self, *, live_session_id: int, started_at_ms: int) -> Dict[str, int]:
        """单场观众构成：场内发言观众数 / 新观众数（历史首条发言落在本场）。

        新旧判定锚点 = 该观众（内部观众 ID）在全表的历史首条发言时刻：
        ``first_ms >= started_at_ms`` 即新观众（首 条发言就在本场）；回头观众由
        聚合层用 ``active_total - new`` 推得。全表 GROUP BY 只在复盘页低频触发。
        """

        def _exec() -> Dict[str, int]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS active_total,"
                    " COALESCE(SUM(CASE WHEN first_ms >= ? THEN 1 ELSE 0 END), 0) AS new_viewers"
                    " FROM ("
                    "  SELECT viewer_id, MIN(timestamp_ms) AS first_ms"
                    "  FROM live_chat"
                    "  WHERE sender_role='viewer' AND viewer_id IS NOT NULL"
                    "  GROUP BY viewer_id"
                    "  HAVING MAX(CASE WHEN live_session_id=? THEN 1 ELSE 0 END) = 1"
                    " )",
                    (int(started_at_ms), int(live_session_id)),
                ).fetchone()
                return {
                    "active_total": int(row["active_total"]) if row else 0,
                    "new_viewers": int(row["new_viewers"]) if row else 0,
                }

        return await self._run_in_executor(_exec)

    async def list_session_gifts(
        self,
        *,
        live_session_id: int,
        limit: int = 300,
        before_timestamp_ms: Optional[int] = None,
        after_timestamp_ms: Optional[int] = None,
    ) -> List[GiftRecord]:
        """取指定场次的礼物明细行（时间正序），供回看时间线合并。

        ``before_timestamp_ms`` 游标只保留严格早于该时刻的行（倒序取最近
        ``limit`` 行后反转回正序，与 list_recent_live_chat 同语义）；
        ``after_timestamp_ms`` 只保留严格晚于该时刻的行（范围查询下界）。
        """

        def _exec() -> List[GiftRecord]:
            clauses = ["live_session_id=?"]
            params: List[Any] = [live_session_id]
            if before_timestamp_ms is not None:
                clauses.append("timestamp_ms<?")
                params.append(before_timestamp_ms)
            if after_timestamp_ms is not None:
                clauses.append("timestamp_ms>?")
                params.append(after_timestamp_ms)
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM gifts WHERE " + " AND ".join(clauses) + " ORDER BY timestamp_ms DESC LIMIT ?",
                    params + [limit],
                )
                return list(reversed([GiftRecord.model_validate(dict(row)) for row in cur.fetchall()]))

        return await self._run_in_executor(_exec)

    async def list_session_super_chats(
        self,
        *,
        live_session_id: int,
        limit: int = 300,
        before_timestamp_ms: Optional[int] = None,
        after_timestamp_ms: Optional[int] = None,
    ) -> List[SuperChatRecord]:
        """取指定场次的 SC 明细行（时间正序），供回看时间线合并。

        ``before_timestamp_ms`` 游标语义同 list_session_gifts；
        ``after_timestamp_ms`` 只保留严格晚于该时刻的行（范围查询下界）。
        """

        def _exec() -> List[SuperChatRecord]:
            clauses = ["live_session_id=?"]
            params: List[Any] = [live_session_id]
            if before_timestamp_ms is not None:
                clauses.append("timestamp_ms<?")
                params.append(before_timestamp_ms)
            if after_timestamp_ms is not None:
                clauses.append("timestamp_ms>?")
                params.append(after_timestamp_ms)
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM super_chats WHERE " + " AND ".join(clauses) + " ORDER BY timestamp_ms DESC LIMIT ?",
                    params + [limit],
                )
                return list(reversed([SuperChatRecord.model_validate(dict(row)) for row in cur.fetchall()]))

        return await self._run_in_executor(_exec)

    async def search_session_live_chat(
        self,
        *,
        live_session_id: int,
        keyword: str,
        limit: int = 200,
    ) -> List[LiveChatMessage]:
        """按关键词检索本场消息（弹幕 / 发言 / 上舰）：正文或发送者昵称包含关键词。

        按时间正序返回最近 ``limit`` 条（取法与 list_recent_live_chat 一致：
        先按时间倒序取最近若干行，再反转回正序）。
        """

        def _exec() -> List[LiveChatMessage]:
            pattern = _like_contains(keyword)
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM live_chat WHERE live_session_id=?"
                    " AND (content LIKE ? ESCAPE '\\' OR sender_name LIKE ? ESCAPE '\\')"
                    " ORDER BY timestamp_ms DESC LIMIT ?",
                    (live_session_id, pattern, pattern, limit),
                )
                rows = [LiveChatMessage.model_validate(dict(row)) for row in cur.fetchall()]
            return list(reversed(rows))

        return await self._run_in_executor(_exec)

    async def search_session_gifts(
        self,
        *,
        live_session_id: int,
        keyword: str,
        limit: int = 200,
    ) -> List[GiftRecord]:
        """按关键词检索本场礼物明细行（礼物名或送礼者昵称包含关键词），时间正序。"""

        def _exec() -> List[GiftRecord]:
            pattern = _like_contains(keyword)
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM gifts WHERE live_session_id=?"
                    " AND (gift_name LIKE ? ESCAPE '\\' OR user_name LIKE ? ESCAPE '\\')"
                    " ORDER BY timestamp_ms DESC LIMIT ?",
                    (live_session_id, pattern, pattern, limit),
                )
                rows = [GiftRecord.model_validate(dict(row)) for row in cur.fetchall()]
            return list(reversed(rows))

        return await self._run_in_executor(_exec)

    async def search_session_super_chats(
        self,
        *,
        live_session_id: int,
        keyword: str,
        limit: int = 200,
    ) -> List[SuperChatRecord]:
        """按关键词检索本场 SC 明细行（SC 正文或付费者昵称包含关键词），时间正序。"""

        def _exec() -> List[SuperChatRecord]:
            pattern = _like_contains(keyword)
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "SELECT * FROM super_chats WHERE live_session_id=?"
                    " AND (message LIKE ? ESCAPE '\\' OR user_name LIKE ? ESCAPE '\\')"
                    " ORDER BY timestamp_ms DESC LIMIT ?",
                    (live_session_id, pattern, pattern, limit),
                )
                rows = [SuperChatRecord.model_validate(dict(row)) for row in cur.fetchall()]
            return list(reversed(rows))

        return await self._run_in_executor(_exec)

    async def list_viewer_dialogue(
        self,
        *,
        viewer_id: int,
        before_timestamp_ms: Optional[int] = None,
        limit: int = 30,
    ) -> List[LiveChatMessage]:
        """按观众取"对话批次"：其消息 + 主播对这些消息的回复，时间正序交织。

        分页以观众消息为主轴：先取该观众 ``limit`` 条消息（``before_timestamp_ms``
        为游标，DESC LIMIT 后反转），再按本批 ``message_id`` 反查
        ``sender_role='assistant' AND reply_to_message_id IN (...)`` 的回复行，
        两者按 ``(timestamp_ms, id)`` 合并正序返回。回复行时间必不早于其
        对应消息，因此交织序列单调。游标翻页时回复行不会跨批重复——每批
        只反查本批消息的关联回复。
        """

        def _exec() -> List[LiveChatMessage]:
            with self._manager.transaction() as conn:
                clauses = ["viewer_id=?", "sender_role='viewer'"]
                params: List[Any] = [int(viewer_id)]
                if before_timestamp_ms is not None:
                    clauses.append("timestamp_ms<?")
                    params.append(before_timestamp_ms)
                params.append(limit)
                cur = conn.execute(
                    "SELECT * FROM live_chat WHERE " + " AND ".join(clauses) + " ORDER BY timestamp_ms DESC LIMIT ?",
                    params,
                )
                viewer_rows = list(reversed([LiveChatMessage.model_validate(dict(row)) for row in cur.fetchall()]))
                message_ids = [row.message_id for row in viewer_rows if row.message_id]
                if not message_ids:
                    return viewer_rows
                placeholders = ",".join("?" * len(message_ids))
                reply_rows = conn.execute(
                    f"SELECT * FROM live_chat WHERE sender_role='assistant'"  # noqa: S608
                    f" AND reply_to_message_id IN ({placeholders}) ORDER BY timestamp_ms ASC",
                    message_ids,
                ).fetchall()
                merged = [*viewer_rows, *(LiveChatMessage.model_validate(dict(row)) for row in reply_rows)]
                merged.sort(key=lambda row: (row.timestamp_ms, row.id))
                return merged

        return await self._run_in_executor(_exec)

    async def get_viewer_activity_bounds(self, *, viewer_id: int) -> Optional[Tuple[int, int]]:
        """观众在明细三表中的时间边界 ``(first_ms, last_ms)``；无任何明细返回 None。

        覆盖 live_chat（发言）/ gifts / super_chats 三源取最小与最大——只送过
        礼没发过言的观众同样有"首次出现"可考。
        """

        def _exec() -> Optional[Tuple[int, int]]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT MIN(m) AS first_ms, MAX(m) AS last_ms FROM ("
                    " SELECT timestamp_ms AS m FROM live_chat WHERE viewer_id=? AND sender_role='viewer'"
                    " UNION ALL SELECT timestamp_ms FROM gifts WHERE viewer_id=?"
                    " UNION ALL SELECT timestamp_ms FROM super_chats WHERE viewer_id=?"
                    ")",
                    (int(viewer_id), int(viewer_id), int(viewer_id)),
                ).fetchone()
                if row is None or row["first_ms"] is None:
                    return None
                return int(row["first_ms"]), int(row["last_ms"])

        return await self._run_in_executor(_exec)

    async def list_viewer_gifts(self, *, viewer_id: int, limit: int = 100) -> List[GiftRecord]:
        """取观众的礼物明细行（时间倒序，最新在前）。"""

        def _exec() -> List[GiftRecord]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM gifts WHERE viewer_id=? ORDER BY timestamp_ms DESC LIMIT ?",
                    (int(viewer_id), limit),
                ).fetchall()
                return [GiftRecord.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_viewer_guards(self, *, viewer_id: int, limit: int = 100) -> List[GuardRecord]:
        """取观众的大航海开通/续费明细行（时间倒序，最新在前）。

        "当前舰长"的派生消费方按最后记录 + 周期自行判断，本层只供明细。
        """

        def _exec() -> List[GuardRecord]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM guards WHERE viewer_id=? ORDER BY timestamp_ms DESC LIMIT ?",
                    (int(viewer_id), limit),
                ).fetchall()
                return [GuardRecord.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_viewer_super_chats(self, *, viewer_id: int, limit: int = 100) -> List[SuperChatRecord]:
        """取观众的 SC 明细行（时间倒序，最新在前）。"""

        def _exec() -> List[SuperChatRecord]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM super_chats WHERE viewer_id=? ORDER BY timestamp_ms DESC LIMIT ?",
                    (int(viewer_id), limit),
                ).fetchall()
                return [SuperChatRecord.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_viewers_with_payment_history(self, *, viewer_ids: Sequence[int]) -> List[int]:
        """查这些观众里哪些在付费三表（礼物/SC/上舰）留过记录。

        判定口径 = 三表任一有该观众的行（不看金额、不看币种）——"这个人付过
        费"是社交判断的事实底座，银瓜子免费礼物同样说明他与房间有来往。
        入参为空时返回空表，不查库。
        """

        def _exec() -> List[int]:
            ids = sorted({int(v) for v in viewer_ids})
            if not ids:
                return []
            placeholders = ",".join("?" * len(ids))
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT viewer_id FROM gifts WHERE viewer_id IN ("  # noqa: S608 占位符由代码拼
                    + placeholders
                    + ") UNION SELECT viewer_id FROM super_chats WHERE viewer_id IN ("
                    + placeholders
                    + ") UNION SELECT viewer_id FROM guards WHERE viewer_id IN ("
                    + placeholders
                    + ")",
                    ids + ids + ids,
                ).fetchall()
                return [int(row["viewer_id"]) for row in rows]

        return await self._run_in_executor(_exec)

    async def summarize_viewer_contributions(self, *, viewer_id: int) -> Dict[str, float]:
        """观众贡献汇总：礼物总件数、付费总额（金瓜子，含礼物/SC）与 SC 条数。

        金额单位 = 平台最小虚拟货币单位（B 站金瓜子），礼物 ``total_price``
        与 SC ``total_price`` 同单位直接 SUM；展示层 ÷1000 = 元。
        **付费口径**：银瓜子（免费礼物）与空币种（调试数据）不计——与
        viewers 付费统计同一过滤语义。
        """

        def _exec() -> Dict[str, float]:
            with self._manager.transaction() as conn:
                gift_row = conn.execute(
                    "SELECT COALESCE(SUM(quantity), 0) AS n FROM gifts WHERE viewer_id=? AND currency NOT IN (?, ?)",
                    (int(viewer_id), "bilibili_silver_coin", ""),
                ).fetchone()
                sc_row = conn.execute(
                    "SELECT COALESCE(SUM(total_price), 0) AS amount, COUNT(*) AS n FROM super_chats"
                    " WHERE viewer_id=? AND currency NOT IN (?, ?)",
                    (int(viewer_id), "bilibili_silver_coin", ""),
                ).fetchone()
                gift_amount_row = conn.execute(
                    "SELECT COALESCE(SUM(total_price), 0) AS amount FROM gifts"
                    " WHERE viewer_id=? AND currency NOT IN (?, ?)",
                    (int(viewer_id), "bilibili_silver_coin", ""),
                ).fetchone()
                return {
                    "gift_total_count": int(gift_row["n"]) if gift_row else 0,
                    "gift_total_amount": int(gift_amount_row["amount"]) if gift_amount_row else 0,
                    "sc_total_amount": int(sc_row["amount"]) if sc_row else 0,
                    "sc_total_count": int(sc_row["n"]) if sc_row else 0,
                }

        return await self._run_in_executor(_exec)

    async def list_super_chats_since(
        self,
        *,
        live_session_id: int,
        since_ms: int,
        limit: int = 100,
    ) -> List[SuperChatRecord]:
        """取指定场次 ``since_ms`` 之后的 SC 明细行（时间正序）。

        事实提取的数据源之一：SC 不落 ``live_chat``，但它是观众主动说的
        完整话（最有价值的事实源），提取输入须额外并入时间窗内的 SC。
        """

        def _exec() -> List[SuperChatRecord]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM super_chats"
                    " WHERE live_session_id=? AND timestamp_ms>=?"
                    " ORDER BY timestamp_ms ASC LIMIT ?",
                    (live_session_id, since_ms, limit),
                ).fetchall()
                return [SuperChatRecord.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_viewer_sessions(self, *, viewer_id: int) -> List[ViewerSessionParticipation]:
        """观众参与过的场次：按场次聚合发言数与时间范围，最近参与在前。

        join ``live_sessions`` 取标题；场次行可能已删除（明细级联删除保证
        不会，标题缺省仍以 NULL 容忍历史数据）。
        """

        def _exec() -> List[ViewerSessionParticipation]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT lc.live_session_id, ls.title, COUNT(*) AS message_count,"
                    " MIN(lc.timestamp_ms) AS first_ms, MAX(lc.timestamp_ms) AS last_ms"
                    " FROM live_chat lc LEFT JOIN live_sessions ls ON ls.id=lc.live_session_id"
                    " WHERE lc.viewer_id=? AND lc.sender_role='viewer'"
                    " GROUP BY lc.live_session_id"
                    " ORDER BY first_ms DESC",
                    (int(viewer_id),),
                ).fetchall()
                return [ViewerSessionParticipation.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def daily_danmaku_counts(self, *, days: int = 30) -> List[DailyDanmakuCount]:
        """按本地日期聚合观众弹幕量（互动分析页折线数据），日期正序。

        只看 ``message_type='danmaku'``；``days`` 天前的本地零点起算。
        """

        start_dt = datetime.now() - timedelta(days=days)
        start_ms = int(datetime.combine(start_dt.date(), dt_time.min).timestamp() * 1000)

        def _exec() -> List[DailyDanmakuCount]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT date(timestamp_ms / 1000, 'unixepoch', 'localtime') AS day,"
                    " COUNT(*) AS count"
                    " FROM live_chat WHERE message_type='danmaku' AND timestamp_ms>=?"
                    " GROUP BY day ORDER BY day",
                    (start_ms,),
                ).fetchall()
                return [DailyDanmakuCount(day=str(row["day"]), count=int(row["count"])) for row in rows]

        return await self._run_in_executor(_exec)

    async def daily_viewer_message_counts(self, *, viewer_id: int, days: int = 90) -> List[DailyDanmakuCount]:
        """按本地日期聚合一位观众的发言行数（档案页活跃热力图数据），日期正序。

        口径 = ``live_chat`` 中该观众的消息行数（弹幕 / 上舰 / 进房标记行都算，
        与档案页时间线的观众行一致）；分日实现与 :meth:`daily_danmaku_counts`
        相同（本地零点起算、SQLite localtime 分日），只回有数据的日子。
        """

        start_dt = datetime.now() - timedelta(days=days)
        start_ms = int(datetime.combine(start_dt.date(), dt_time.min).timestamp() * 1000)

        def _exec() -> List[DailyDanmakuCount]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT date(timestamp_ms / 1000, 'unixepoch', 'localtime') AS day,"
                    " COUNT(*) AS count"
                    " FROM live_chat WHERE viewer_id=? AND timestamp_ms>=?"
                    " GROUP BY day ORDER BY day",
                    (int(viewer_id), start_ms),
                ).fetchall()
                return [DailyDanmakuCount(day=str(row["day"]), count=int(row["count"])) for row in rows]

        return await self._run_in_executor(_exec)

    async def count_session_density(
        self, *, live_session_id: int, bucket_start_ms: int, bucket_ms: int
    ) -> List[ChatDensityBucket]:
        """按时间桶统计本场聊天明细行数（切片页密度轨取数），桶起点正序。

        只回 COUNT 不拉内容；覆盖弹幕/台词等全部 live_chat 来源行。桶从
        ``bucket_start_ms`` 起算、每 ``bucket_ms`` 一桶，空桶不返回（由调用
        方补零成连续数组）。
        """

        def _exec() -> List[ChatDensityBucket]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT (timestamp_ms - ?) / ? AS bucket_index, COUNT(*) AS count"
                    " FROM live_chat WHERE live_session_id=? AND timestamp_ms>=?"
                    " GROUP BY bucket_index ORDER BY bucket_index",
                    (bucket_start_ms, bucket_ms, live_session_id, bucket_start_ms),
                ).fetchall()
                return [
                    ChatDensityBucket(
                        bucket_start_ms=bucket_start_ms + int(row["bucket_index"]) * bucket_ms,
                        count=int(row["count"]),
                    )
                    for row in rows
                ]

        return await self._run_in_executor(_exec)

    async def list_session_speakers(self, *, live_session_id: int, limit: int = 10) -> List[SessionSpeaker]:
        """本场发言最多的观众（按弹幕条数倒序），观众画像收播更新的候选来源。

        只统计 ``sender_role='viewer'`` 且已归到观众（带 ``viewer_id``）的行；
        ``user_name`` 是该观众本场留下的昵称之一（聚合近似，昵称权威在 viewers）。
        """
        page_limit = max(1, min(int(limit), 100))

        def _exec() -> List[SessionSpeaker]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT viewer_id, MAX(platform) AS platform, MAX(sender_name) AS user_name,"
                    " COUNT(*) AS message_count, MAX(timestamp_ms) AS last_ms"
                    " FROM live_chat"
                    " WHERE live_session_id=? AND sender_role='viewer' AND viewer_id IS NOT NULL"
                    " GROUP BY viewer_id"
                    " ORDER BY message_count DESC, last_ms DESC LIMIT ?",
                    (int(live_session_id), page_limit),
                ).fetchall()
                return [SessionSpeaker.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_session_viewer_messages(
        self,
        *,
        live_session_id: int,
        viewer_id: int,
        since_ms: int = 0,
        limit: int = 30,
    ) -> List[LiveChatMessage]:
        """某观众在本场、某时刻之后的弹幕（时间正序，最多 ``limit`` 条最近的）。

        常客印象的原料窗口：``since_ms`` 传该观众画像已整理到的时间点，只喂这之后的新话。
        先 DESC LIMIT 取最近一批，再反转回正序（排序不变量见模块说明）。
        """
        page_limit = max(1, min(int(limit), 200))

        def _exec() -> List[LiveChatMessage]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM live_chat"
                    " WHERE live_session_id=? AND viewer_id=? AND sender_role='viewer'"
                    " AND timestamp_ms>?"
                    " ORDER BY timestamp_ms DESC LIMIT ?",
                    (int(live_session_id), int(viewer_id), int(since_ms), page_limit),
                ).fetchall()
                return list(reversed([LiveChatMessage.model_validate(dict(row)) for row in rows]))

        return await self._run_in_executor(_exec)

    async def list_session_guards(self, *, live_session_id: int, limit: int = 100) -> List[GuardRecord]:
        """取指定场次的上舰明细行（时间正序），场次档案的付费原料。"""
        page_limit = max(1, min(int(limit), 500))

        def _exec() -> List[GuardRecord]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM guards WHERE live_session_id=? ORDER BY timestamp_ms DESC LIMIT ?",
                    (int(live_session_id), page_limit),
                ).fetchall()
                return list(reversed([GuardRecord.model_validate(dict(row)) for row in rows]))

        return await self._run_in_executor(_exec)

    # -------------------- 回忆工具（memory_recall）的检索面 --------------------

    async def list_speech_by_ids(self, *, chat_ids: Sequence[int]) -> List[LiveChatMessage]:
        """按主键取她播出了的台词（回忆工具把检索结果还原成台词行用）。

        只认已播出的：`sender_role='assistant'` 且 `dropped_at_ms IS NULL`；主键不存在或
        不是她播出的台词就不返回。按给定主键的先后排列。
        """
        ids = [int(chat_id) for chat_id in dict.fromkeys(chat_ids)]
        if not ids:
            return []

        def _exec() -> List[LiveChatMessage]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT * FROM live_chat WHERE id IN ({placeholders})"  # noqa: S608 占位符由代码拼
                    " AND sender_role='assistant' AND dropped_at_ms IS NULL",
                    ids,
                ).fetchall()
            by_id = {int(row["id"]): LiveChatMessage.model_validate(dict(row)) for row in rows}
            return [by_id[chat_id] for chat_id in ids if chat_id in by_id]

        return await self._run_in_executor(_exec)

    async def list_speech_neighbors(
        self,
        *,
        chat_ids: Sequence[int],
        window_ms: int = 30_000,
    ) -> Dict[int, Tuple[Optional[LiveChatMessage], Optional[LiveChatMessage]]]:
        """按主键批量取每句已播出台词在同场前后 ``window_ms`` 内紧邻的 ±1 句合格主播台词。

        严守跨场隐私边界：只查同一 ``live_session_id`` 下 ``sender_role='assistant'``、
        ``dropped_at_ms IS NULL`` 且正文非空的主播台词，观众弹幕与未送达废稿一律不纳入。
        """
        ids = [int(chat_id) for chat_id in dict.fromkeys(chat_ids)]
        if not ids:
            return {}
        span_ms = max(0, int(window_ms))

        def _exec() -> Dict[int, Tuple[Optional[LiveChatMessage], Optional[LiveChatMessage]]]:
            placeholders = ",".join("?" for _ in ids)
            result: Dict[int, Tuple[Optional[LiveChatMessage], Optional[LiveChatMessage]]] = {}
            with self._manager.transaction() as conn:
                anchors = conn.execute(
                    f"SELECT id, live_session_id, timestamp_ms FROM live_chat WHERE id IN ({placeholders})"  # noqa: S608
                    " AND sender_role='assistant' AND dropped_at_ms IS NULL",
                    ids,
                ).fetchall()
                for anchor in anchors:
                    anchor_id = int(anchor["id"])
                    session_id = int(anchor["live_session_id"])
                    anchor_ts = int(anchor["timestamp_ms"])
                    prev_row = conn.execute(
                        "SELECT * FROM live_chat"
                        " WHERE live_session_id=? AND sender_role='assistant' AND dropped_at_ms IS NULL"
                        " AND length(trim(content, ' ' || char(9) || char(10) || char(13))) > 0"
                        " AND id < ? AND ? - timestamp_ms BETWEEN 0 AND ?"
                        " ORDER BY timestamp_ms DESC, id DESC LIMIT 1",
                        (session_id, anchor_id, anchor_ts, span_ms),
                    ).fetchone()
                    next_row = conn.execute(
                        "SELECT * FROM live_chat"
                        " WHERE live_session_id=? AND sender_role='assistant' AND dropped_at_ms IS NULL"
                        " AND length(trim(content, ' ' || char(9) || char(10) || char(13))) > 0"
                        " AND id > ? AND timestamp_ms - ? BETWEEN 0 AND ?"
                        " ORDER BY timestamp_ms ASC, id ASC LIMIT 1",
                        (session_id, anchor_id, anchor_ts, span_ms),
                    ).fetchone()
                    prev_msg = LiveChatMessage.model_validate(dict(prev_row)) if prev_row is not None else None
                    next_msg = LiveChatMessage.model_validate(dict(next_row)) if next_row is not None else None
                    result[anchor_id] = (prev_msg, next_msg)
            return result

        return await self._run_in_executor(_exec)

    async def search_recall_danmaku(
        self,
        *,
        keywords: Sequence[str],
        live_session_id: int,
        limit: int = 8,
        newest_first: bool = True,
    ) -> List[LiveChatMessage]:
        """按关键词找某一场里的观众消息（回忆工具用；任一关键词命中即入选）。

        多个关键词按"或"连接：一条消息命中任一关键词就入选，按时间序返回；一条命中了几个
        关键词、最终留哪几条由调用方排序切片。回忆工具里"本场观众弹幕"永远限定本场
        （跨场回忆只走台词与档案），所以场次必须给。
        """

        def _exec() -> List[LiveChatMessage]:
            clauses = ["sender_role='viewer'", "live_session_id=?"]
            params: List[Any] = [int(live_session_id)]
            if keywords:
                like_clauses = []
                for keyword in keywords:
                    like_clauses.append("content LIKE ? ESCAPE '\\'")
                    params.append(_like_contains(keyword))
                clauses.append("(" + " OR ".join(like_clauses) + ")")
            order = "DESC" if newest_first else "ASC"
            params.append(max(1, int(limit)))
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM live_chat WHERE "
                    + " AND ".join(clauses)  # noqa: S608 子句为代码内常量
                    + f" ORDER BY timestamp_ms {order}, id {order} LIMIT ?",
                    params,
                ).fetchall()
                return [LiveChatMessage.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_chat_session_bounds(self) -> List[Tuple[int, int]]:
        """有明细的场次主键与该场最后一条明细的时刻（最近在前）。

        回忆工具据此把结果定位成"本场 / 上一场 / 之前"，并逐场读回档案行；
        场次先后按场内最后一条明细的时刻算，不读场次表。
        """

        def _exec() -> List[Tuple[int, int]]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id, MAX(timestamp_ms) AS last_ms FROM live_chat"
                    " GROUP BY live_session_id ORDER BY last_ms DESC, live_session_id DESC"
                ).fetchall()
                return [(int(row["live_session_id"]), int(row["last_ms"])) for row in rows]

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_delete_viewer_chats(conn: sqlite3.Connection, *, viewer_ids: Sequence[int]) -> int:
    """删除这些观众（本人与模拟回放副本）发出的观众弹幕行，返回删除行数。"""
    if not viewer_ids:
        return 0
    placeholders = ",".join("?" for _ in viewer_ids)
    cur = conn.execute(
        f"DELETE FROM live_chat WHERE sender_role = 'viewer' AND viewer_id IN ({placeholders})",  # noqa: S608 占位符由代码生成
        list(viewer_ids),
    )
    return int(cur.rowcount or 0)


def scrub_delete_unlinked_real_chats(conn: sqlite3.Connection, *, external_ids: Sequence[str]) -> int:
    """按外部 ID 兜底删除 viewer_id 为空的真实弹幕行，返回删除行数。

    v18 回填按 (platform, sender_id) 精确匹配，平台不一致的历史行 viewer_id 仍为空；
    删观众时这些真实弹幕按外部 ID 再删一遍，否则 ta 的弹幕与昵称会留在库里。
    """
    if not external_ids:
        return 0
    placeholders = ",".join("?" for _ in external_ids)
    cur = conn.execute(
        f"DELETE FROM live_chat WHERE sender_role = 'viewer' AND simulated = 0"  # noqa: S608 占位符由代码生成
        f" AND viewer_id IS NULL AND sender_id IN ({placeholders})",
        list(external_ids),
    )
    return int(cur.rowcount or 0)


def scrub_delete_simulated_chats(conn: sqlite3.Connection, *, external_ids: Sequence[str]) -> int:
    """删除与这些外部 ID 相同的模拟回放弹幕行（模拟观众建档前的回放副本），返回删除行数。"""
    if not external_ids:
        return 0
    placeholders = ",".join("?" for _ in external_ids)
    cur = conn.execute(
        f"DELETE FROM live_chat WHERE sender_role = 'viewer' AND simulated = 1 AND sender_id IN ({placeholders})",  # noqa: S608 占位符由代码生成
        list(external_ids),
    )
    return int(cur.rowcount or 0)


def scrub_replace_nickname_in_assistant_chats(
    conn: sqlite3.Connection, *, nickname: str, label: str, session_ids: Sequence[int]
) -> int:
    """指定场次里主播台词正文出现该昵称的子串换成代称，返回受影响行数。"""
    if not nickname or not session_ids:
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    cur = conn.execute(
        "UPDATE live_chat SET content = REPLACE(content, ?, ?)"
        f" WHERE (live_session_id IN ({sid_ph})) AND sender_role = 'assistant'"
        " AND (content LIKE ? ESCAPE '\\')",
        [nickname, label, *session_ids, _like_contains(nickname)],
    )
    return int(cur.rowcount or 0)


def scrub_payment_identity(conn: sqlite3.Connection, *, viewer_ids: Sequence[int], external_ids: Sequence[str]) -> None:
    """清空付费三表（gifts / super_chats / guards）的身份、昵称、留言与原始消息。

    金额与时刻保留（收入统计仍成立）；命中范围 = 观众 ID 命中或外部 ID 命中。
    """
    vid_ph = ",".join("?" for _ in viewer_ids)
    ext_clause = ""
    ext_params: List[object] = []
    if external_ids:
        ext_ph = ",".join("?" for _ in external_ids)
        ext_clause = f" OR user_id IN ({ext_ph})"
        ext_params = list(external_ids)

    params: List[object] = [*viewer_ids, *ext_params]
    conn.execute(
        f"UPDATE gifts SET viewer_id = NULL, user_id = '', user_name = '', id_kind = '',"  # noqa: S608
        f" fans_medal_name = '', raw_data = NULL WHERE viewer_id IN ({vid_ph}){ext_clause}",
        params,
    )
    conn.execute(
        f"UPDATE super_chats SET viewer_id = NULL, user_id = '', user_name = '', id_kind = '',"  # noqa: S608
        f" message = '', fans_medal_name = '', raw_data = NULL WHERE viewer_id IN ({vid_ph}){ext_clause}",
        params,
    )
    conn.execute(
        f"UPDATE guards SET viewer_id = NULL, user_id = '', user_name = '', id_kind = '',"  # noqa: S608
        f" fans_medal_name = '', raw_data = NULL WHERE viewer_id IN ({vid_ph}){ext_clause}",
        params,
    )


__all__ = ["ChatRepo"]
