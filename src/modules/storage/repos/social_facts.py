"""SocialFactRepo —— 游戏社交事实仓储（``game_social_facts``）。

一行 = 一条"当前游戏环境里人与人怎么相处"的可核对事实。与承诺表同构：
行级状态、证据可核、人工锁。

写入路径有两条，都经本仓储：

- 场内：主播 Agent 的 ``streamer_social_fact`` 工具（Planner 规划器调用），
  登记一条新事实或用新行取代旧行；
- 下播整理的第四次调用：归纳"她的角色"这类行、补漏、修正场内写歪的行。

存储层的硬约束（都在这里，不靠调用方自觉）：

- **kind 必须是六类之一**；
- **空引文行只允许归纳类两行**（``her_role`` / ``open_question``）——其余四类
  必须带可核对的原文依据；
- **人工锁的行拒改**：``human_locked=1`` 的行既不能被改，也不能被取代
  （运营者改过即定案，整理与工具都不得动，只能删）；
- **取代是链式的**：新行落库时把旧行标成 ``superseded`` 并回填
  ``superseded_by``，旧行保留备查、不再注入。

事实过时用取代表达，不物理删除——历史归场次档案。
"""

from __future__ import annotations

import sqlite3
from typing import Dict, List, Optional, Sequence

from src.modules.storage.migrations._common import table_exists
from src.modules.storage.models.social_facts import (
    QUOTE_OPTIONAL_KINDS,
    SOCIAL_FACT_KINDS,
    EvidenceHit,
    NewSocialFact,
    SocialFact,
    can_supersede_social_fact_kind,
)
from src.modules.storage.repos._base import BaseRepo, like_contains as _like_contains
from src.modules.storage.repos.memory_index import purge_source_index_rows
from src.modules.utils.time_utils import now_ms

__all__ = [
    "SocialFactRepo",
    "delete_social_fact_row",
    "delete_social_facts_by_session",
    "insert_social_fact_row",
    "reopen_social_facts_superseded_by_session",
    "supersede_social_fact_row",
]

# 读面列（与 SocialFact 字段一一对应）
_SOCIAL_FACT_COLUMNS = (
    "id, game, save_id, save_name, kind, text, quote, evidence_chat_id,"
    " evidence_game_chat_id, status, superseded_by, human_locked,"
    " created_session_id, updated_session_id, created_at_ms, updated_at_ms"
)


class SocialFactRepo(BaseRepo):
    """``game_social_facts`` 表的读写面。"""

    async def insert_fact(
        self,
        *,
        kind: str,
        text: str,
        quote: str = "",
        game: str = "",
        save_id: str = "",
        save_name: str = "",
        evidence_chat_id: Optional[int] = None,
        evidence_game_chat_id: Optional[int] = None,
        supersedes_id: Optional[int] = None,
        human_locked: int = 0,
        created_session_id: Optional[int] = None,
        updated_session_id: Optional[int] = None,
        now_ms_value: Optional[int] = None,
    ) -> Optional[int]:
        """登记一条事实，返回新行号；不满足存储层约束时返回 None。

        ``supersedes_id`` 给定时同时完成取代：旧行标 ``superseded`` 并回填
        ``superseded_by``。旧行是人工锁、状态不是 active、或 kind 与新行
        不同类时，整条登记不落库（返回 None）。
        """
        fact = NewSocialFact(
            kind=kind,
            text=text,
            quote=quote,
            game=game or "",
            save_id=save_id or "",
            save_name=save_name or "",
            evidence_chat_id=evidence_chat_id,
            evidence_game_chat_id=evidence_game_chat_id,
            supersedes_id=supersedes_id,
            human_locked=int(human_locked),
            created_session_id=created_session_id,
            updated_session_id=updated_session_id,
        )
        ts = int(now_ms_value if now_ms_value is not None else now_ms())

        def _exec() -> Optional[int]:
            with self._manager.transaction() as conn:
                return insert_social_fact_row(conn, fact=fact, now_ms_value=ts)

        return await self._run_in_executor(_exec)

    async def get_fact(self, *, fact_id: int) -> Optional[SocialFact]:
        """按主键取一条事实；不存在返回 None。"""

        def _exec() -> Optional[SocialFact]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_SOCIAL_FACT_COLUMNS} FROM game_social_facts WHERE id=?",  # noqa: S608 列为代码内常量
                    (int(fact_id),),
                ).fetchone()
                return SocialFact.model_validate(dict(row)) if row else None

        return await self._run_in_executor(_exec)

    async def list_active_facts(
        self,
        *,
        game: Optional[str] = None,
        save_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[SocialFact]:
        """现行事实（``status='active'``），人工锁定优先、最近更新在前。

        库里完整保留当前存档全部仍有效的 ``active`` 事实，不按提示词展示名额截断或伪造
        ``superseded``；展示层（参考段、线索召回、结算材料）在读取侧自行按预算做 Top-K 切片。
        ``save_id`` 给了就只取该存档下的事实；存档为空串的行走"整游戏一本"的口径——
        同一存档下的事实与整游戏通用的事实都算数（不分环境的游戏里根本没有存档这一层）。
        """
        conditions: List[str] = ["status='active'"]
        params: List[object] = []
        if game is not None:
            conditions.append("game=?")
            params.append(game)
        if save_id is not None:
            conditions.append("(save_id=? OR save_id='')")
            params.append(save_id)
        params.append(max(1, int(limit)))
        where_clause = " AND ".join(conditions)

        def _exec() -> List[SocialFact]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_SOCIAL_FACT_COLUMNS} FROM game_social_facts WHERE {where_clause}"  # noqa: S608 条件由固定片段拼成
                    " ORDER BY human_locked DESC, updated_at_ms DESC, id DESC LIMIT ?",
                    params,
                ).fetchall()
                return [SocialFact.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def find_evidence(self, *, live_session_id: int, message_id: str) -> List[EvidenceHit]:
        """按"本场 + 消息号"找依据行：只在弹幕观众行与游戏公屏非她本人的行里找（她自己的话不能给自己作证）。

        返回全部命中（调用方按"恰好一行"判定）；游戏公屏占位行（认不出是谁、没存原话）也在结果里，原文为空串。
        """
        mid = (message_id or "").strip()
        if not mid:
            return []

        def _exec() -> List[EvidenceHit]:
            with self._manager.transaction() as conn:
                chats = conn.execute(
                    "SELECT id, content FROM live_chat WHERE live_session_id=? AND message_id=? AND sender_role='viewer'",
                    (int(live_session_id), mid),
                ).fetchall()
                games = conn.execute(
                    "SELECT id, content, game, save_id, save_name FROM game_chat"
                    " WHERE live_session_id=? AND message_id=? AND direction IN ('player', 'other')",
                    (int(live_session_id), mid),
                ).fetchall()
            hits = [
                EvidenceHit(source="chat", row_id=int(row["id"]), content=str(row["content"] or "")) for row in chats
            ]
            hits.extend(
                EvidenceHit(
                    source="game_chat",
                    row_id=int(row["id"]),
                    content=str(row["content"] or ""),
                    game=str(row["game"] or ""),
                    save_id=str(row["save_id"] or ""),
                    save_name=str(row["save_name"] or ""),
                )
                for row in games
            )
            return hits

        return await self._run_in_executor(_exec)

    async def list_facts_by_ids(self, *, fact_ids: Sequence[int]) -> List[SocialFact]:
        """按主键取多行（回忆工具把检索结果还原成行用），按给定先后；不存在的跳过。"""
        ids = [int(item) for item in dict.fromkeys(fact_ids)]
        if not ids:
            return []

        def _exec() -> List[SocialFact]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_SOCIAL_FACT_COLUMNS} FROM game_social_facts WHERE id IN ({placeholders})",  # noqa: S608
                    ids,
                ).fetchall()
            by_id = {int(row["id"]): SocialFact.model_validate(dict(row)) for row in rows}
            return [by_id[item] for item in ids if item in by_id]

        return await self._run_in_executor(_exec)

    async def count_facts_by_kind(self, *, game: Optional[str] = None, save_id: Optional[str] = None) -> Dict[str, int]:
        """现行事实按类计数（防刷屏上限判定与工具回执用）；存档口径与 ``list_active_facts`` 一致。"""
        conditions: List[str] = ["status='active'"]
        params: List[object] = []
        if game is not None:
            conditions.append("game=?")
            params.append(game)
        if save_id is not None:
            conditions.append("(save_id=? OR save_id='')")
            params.append(save_id)
        where_clause = " AND ".join(conditions)

        def _exec() -> Dict[str, int]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT kind, COUNT(*) FROM game_social_facts WHERE {where_clause} GROUP BY kind",  # noqa: S608
                    params,
                ).fetchall()
            return {str(row[0]): int(row[1]) for row in rows}

        return await self._run_in_executor(_exec)

    async def lock_fact(self, *, fact_id: int, updated_at_ms: Optional[int] = None) -> bool:
        """把一行标成人工锁（运营者改过即锁：之后整理与工具都不得改或取代）。"""
        ts = int(updated_at_ms if updated_at_ms is not None else now_ms())

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "UPDATE game_social_facts SET human_locked=1, updated_at_ms=? WHERE id=?",
                    (ts, int(fact_id)),
                )
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def delete_fact(self, *, fact_id: int) -> bool:
        """彻底删掉一行（运营者删除；人工锁的行也可删——锁只挡改，不挡删）。"""

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                return delete_social_fact_row(conn, fact_id=int(fact_id))

        return await self._run_in_executor(_exec)

    async def insert_facts(
        self,
        *,
        facts: Sequence[NewSocialFact],
        now_ms_value: Optional[int] = None,
    ) -> List[int]:
        """批量写入（下播整理用）：逐条走同一套约束，返回落库的行号。

        一条不合法不影响其余（逐条独立判断），不合法的那条不进结果里——
        调用方据此把"没登记成的"写进整理报告。
        """
        written: List[int] = []
        for fact in facts:
            fact_id = await self.insert_fact(
                kind=fact.kind,
                text=fact.text,
                quote=fact.quote,
                game=fact.game,
                save_id=fact.save_id,
                save_name=fact.save_name,
                evidence_chat_id=fact.evidence_chat_id,
                evidence_game_chat_id=fact.evidence_game_chat_id,
                supersedes_id=fact.supersedes_id,
                human_locked=fact.human_locked,
                created_session_id=fact.created_session_id,
                updated_session_id=fact.updated_session_id,
                now_ms_value=now_ms_value,
            )
            if fact_id is not None:
                written.append(fact_id)
        return written

    async def supersede_fact(
        self,
        *,
        fact_id: int,
        superseded_by: int,
        updated_at_ms: Optional[int] = None,
    ) -> bool:
        """把一行标成被取代（旧行保留备查，不再注入）。

        人工锁的行拒改：返回 False 表示没改到。
        """
        ts = int(updated_at_ms if updated_at_ms is not None else now_ms())

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                return supersede_social_fact_row(
                    conn,
                    fact_id=int(fact_id),
                    superseded_by=int(superseded_by),
                    updated_at_ms=ts,
                )

        return await self._run_in_executor(_exec)

    async def enqueue_danmaku_candidate(
        self,
        *,
        live_session_id: int,
        message_id: str,
        viewer_chat_id: int,
        viewer_quote: str,
        title: str,
        game: str = "",
        save_id: str = "",
        save_name: str = "",
        now_ms_value: Optional[int] = None,
    ) -> Optional[int]:
        """观众弹幕作证走观众待审候选通道：仅当主播本场已回应过该弹幕时写入 viewer_candidates。

        返回值：
        - 正整数：写入（或已存在）的待审候选主键，批准前对主播不可见；
        - ``-1``：同一弹幕或同标题候选曾被运营者驳回过，不再重复入列；
        - ``None``：主播本场尚未对该弹幕送达回应，不能入列跨场候选。
        """
        ts = int(now_ms_value if now_ms_value is not None else now_ms())
        mid = (message_id or "").strip()
        cleaned_title = (title or "").strip()[:30]
        if not mid or not cleaned_title:
            return None

        def _exec() -> Optional[int]:
            with self._manager.transaction() as conn:
                reply_row = conn.execute(
                    "SELECT id, content FROM live_chat"
                    " WHERE live_session_id=? AND sender_role='assistant'"
                    "   AND dropped_at_ms IS NULL AND reply_to_message_id=?"
                    " ORDER BY id DESC LIMIT 1",
                    (int(live_session_id), mid),
                ).fetchone()
                if reply_row is None:
                    return None
                rejected = conn.execute(
                    "SELECT 1 FROM viewer_candidates WHERE status='rejected' AND (viewer_chat_id=? OR title=?) LIMIT 1",
                    (int(viewer_chat_id), cleaned_title),
                ).fetchone()
                if rejected is not None:
                    return -1
                existing = conn.execute(
                    "SELECT id FROM viewer_candidates WHERE live_session_id=? AND reply_chat_id=? LIMIT 1",
                    (int(live_session_id), int(reply_row["id"])),
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])
                reply_quote = str(reply_row["content"] or "").strip()[:80]
                if not reply_quote:
                    return None
                cur = conn.execute(
                    "INSERT INTO viewer_candidates(live_session_id, kind, title, viewer_chat_id, viewer_quote,"
                    " reply_chat_id, reply_quote, game, save_id, save_name, created_at_ms, word)"
                    " VALUES (?, 'viewer_defined', ?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
                    (
                        int(live_session_id),
                        cleaned_title,
                        int(viewer_chat_id),
                        (viewer_quote or "").strip()[:80],
                        int(reply_row["id"]),
                        reply_quote,
                        game or None,
                        save_id or "",
                        save_name or "",
                        ts,
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_delete_evidence_from_player_game_chats(conn: sqlite3.Connection, *, player_id: int) -> int:
    """删掉由这位玩家的游戏公屏话作证的社交事实行，返回删除行数。

    必须在删 game_players 级联删掉 game_chat 之前调：evidence_game_chat_id 外键是
    SET NULL，级联后行还在、原话成无主残留。
    """
    if not table_exists(conn, "game_social_facts") or not table_exists(conn, "game_chat"):
        return 0
    cur = conn.execute(
        "DELETE FROM game_social_facts WHERE evidence_game_chat_id IN (SELECT id FROM game_chat WHERE player_id = ?)",
        (player_id,),
    )
    return int(cur.rowcount or 0)


def scrub_delete_evidence_from_viewer_chats(
    conn: sqlite3.Connection, *, viewer_ids: Sequence[int], external_ids: Sequence[str]
) -> int:
    """删掉由这些观众的弹幕作证的社交事实行（删观众时在删 live_chat 前调），返回删除行数。

    按观众 ID 与外部 ID 两个口径删：外键 evidence_chat_id 是 SET NULL，删弹幕后
    社交事实行还在、原话成无主残留。
    """
    if not table_exists(conn, "game_social_facts") or not table_exists(conn, "live_chat"):
        return 0
    deleted = 0
    if viewer_ids:
        vid_ph = ",".join("?" for _ in viewer_ids)
        cur = conn.execute(
            "DELETE FROM game_social_facts WHERE evidence_chat_id IN"  # noqa: S608 占位符由代码生成
            f" (SELECT id FROM live_chat WHERE sender_role = 'viewer' AND viewer_id IN ({vid_ph}))",
            list(viewer_ids),
        )
        deleted += int(cur.rowcount or 0)
    if external_ids:
        ext_ph = ",".join("?" for _ in external_ids)
        cur = conn.execute(
            "DELETE FROM game_social_facts WHERE evidence_chat_id IN"  # noqa: S608 占位符由代码生成
            f" (SELECT id FROM live_chat WHERE sender_role = 'viewer' AND sender_id IN ({ext_ph}))",
            list(external_ids),
        )
        deleted += int(cur.rowcount or 0)
    return deleted


def scrub_replace_nickname_in_social_facts(
    conn: sqlite3.Connection, *, nickname: str, label: str, session_ids: Optional[Sequence[int]] = None
) -> int:
    """社交事实正文与引用里出现该昵称的子串换成代称，返回受影响行数。

    ``session_ids`` 给了按创建/更新场次限定（没有场次归属的行——外来作证——也纳入）；
    给 ``None`` 按全表处理（玩家删除流程用：她在别的场次也可能点到他的名）。
    """
    if not nickname or not table_exists(conn, "game_social_facts"):
        return 0
    like_group = "(text LIKE ? ESCAPE '\\' OR quote LIKE ? ESCAPE '\\')"
    if session_ids is None:
        cur = conn.execute(
            f"UPDATE game_social_facts SET text = REPLACE(text, ?, ?), quote = REPLACE(quote, ?, ?) WHERE {like_group}",  # noqa: S608 占位符由代码生成
            [nickname, label, nickname, label, _like_contains(nickname), _like_contains(nickname)],
        )
        return int(cur.rowcount or 0)
    if not session_ids:
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    cur = conn.execute(
        "UPDATE game_social_facts SET text = REPLACE(text, ?, ?), quote = REPLACE(quote, ?, ?)"
        " WHERE ((created_session_id IN ({sid_ph}) OR updated_session_id IN ({sid_ph})"
        "         OR created_session_id IS NULL) AND {like_group})".format(sid_ph=sid_ph, like_group=like_group),
        [
            nickname,
            label,
            nickname,
            label,
            *session_ids,
            *session_ids,
            _like_contains(nickname),
            _like_contains(nickname),
        ],
    )
    return int(cur.rowcount or 0)


def supersede_social_fact_row(
    conn: sqlite3.Connection,
    *,
    fact_id: int,
    superseded_by: int,
    updated_session_id: Optional[int] = None,
    updated_at_ms: int,
) -> bool:
    """把一行现行事实标成被取代（旧行保留备查，不再注入），返回是否真的改到了行。

    人工锁的行拒改；行不是 active 也返回 False。``updated_session_id`` 为 None 时保留原值。
    被取代的行不再该收进派生索引，同一事务里清掉它的全文与向量索引行。
    """
    cur = conn.execute(
        "UPDATE game_social_facts SET status='superseded', superseded_by=?,"
        " updated_session_id=COALESCE(?, updated_session_id), updated_at_ms=?"
        " WHERE id=? AND status='active' AND human_locked=0",
        (int(superseded_by), updated_session_id, int(updated_at_ms), int(fact_id)),
    )
    if cur.rowcount <= 0:
        return False
    purge_source_index_rows(conn, source="social_fact", row_id=int(fact_id))
    return True


def delete_social_fact_row(conn: sqlite3.Connection, *, fact_id: int) -> bool:
    """彻底删掉一行事实（运营者删除；人工锁只挡改不挡删），返回是否真的删到了行。

    模块级函数供跨表事务内的调用方复用；删除触发器清全文行，这里再补删向量行防孤儿。
    """
    cur = conn.execute("DELETE FROM game_social_facts WHERE id=?", (int(fact_id),))
    if cur.rowcount <= 0:
        return False
    purge_source_index_rows(conn, source="social_fact", row_id=int(fact_id))
    return True


def delete_social_facts_by_session(conn: sqlite3.Connection, *, live_session_id: int) -> int:
    """删除某一场登记的全部事实，返回删除条数（场次改类型、删除场次时用）。

    模块级函数供跨表事务内的调用方复用同一条删除语句。
    """
    cur = conn.execute("DELETE FROM game_social_facts WHERE created_session_id=?", (int(live_session_id),))
    return int(cur.rowcount or 0)


def reopen_social_facts_superseded_by_session(
    conn: sqlite3.Connection, *, live_session_id: int, updated_at_ms: int
) -> int:
    """把"被这一场登记的新行取代"的旧行恢复成现行，返回条数（场次改成彩排时用）。

    必须在删掉这一场的行之前调用：superseded_by 的外键是 ON DELETE SET NULL，先删就认不出
    哪些旧行是被这一场取代的。恢复后的旧行最近更新场次回到它自己的登记场次。
    """
    cur = conn.execute(
        "UPDATE game_social_facts SET status='active', superseded_by=NULL,"
        " updated_session_id=created_session_id, updated_at_ms=?"
        " WHERE status='superseded'"
        " AND superseded_by IN (SELECT id FROM game_social_facts WHERE created_session_id=?)",
        (int(updated_at_ms), int(live_session_id)),
    )
    return int(cur.rowcount or 0)


def insert_social_fact_row(
    conn: sqlite3.Connection, *, fact: NewSocialFact, now_ms_value: int, skip_duplicate: bool = False
) -> Optional[int]:
    """在调用方的事务里登记一条事实（可同时取代旧行），返回新行号；不满足存储层约束时返回 None。

    约束：kind 是六类之一、正文非空；非归纳类必须带引文；取代目标须存在、现行、同类、没被运营者锁定。
    ``skip_duplicate`` 为真时，同一游戏同一存档里已有同类同句的现行行就不再写（下播整理重跑时防重复）。
    """
    fact_text = (fact.text or "").strip()
    fact_quote = (fact.quote or "").strip()
    if not fact_text or fact.kind not in SOCIAL_FACT_KINDS:
        return None
    if not fact_quote:
        # 非归纳类必须带可核对的原文依据；待弄清只允许运营者人工锁定后空引文保留，
        # 结算生成的 active open_question 没有来源证据一律拒写。
        if fact.kind not in QUOTE_OPTIONAL_KINDS:
            return None
        if fact.kind == "open_question" and not fact.human_locked:
            return None
    if fact.supersedes_id is not None:
        old = conn.execute(
            "SELECT kind, status, human_locked FROM game_social_facts WHERE id=?", (int(fact.supersedes_id),)
        ).fetchone()
        if old is None or int(old["human_locked"]) != 0 or str(old["status"]) != "active":
            # 不存在、人工锁或已失效的行不得被取代
            return None
        if not can_supersede_social_fact_kind(str(old["kind"]), fact.kind):
            # 除已证实事实结案待弄清（open_question）外，取代只在同类之间发生
            return None
    if skip_duplicate:
        same = conn.execute(
            "SELECT 1 FROM game_social_facts WHERE status='active' AND game=? AND save_id=? AND kind=? AND text=?",
            (fact.game or "", fact.save_id or "", fact.kind, fact_text),
        ).fetchone()
        if same is not None:
            return None
    ts = int(now_ms_value)
    cur = conn.execute(
        "INSERT INTO game_social_facts(game, save_id, save_name, kind, text, quote,"
        " evidence_chat_id, evidence_game_chat_id, status, superseded_by, human_locked,"
        " created_session_id, updated_session_id, created_at_ms, updated_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?, ?, ?, ?)",
        (
            fact.game or "",
            fact.save_id or "",
            fact.save_name or "",
            fact.kind,
            fact_text,
            fact_quote,
            fact.evidence_chat_id,
            fact.evidence_game_chat_id,
            int(fact.human_locked),
            fact.created_session_id,
            fact.updated_session_id,
            ts,
            ts,
        ),
    )
    new_id = int(cur.lastrowid or 0)
    if fact.supersedes_id is not None:
        # 旧行在此事务内已核过（现行、同类、未锁），取代条件必满足
        supersede_social_fact_row(
            conn,
            fact_id=int(fact.supersedes_id),
            superseded_by=new_id,
            updated_session_id=fact.updated_session_id,
            updated_at_ms=ts,
        )
    return new_id
