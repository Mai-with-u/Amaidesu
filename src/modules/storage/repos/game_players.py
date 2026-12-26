"""GamePlayerRepo —— 游戏里的人仓储（game_players、互动、游戏公屏、观众关联）。

她在游戏里遇到的别的玩家按"游戏 + UUID"认：见到一次就更新最近的名字、见过的名字与存档、最近一次
见到的场次。只记和她发生过的互动；打招呼按场合并成一行计数，免得一位玩家蹲起一小时写出几百行。
游戏公屏只落游戏公屏（私聊不进），认不出是谁说的只占一行位置、不存原话。观众与玩家的对应只由运营者
确认后写入，只用来连带删除。

玩家自述（``player_candidates``）由下播整理在整理事务里写进待审区（:func:`replace_session_player_candidates`），
本场待审的整份替换；已批、已驳回的不动，驳回的留作去重依据。待审的列出后 14 天没人审就删，和观众候选同一个期限。
人在记忆页批准（可以先改标题）或驳回；批准过的只进这位玩家的玩家线索（他在游戏里找她时推），不进记忆摘要。
批错了可以撤销批准（回到待审，期限从撤销时重算），哪种状态的都可以整条删掉。批准、驳回、撤销、删除
各在同一事务里记一行 ``memory_edits``（``target = player_candidate``，动作带 ``player_`` 前缀，和观众候选的
批准驳回分开数）：只记动作、候选编号与时刻，不记标题和原话——自述会随删玩家、按句删、游戏公屏过期被级联删掉，
改动记录里留着文本就删不干净。

谁能建玩家（有 UUID、在线核对过、不在忘记名单上）由调用方判断；仓储只管读写。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.modules.storage.models.game_players import (
    GAME_CHAT_PLAYER,
    INTERACTION_GREET,
    INTERACTION_KINDS,
    MAX_PLAYER_ALIAS_CHARS,
    MAX_PLAYER_ALIASES,
    GameChatDirection,
    GameChatLine,
    GamePlayer,
    PendingPlayerCandidate,
    PlayerCandidate,
    PlayerInteraction,
    PlayerSave,
    PlayerStatement,
    ViewerPlayerLink,
    normalize_identity_note,
    normalize_player_aliases,
)
from src.modules.storage.migrations._common import table_exists
from src.modules.storage.repos._base import BaseRepo, like_contains as _like_contains
from src.modules.storage.repos.memory_review import MAX_REVIEW_TITLE_CHARS, MemoryReviewError, record_edit
from src.modules.storage.repos.viewer_candidates import CANDIDATE_EXPIRE_MS
from src.modules.types.game_save import OnlineMode, online_mode_of

_PLAYER_COLUMNS = (
    "id, game, uuid, name, names, aliases, identity_note, saves, first_session_id, first_seen_ms, last_session_id,"
    " last_seen_ms, forget_requested_at_ms"
)
_INTERACTION_COLUMNS = "id, player_id, live_session_id, save_id, save_name, kind, fact, at_ms"
_CHAT_COLUMNS = "id, live_session_id, game, direction, player_id, content, save_id, save_name, at_ms, message_id"
_CANDIDATE_COLUMNS = (
    "id, live_session_id, player_id, title, player_chat_id, player_quote, reply_game_chat_id, reply_live_chat_id,"
    " reply_quote, status, created_at_ms, decided_at_ms"
)


def _json_list(raw: Any) -> List[Any]:
    """读 JSON 列表列；写坏的当空列表（这几列只由本仓储写）。"""
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _player(row: Any) -> GamePlayer:
    current_name = str(row["name"])
    names = [str(name) for name in _json_list(row["names"]) if str(name)]
    aliases = normalize_player_aliases(
        [str(alias) for alias in _json_list(row["aliases"]) if str(alias)],
        display_name=current_name,
    )
    # 身份注记按运营者口径清洗：去多余空白、超长截断
    identity_note = normalize_identity_note(str(row["identity_note"] or ""))
    # 早先记下的存档没有账号验证一项：按 unknown 读
    saves = [
        PlayerSave(
            save_id=str(item.get("save_id") or ""),
            save_name=str(item.get("save_name") or ""),
            online_mode=online_mode_of(item.get("online_mode")),
        )
        for item in _json_list(row["saves"])
        if isinstance(item, dict) and item.get("save_id")
    ]
    return GamePlayer(
        id=int(row["id"]),
        game=str(row["game"]),
        uuid=str(row["uuid"]),
        name=current_name,
        names=names,
        aliases=aliases,
        identity_note=identity_note,
        saves=saves,
        first_session_id=row["first_session_id"],
        first_seen_ms=int(row["first_seen_ms"]),
        last_session_id=row["last_session_id"],
        last_seen_ms=int(row["last_seen_ms"]),
        forget_requested_at_ms=row["forget_requested_at_ms"],
    )


def _interaction(row: Any) -> PlayerInteraction:
    try:
        fact = json.loads(row["fact"] or "{}")
    except (TypeError, ValueError):
        fact = {}
    return PlayerInteraction(
        id=int(row["id"]),
        player_id=int(row["player_id"]),
        live_session_id=int(row["live_session_id"]),
        save_id=str(row["save_id"] or ""),
        save_name=str(row["save_name"] or ""),
        kind=str(row["kind"]),
        fact=fact if isinstance(fact, dict) else {},
        at_ms=int(row["at_ms"]),
    )


def _chat(row: Any) -> GameChatLine:
    return GameChatLine.model_validate(dict(row))


def replace_session_player_candidates(
    conn: sqlite3.Connection,
    *,
    live_session_id: int,
    candidates: Sequence[PendingPlayerCandidate],
    created_at_ms: int,
) -> int:
    """在整理事务里写本场的玩家自述：先删本场还在待审的，再写这一轮的；返回写了几条。

    已批、已驳回的不动（驳回的留作去重依据）。同一句他的话只写一条。
    """
    conn.execute("DELETE FROM player_candidates WHERE live_session_id=? AND status='pending'", (int(live_session_id),))
    written = 0
    seen: set[int] = set()
    for item in candidates:
        if int(item.player_chat_id) in seen:
            continue
        seen.add(int(item.player_chat_id))
        conn.execute(
            "INSERT INTO player_candidates(live_session_id, player_id, title, player_chat_id, player_quote,"
            " reply_game_chat_id, reply_live_chat_id, reply_quote, created_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(live_session_id),
                int(item.player_id),
                item.title,
                int(item.player_chat_id),
                item.player_quote,
                item.reply_game_chat_id,
                item.reply_live_chat_id,
                item.reply_quote,
                int(created_at_ms),
            ),
        )
        written += 1
    return written


def _candidate_row(conn: sqlite3.Connection, candidate_id: int) -> Any:
    """取一条玩家自述；不存在报 ``not_found``。"""
    row = conn.execute(
        f"SELECT {_CANDIDATE_COLUMNS} FROM player_candidates WHERE id=?",  # noqa: S608 常量列清单
        (int(candidate_id),),
    ).fetchone()
    if row is None:
        raise MemoryReviewError("not_found", f"玩家自述不存在: {candidate_id}")
    return row


def _log_candidate_edit(conn: sqlite3.Connection, row: Any, action: str, at_ms: int) -> None:
    """玩家自述的审核动作记一行改动记录：只记动作、候选编号与时刻，不记标题和原话（见模块说明）。"""
    record_edit(
        conn,
        live_session_id=int(row["live_session_id"]),
        target="player_candidate",
        archive_line_id=None,
        action=action,
        before="",
        after="",
        at_ms=int(at_ms),
        candidate_id=int(row["id"]),
    )


def _find_player_row(conn: sqlite3.Connection, *, game: str, uuid: str) -> Any:
    return conn.execute(
        f"SELECT {_PLAYER_COLUMNS} FROM game_players WHERE game=? AND uuid=?",  # noqa: S608 常量列清单
        (game, uuid),
    ).fetchone()


class GamePlayerRepo(BaseRepo):
    """游戏里的人的读写入口：见到玩家、记互动、游戏公屏落库、观众关联。"""

    async def meet_player(
        self,
        *,
        game: str,
        uuid: str,
        name: str,
        live_session_id: int,
        save_id: str = "",
        save_name: str = "",
        save_online_mode: OnlineMode = "unknown",
        at_ms: int,
    ) -> GamePlayer:
        """见到一位玩家：没见过就建一行；见过就更新名字、见过的名字与存档、最近一次见到的场次。

        同一个 UUID 改了名仍是同一行，新名字追加进见过的名字；同名不同 UUID 是两行。存档连同那台服务器
        验不验账号一起记，报了 on / off 的按最新的写，没报（unknown）不覆盖已知的。
        """
        uuid_key = uuid.strip().lower()
        shown = name.strip()

        def _exec() -> GamePlayer:
            with self._manager.transaction(immediate=True) as conn:
                row = _find_player_row(conn, game=game, uuid=uuid_key)
                if row is None:
                    # 第一次见到：首次与最近一次都是这一场
                    saves = (
                        [{"save_id": save_id, "save_name": save_name, "online_mode": save_online_mode}]
                        if save_id
                        else []
                    )
                    conn.execute(
                        "INSERT INTO game_players(game, uuid, name, names, saves, first_session_id, first_seen_ms,"
                        " last_session_id, last_seen_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            game,
                            uuid_key,
                            shown,
                            json.dumps([shown] if shown else [], ensure_ascii=False),
                            json.dumps(saves, ensure_ascii=False),
                            int(live_session_id),
                            int(at_ms),
                            int(live_session_id),
                            int(at_ms),
                        ),
                    )
                else:
                    # 见过：改了名追加进见过的名字，新存档追加进见过的存档（存档名、账号验证变了按最新的写）
                    current = _player(row)
                    names = list(current.names)
                    if shown and shown not in names:
                        names.append(shown)
                    saves = [item.model_dump() for item in current.saves]
                    if save_id:
                        known = next((item for item in saves if item["save_id"] == save_id), None)
                        if known is None:
                            saves.append({"save_id": save_id, "save_name": save_name, "online_mode": save_online_mode})
                        else:
                            if save_name:
                                known["save_name"] = save_name
                            # 这次没报账号验证（旧版 Mod、刚进世界）不抹掉早先报过的
                            if save_online_mode != "unknown":
                                known["online_mode"] = save_online_mode
                    conn.execute(
                        "UPDATE game_players SET name=?, names=?, saves=?, last_session_id=?, last_seen_ms=?"
                        " WHERE id=?",
                        (
                            shown or current.name,
                            json.dumps(names, ensure_ascii=False),
                            json.dumps(saves, ensure_ascii=False),
                            int(live_session_id),
                            max(int(at_ms), current.last_seen_ms),
                            current.id,
                        ),
                    )
                return _player(_find_player_row(conn, game=game, uuid=uuid_key))

        return await self._run_in_executor(_exec)

    async def find_player(self, *, game: str, uuid: str) -> Optional[GamePlayer]:
        """按游戏与 UUID 找玩家；没见过返回 None。"""

        def _exec() -> Optional[GamePlayer]:
            with self._manager.transaction() as conn:
                row = _find_player_row(conn, game=game, uuid=uuid.strip().lower())
                return _player(row) if row is not None else None

        return await self._run_in_executor(_exec)

    async def get_player(self, *, player_id: int) -> Optional[GamePlayer]:
        """按主键取玩家；不存在返回 None。"""

        def _exec() -> Optional[GamePlayer]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} FROM game_players WHERE id=?",  # noqa: S608 常量列清单
                    (int(player_id),),
                ).fetchone()
                return _player(row) if row is not None else None

        return await self._run_in_executor(_exec)

    async def list_players(self, *, game: Optional[str] = None, limit: int = 200) -> List[GamePlayer]:
        """玩家列表，最近见到的在前。"""

        def _exec() -> List[GamePlayer]:
            where, params = ("WHERE game=?", [game]) if game else ("", [])
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} FROM game_players {where}"  # noqa: S608 常量片段
                    " ORDER BY last_seen_ms DESC, id DESC LIMIT ?",
                    (*params, int(limit)),
                ).fetchall()
                return [_player(row) for row in rows]

        return await self._run_in_executor(_exec)

    async def set_aliases(self, *, player_id: int, aliases: Sequence[str]) -> GamePlayer:
        """运营者手动更新一位玩家的纯游戏侧常用称呼（不涉及任何观众关联，严禁向 LLM 工具暴露）。

        写入前清洗：去首尾与多余空白、保序去重、忽略空串与与当前名字完全相同的项；
        超出条数上限或单条长度上限时抛 ``MemoryReviewError("invalid", ...)``，玩家不存在抛 ``not_found``。
        """

        def _exec() -> GamePlayer:
            with self._manager.transaction(immediate=True) as conn:
                row = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} FROM game_players WHERE id=?",  # noqa: S608 常量列清单
                    (int(player_id),),
                ).fetchone()
                if row is None:
                    raise MemoryReviewError("not_found", f"玩家不存在: #{player_id}")
                current_name = str(row["name"])
                cleaned = normalize_player_aliases(aliases, display_name=current_name)
                if len(cleaned) > MAX_PLAYER_ALIASES:
                    raise MemoryReviewError("invalid", f"常用称呼至多 {MAX_PLAYER_ALIASES} 个")
                for item in cleaned:
                    if len(item) > MAX_PLAYER_ALIAS_CHARS:
                        raise MemoryReviewError("invalid", f"单个常用称呼至多 {MAX_PLAYER_ALIAS_CHARS} 字")
                conn.execute(
                    "UPDATE game_players SET aliases=? WHERE id=?",
                    (json.dumps(cleaned, ensure_ascii=False), int(player_id)),
                )
                updated = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} FROM game_players WHERE id=?",  # noqa: S608 常量列清单
                    (int(player_id),),
                ).fetchone()
                return _player(updated)

        return await self._run_in_executor(_exec)

    async def update_aliases(self, *, player_id: int, aliases: Sequence[str]) -> GamePlayer:
        """``set_aliases`` 的语义别名，供运营者手动维护玩家常用称呼。"""
        return await self.set_aliases(player_id=player_id, aliases=aliases)

    async def record_greeting(
        self,
        *,
        player_id: int,
        live_session_id: int,
        actions: Sequence[str] = (),
        save_id: str = "",
        save_name: str = "",
        at_ms: int,
    ) -> None:
        """记一次打招呼：同一位玩家一场合并成一行，次数加一，这一次做过的每种动作各加一，时刻取最近的一次。"""

        def _exec() -> None:
            with self._manager.transaction(immediate=True) as conn:
                row = conn.execute(
                    f"SELECT {_INTERACTION_COLUMNS} FROM game_player_interactions"  # noqa: S608 常量列清单
                    " WHERE player_id=? AND live_session_id=? AND kind=?",
                    (int(player_id), int(live_session_id), INTERACTION_GREET),
                ).fetchone()
                if row is None:
                    fact: Dict[str, Any] = {"count": 0, "actions": {}}
                else:
                    fact = _interaction(row).fact
                done = dict(fact.get("actions") or {})
                for action in dict.fromkeys(item for item in actions if item):
                    done[action] = int(done.get(action) or 0) + 1
                merged = {"count": int(fact.get("count") or 0) + 1, "actions": done}
                payload = json.dumps(merged, ensure_ascii=False)
                if row is None:
                    conn.execute(
                        "INSERT INTO game_player_interactions(player_id, live_session_id, save_id, save_name, kind,"
                        " fact, at_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            int(player_id),
                            int(live_session_id),
                            save_id,
                            save_name,
                            INTERACTION_GREET,
                            payload,
                            int(at_ms),
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE game_player_interactions SET fact=?, at_ms=MAX(at_ms, ?) WHERE id=?",
                        (payload, int(at_ms), int(row["id"])),
                    )

        await self._run_in_executor(_exec)

    async def session_player_named(self, *, game: str, name: str, live_session_id: int) -> Optional[int]:
        """本场见过的、此刻叫这个名字的玩家；正好一位时返回主键，没有或不止一位返回 None（不猜）。

        发过"忘了我"、还在宽限期里的玩家不算：他已经不想被记了。
        """

        def _exec() -> Optional[int]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT id FROM game_players WHERE game=? AND name=? AND last_session_id=?"
                    " AND forget_requested_at_ms IS NULL LIMIT 2",
                    (game, name.strip(), int(live_session_id)),
                ).fetchall()
                return int(rows[0]["id"]) if len(rows) == 1 else None

        return await self._run_in_executor(_exec)

    async def add_interaction(
        self,
        *,
        player_id: int,
        live_session_id: int,
        kind: str,
        fact: Mapping[str, Any],
        save_id: str = "",
        save_name: str = "",
        at_ms: int,
    ) -> int:
        """记一次送东西、切磋、一起做的事或帮过忙；打招呼走 ``record_greeting``。"""
        if kind not in INTERACTION_KINDS or kind == INTERACTION_GREET:
            raise ValueError(f"未知或须合并记录的互动种类: {kind}")
        payload = json.dumps(dict(fact), ensure_ascii=False)

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO game_player_interactions(player_id, live_session_id, save_id, save_name, kind,"
                    " fact, at_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (int(player_id), int(live_session_id), save_id, save_name, kind, payload, int(at_ms)),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def list_interactions(self, *, player_id: int, limit: int = 50) -> List[PlayerInteraction]:
        """一位玩家和她的互动，最近的在前。"""

        def _exec() -> List[PlayerInteraction]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_INTERACTION_COLUMNS} FROM game_player_interactions"  # noqa: S608 常量列清单
                    " WHERE player_id=? ORDER BY at_ms DESC, id DESC LIMIT ?",
                    (int(player_id), int(limit)),
                ).fetchall()
                return [_interaction(row) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_session_interactions(self, *, live_session_id: int) -> List[PlayerInteraction]:
        """一场里记下的全部互动（下播整理给模型看"本场互动记录新增行"用），按时间先后。"""

        def _exec() -> List[PlayerInteraction]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_INTERACTION_COLUMNS} FROM game_player_interactions"  # noqa: S608 常量列清单
                    " WHERE live_session_id=? ORDER BY at_ms, id",
                    (int(live_session_id),),
                ).fetchall()
                return [_interaction(row) for row in rows]

        return await self._run_in_executor(_exec)

    async def interaction_counts(self, *, player_ids: Sequence[int]) -> Dict[int, Dict[str, int]]:
        """每位玩家各种互动的条数（打招呼按场合并，所以是打过招呼的场数）；给记忆页的玩家列表看。"""
        ids = [int(item) for item in player_ids]
        if not ids:
            return {}

        def _exec() -> Dict[int, Dict[str, int]]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT player_id, kind, COUNT(*) AS n FROM game_player_interactions"
                    f" WHERE player_id IN ({placeholders}) GROUP BY player_id, kind",  # noqa: S608 占位符由代码生成
                    ids,
                ).fetchall()
            counts: Dict[int, Dict[str, int]] = {}
            for row in rows:
                counts.setdefault(int(row["player_id"]), {})[str(row["kind"])] = int(row["n"])
            return counts

        return await self._run_in_executor(_exec)

    async def list_history(
        self, *, player_id: int, exclude_session_id: Optional[int] = None, limit: int = 50
    ) -> List[PlayerInteraction]:
        """玩家线索用的往来：正式场里和她的互动，最近的在前；不含 ``exclude_session_id`` 那一场（本场的她自己知道）。

        彩排场的互动不算：彩排里的事不进正式的记忆。
        """

        def _exec() -> List[PlayerInteraction]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT i.id, i.player_id, i.live_session_id, i.save_id, i.save_name, i.kind, i.fact, i.at_ms"
                    " FROM game_player_interactions i JOIN live_sessions s ON s.id = i.live_session_id"
                    " WHERE i.player_id=? AND s.kind='live' AND i.live_session_id IS NOT ?"
                    " ORDER BY i.at_ms DESC, i.id DESC LIMIT ?",
                    (int(player_id), exclude_session_id, int(limit)),
                ).fetchall()
                return [_interaction(row) for row in rows]

        return await self._run_in_executor(_exec)

    async def replied_player_ids(self, *, live_session_id: int) -> List[int]:
        """本场她播出的台词里回应过的玩家（台词落库时记下的回应对象）。"""

        def _exec() -> List[int]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT reply_player_id FROM live_chat WHERE live_session_id=? AND sender_role='assistant'"
                    " AND reply_player_id IS NOT NULL AND dropped_at_ms IS NULL",
                    (int(live_session_id),),
                ).fetchall()
                return [int(row["reply_player_id"]) for row in rows]

        return await self._run_in_executor(_exec)

    async def add_game_chat(
        self,
        *,
        live_session_id: int,
        game: str,
        direction: GameChatDirection,
        content: str,
        player_id: Optional[int] = None,
        save_id: str = "",
        save_name: str = "",
        at_ms: int,
        message_id: str = "",
    ) -> int:
        """落一条游戏公屏。玩家说的必须挂玩家；认不出是谁说的不存原话，只占位。

        ``message_id`` 是采集时发的消息号（主播视野里这一行末尾的 ``[id:…]``）；占位行也记号，
        登记社交事实时引到它能说清"这句没有存原话"。她自己说的话没有号。
        """
        if direction == GAME_CHAT_PLAYER and player_id is None:
            raise ValueError("玩家说的游戏公屏必须挂玩家")
        text = content if direction != "other" else ""
        owner = int(player_id) if direction == GAME_CHAT_PLAYER and player_id is not None else None

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO game_chat(live_session_id, game, direction, player_id, content, save_id, save_name,"
                    " at_ms, message_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (int(live_session_id), game, direction, owner, text, save_id, save_name, int(at_ms), message_id),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def recent_public_dialogue(
        self, *, live_session_id: int, game: str, save_id: str, before_ms: int, limit: int
    ) -> List[Tuple[int, str, str, str]]:
        """读取续播前同一存档的公屏。无来源、已删除或申请遗忘的玩家不参与恢复。"""
        if not save_id or limit <= 0:
            return []

        def _exec() -> List[Tuple[int, str, str, str]]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT c.at_ms,c.direction,p.name,c.content FROM game_chat c"
                    " LEFT JOIN game_players p ON p.id=c.player_id AND p.game=c.game"
                    " WHERE c.live_session_id=? AND c.game=? AND c.save_id=? AND c.at_ms<? AND c.content!=''"
                    " AND (c.direction='streamer' OR (c.direction='player' AND p.id IS NOT NULL AND p.forget_requested_at_ms IS NULL))"
                    " ORDER BY c.at_ms DESC,c.id DESC LIMIT ?",
                    (live_session_id, game, save_id, before_ms, limit),
                ).fetchall()
            return [(int(row[0]), str(row[1]), str(row[2] or ""), str(row[3])) for row in reversed(rows)]

        return await self._run_in_executor(_exec)

    async def list_session_game_chat(self, *, live_session_id: int) -> List[GameChatLine]:
        """一场的游戏公屏，按时间先后。"""

        def _exec() -> List[GameChatLine]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_CHAT_COLUMNS} FROM game_chat WHERE live_session_id=?"  # noqa: S608 常量列清单
                    " ORDER BY at_ms, id",
                    (int(live_session_id),),
                ).fetchall()
                return [_chat(row) for row in rows]

        return await self._run_in_executor(_exec)

    async def player_candidate_keys(self) -> Tuple[Dict[int, List[str]], List[int]]:
        """整理去重用：每位玩家已批、已驳回的自述标题，以及驳回过的他那句游戏公屏。

        批准过的同一件事不再列；驳回过的同一句话、同样的标题以后也不再列。
        """

        def _exec() -> Tuple[Dict[int, List[str]], List[int]]:
            titles: Dict[int, List[str]] = {}
            rejected: List[int] = []
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT player_id, title, player_chat_id, status FROM player_candidates WHERE status<>'pending'"
                ).fetchall()
            for row in rows:
                titles.setdefault(int(row["player_id"]), []).append(str(row["title"]))
                if row["status"] == "rejected":
                    rejected.append(int(row["player_chat_id"]))
            return titles, rejected

        return await self._run_in_executor(_exec)

    async def expire_player_candidates(self, *, now_ms_value: int) -> int:
        """删掉列出超过 14 天还没人审的玩家自述（整理调度顺手做），返回删了几条。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "DELETE FROM player_candidates WHERE status='pending' AND created_at_ms < ?",
                    (int(now_ms_value) - CANDIDATE_EXPIRE_MS,),
                )
            return int(cur.rowcount or 0)

        return await self._run_in_executor(_exec)

    async def list_player_candidates(self, *, status: Optional[str] = None, limit: int = 200) -> List[PlayerCandidate]:
        """玩家自述列表（新的在前）；``status`` 为 None 时不分状态。"""

        def _exec() -> List[PlayerCandidate]:
            where = "WHERE status=?" if status is not None else ""
            params: List[Any] = [status] if status is not None else []
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_CANDIDATE_COLUMNS} FROM player_candidates {where}"  # noqa: S608 常量列清单与条件
                    " ORDER BY created_at_ms DESC, id DESC LIMIT ?",
                    [*params, int(limit)],
                ).fetchall()
            return [PlayerCandidate.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def count_pending_player_candidates(self) -> int:
        """还在待审的玩家自述条数。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                return int(conn.execute("SELECT COUNT(*) FROM player_candidates WHERE status='pending'").fetchone()[0])

        return await self._run_in_executor(_exec)

    async def decide_player_candidate(
        self, *, candidate_id: int, approve: bool, at_ms: int, title: Optional[str] = None
    ) -> PlayerCandidate:
        """批准或驳回一条待审的玩家自述；批准时可以改标题。

        不存在报 ``not_found``、已经审过报 ``conflict``、标题为空或超长报 ``invalid``（:class:`MemoryReviewError`）。
        批准过的只进这位玩家的玩家线索；驳回的留着，同一句他的话、同样的标题以后不再列。
        """

        def _exec() -> PlayerCandidate:
            with self._manager.transaction(immediate=True) as conn:
                row = _candidate_row(conn, candidate_id)
                if row["status"] != "pending":
                    raise MemoryReviewError("conflict", "这条玩家自述已经审过了")
                final = (title if title is not None else str(row["title"])).strip()
                if approve and not final:
                    raise MemoryReviewError("invalid", "标题不能为空")
                if approve and len(final) > MAX_REVIEW_TITLE_CHARS:
                    raise MemoryReviewError("invalid", f"标题至多 {MAX_REVIEW_TITLE_CHARS} 字")
                conn.execute(
                    "UPDATE player_candidates SET status=?, title=?, decided_at_ms=? WHERE id=?",
                    (
                        "approved" if approve else "rejected",
                        final if approve else str(row["title"]),
                        int(at_ms),
                        int(candidate_id),
                    ),
                )
                _log_candidate_edit(conn, row, "player_approve" if approve else "player_reject", at_ms)
                updated = _candidate_row(conn, candidate_id)
            return PlayerCandidate.model_validate(dict(updated))

        return await self._run_in_executor(_exec)

    async def revoke_player_candidate(self, *, candidate_id: int, at_ms: int) -> PlayerCandidate:
        """撤销批准：批错了的自述撤下玩家线索、回到待审，14 天期限从撤销这一刻重算。

        只有已批准的能撤：不存在报 ``not_found``，不是已批准报 ``conflict``。
        """

        def _exec() -> PlayerCandidate:
            with self._manager.transaction(immediate=True) as conn:
                row = _candidate_row(conn, candidate_id)
                if row["status"] != "approved":
                    raise MemoryReviewError("conflict", "只有批准过的玩家自述才能撤销批准")
                # 回到待审：撤下玩家线索，人可以改了标题再批或驳回；期限从撤销时重算，免得一撤就过期被删
                conn.execute(
                    "UPDATE player_candidates SET status='pending', decided_at_ms=NULL, created_at_ms=? WHERE id=?",
                    (int(at_ms), int(candidate_id)),
                )
                _log_candidate_edit(conn, row, "player_revoke", at_ms)
                updated = _candidate_row(conn, candidate_id)
            return PlayerCandidate.model_validate(dict(updated))

        return await self._run_in_executor(_exec)

    async def delete_player_candidate(self, *, candidate_id: int, at_ms: int) -> None:
        """删掉一条玩家自述（哪种状态都行）：批准过的随之撤下玩家线索；驳回过的删了以后同一句话可能再被列出。

        不存在报 ``not_found``。
        """

        def _exec() -> None:
            with self._manager.transaction(immediate=True) as conn:
                row = _candidate_row(conn, candidate_id)
                _log_candidate_edit(conn, row, "player_delete", at_ms)
                conn.execute("DELETE FROM player_candidates WHERE id=?", (int(candidate_id),))

        await self._run_in_executor(_exec)

    async def approved_statements(self, *, player_id: int, limit: int = 2) -> List[PlayerStatement]:
        """玩家线索用：批准过的他的自述，最近批准的在前，带他说那句时所在的存档。

        只认正式场列出的（彩排场的候选随场次改类型时已删）。
        """

        def _exec() -> List[PlayerStatement]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT c.id, c.title, g.game, g.save_id, g.save_name, c.decided_at_ms"
                    " FROM player_candidates c JOIN game_chat g ON g.id = c.player_chat_id"
                    " WHERE c.player_id=? AND c.status='approved'"
                    " ORDER BY c.decided_at_ms DESC, c.id DESC LIMIT ?",
                    (int(player_id), int(limit)),
                ).fetchall()
            return [PlayerStatement.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def link_viewer(self, *, viewer_id: int, player_id: int, at_ms: int) -> None:
        """运营者确认"这位玩家是直播间的哪位观众"：记一行关联（已有就更新确认时刻）。"""

        def _exec() -> None:
            with self._manager.transaction() as conn:
                conn.execute(
                    "INSERT INTO viewer_player_links(viewer_id, player_id, confirmed_at_ms) VALUES (?, ?, ?)"
                    " ON CONFLICT(viewer_id, player_id) DO UPDATE SET confirmed_at_ms=excluded.confirmed_at_ms",
                    (int(viewer_id), int(player_id), int(at_ms)),
                )

        await self._run_in_executor(_exec)

    async def unlink_viewer(self, *, viewer_id: int, player_id: int) -> bool:
        """撤掉一行关联；本来就没有返回 False。"""

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "DELETE FROM viewer_player_links WHERE viewer_id=? AND player_id=?",
                    (int(viewer_id), int(player_id)),
                )
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def list_links(
        self, *, viewer_id: Optional[int] = None, player_id: Optional[int] = None
    ) -> List[ViewerPlayerLink]:
        """观众与玩家的关联；可按观众或玩家筛。"""

        def _exec() -> List[ViewerPlayerLink]:
            clauses: List[str] = []
            params: List[int] = []
            if viewer_id is not None:
                clauses.append("viewer_id=?")
                params.append(int(viewer_id))
            if player_id is not None:
                clauses.append("player_id=?")
                params.append(int(player_id))
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT viewer_id, player_id, confirmed_at_ms FROM viewer_player_links {where}"  # noqa: S608 常量片段
                    " ORDER BY confirmed_at_ms DESC",
                    params,
                ).fetchall()
                return [ViewerPlayerLink.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_mark_player_forget_requested(conn: sqlite3.Connection, *, game: str, uuid: str, at_ms: int) -> int:
    """玩家发"忘了我"时在他的玩家行记下宽限删除时刻；已有时刻不覆盖，返回受影响行数。"""
    cur = conn.execute(
        "UPDATE game_players SET forget_requested_at_ms = COALESCE(forget_requested_at_ms, ?)"
        " WHERE game = ? AND uuid = ?",
        (at_ms, game, uuid),
    )
    return int(cur.rowcount or 0)


def scrub_clear_player_forget_requested(conn: sqlite3.Connection, *, game: str, uuid: str) -> int:
    """玩家在宽限期内撤回遗忘请求时清掉他的宽限删除时刻，返回受影响行数。"""
    cur = conn.execute(
        "UPDATE game_players SET forget_requested_at_ms = NULL"
        " WHERE game = ? AND uuid = ? AND forget_requested_at_ms IS NOT NULL",
        (game, uuid),
    )
    return int(cur.rowcount or 0)


def scrub_delete_player(conn: sqlite3.Connection, *, player_id: int) -> int:
    """删除玩家行；他的互动、游戏公屏、对他的承诺、待审自述随外键级联删掉。返回删除行数。"""
    cur = conn.execute("DELETE FROM game_players WHERE id = ?", (player_id,))
    return int(cur.rowcount or 0)


def scrub_replace_nickname_in_player_candidates(
    conn: sqlite3.Connection, *, nickname: str, label: str, session_ids: Sequence[int]
) -> int:
    """待审玩家候选的标题、原话与回应话里出现该昵称的子串换成代称。

    候选挂在别人弹幕上、只是提到这个名字的候选只换名字，候选本身留着。返回受影响行数。
    """
    if not nickname or not session_ids or not table_exists(conn, "player_candidates"):
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    cur = conn.execute(
        "UPDATE player_candidates SET title = REPLACE(title, ?, ?), player_quote = REPLACE(player_quote, ?, ?),"
        " reply_quote = REPLACE(reply_quote, ?, ?)"
        f" WHERE (live_session_id IN ({sid_ph}))"
        " AND (title LIKE ? ESCAPE '\\' OR player_quote LIKE ? ESCAPE '\\'"
        "      OR reply_quote LIKE ? ESCAPE '\\')".format(sid_ph=sid_ph),
        [
            nickname,
            label,
            nickname,
            label,
            nickname,
            label,
            *session_ids,
            _like_contains(nickname),
            _like_contains(nickname),
            _like_contains(nickname),
        ],
    )
    return int(cur.rowcount or 0)


def scrub_replace_nickname_in_streamer_game_chats(
    conn: sqlite3.Connection, *, nickname: str, label: str, session_ids: Optional[Sequence[int]] = None
) -> int:
    """主播在游戏公屏打出的话（direction='streamer'）里出现该昵称的子串换成代称。

    ``session_ids`` 给了按场次限定；给 ``None`` 按全表处理——玩家删除流程用：
    她可能在他没开口的场次里点他的名。返回受影响行数。
    """
    if not nickname or not table_exists(conn, "game_chat"):
        return 0
    like_group = "(content LIKE ? ESCAPE '\\')"
    if session_ids is None:
        cur = conn.execute(
            f"UPDATE game_chat SET content = REPLACE(content, ?, ?) WHERE direction = 'streamer' AND {like_group}",  # noqa: S608 占位符由代码生成
            [nickname, label, _like_contains(nickname)],
        )
        return int(cur.rowcount or 0)
    if not session_ids:
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    cur = conn.execute(
        f"UPDATE game_chat SET content = REPLACE(content, ?, ?)"
        f" WHERE (live_session_id IN ({sid_ph})) AND direction = 'streamer' AND {like_group}",  # noqa: S608 占位符由代码生成
        [nickname, label, *session_ids, _like_contains(nickname)],
    )
    return int(cur.rowcount or 0)


__all__ = ["GamePlayerRepo", "replace_session_player_candidates"]
