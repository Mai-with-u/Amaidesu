"""GameProblemFeedbackRepo —— 游戏问题反馈仓储（game_problem_feedback）。

游戏 Agent 遇到问题时自己记下的问题反馈记录：她填类型、想做成什么、实际怎样三项，
程序附上证据列表（JSON 数组，每项带 type 字段的字典，存取原样不做类型校验——
类型校验放在游戏 Agent 一侧）；运营者在管理后台查看、下播复盘读取。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from PIL import Image

from src.modules.storage.migrations._common import table_exists
from src.modules.storage.models.game_problem_feedback import (
    FEEDBACK_CLOSE_REASONS,
    FEEDBACK_STATUS_CLOSED,
    FEEDBACK_STATUS_OPEN,
    GameProblemFeedbackRecord,
)
from src.modules.storage.repos._base import BaseRepo, like_contains as _like_contains
from src.modules.utils.time_utils import now_ms

__all__ = ["GameProblemFeedbackRepo", "feedback_snapshot_paths"]


def _snapshot_path(feedback_id: int, created_at_ms: int) -> Path:
    """截图按记录创建日归档，文件名只由数据库编号决定。"""
    return Path(datetime.fromtimestamp(created_at_ms / 1000).strftime("%Y-%m-%d")) / f"{feedback_id}.jpg"


def feedback_snapshot_paths(backup: sqlite3.Connection, session_ids: Sequence[int]) -> List[Path]:
    """从复盘包的数据库副本取所选场次的截图，忽略证据里可被改写的路径文本。"""
    if not backup.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_problem_feedback'").fetchone():
        return []
    paths = []
    for session_id in session_ids:
        rows = backup.execute(
            "SELECT id, created_at_ms, evidence FROM game_problem_feedback WHERE live_session_id = ?", (session_id,)
        )
        for record_id, created_at_ms, evidence in rows:
            if any(item.get("type") == "snapshot" for item in _parse_evidence(evidence)):
                paths.append(_snapshot_path(record_id, created_at_ms))
    return paths


def _dump_evidence(evidence: Sequence[Mapping[str, Any]]) -> str:
    """证据列表序列化为 JSON 文本（ensure_ascii=False，保证昵称等非 ASCII 内容原样可替换）。"""
    return json.dumps(list(evidence), ensure_ascii=False, separators=(",", ":"))


def _parse_evidence(raw: Any) -> List[Dict[str, Any]]:
    """反序列化库里的 evidence JSON 文本；异常或非列表时安全回退空列表。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping)]


def _record_from_row(row: Any) -> GameProblemFeedbackRecord:
    return GameProblemFeedbackRecord(
        id=int(row["id"]),
        live_session_id=row["live_session_id"],
        game=str(row["game"]),
        save_id=str(row["save_id"] or ""),
        save_name=str(row["save_name"] or ""),
        source=str(row["source"]),
        kind=str(row["kind"]),
        intent=str(row["intent"]),
        observed=str(row["observed"]),
        evidence=_parse_evidence(row["evidence"]),
        created_at_ms=int(row["created_at_ms"] or 0),
        status=str(row["status"]),
        closed_at_ms=int(row["closed_at_ms"]) if row["closed_at_ms"] is not None else None,
        close_reason=str(row["close_reason"] or ""),
    )


_SELECT_COLS = (
    "id, live_session_id, game, save_id, save_name, source, kind, intent, observed, evidence,"
    " created_at_ms, status, closed_at_ms, close_reason"
)


class GameProblemFeedbackRepo(BaseRepo):
    """game_problem_feedback 表的读写入口（游戏 Agent 记录问题、后台与复盘读取）。

    ``snapshot_root`` 是问题反馈截图文件的根目录（组合根传入诊断落盘根目录下的
    ``problem_feedback/``，截图是诊断产物，随诊断保留期清理，不进配置）；
    ``None`` 表示这个实例不落截图（``attach_snapshot`` / ``read_snapshot`` 不可用）。
    """

    def __init__(self, manager: Any, *, snapshot_root: Optional[Path] = None) -> None:
        super().__init__(manager)
        self._snapshot_root = Path(snapshot_root) if snapshot_root is not None else None

    def _snapshot_file(self, feedback_id: int, created_at_ms: int) -> Path:
        """一条记录的截图文件位置：``<根目录>/<创建日期>/<记录编号>.jpg``（日期按记录时刻的本地日期）。"""
        assert self._snapshot_root is not None
        return self._snapshot_root / _snapshot_path(feedback_id, created_at_ms)

    def _snapshot_relative_path(self, feedback_id: int, created_at_ms: int) -> str:
        """证据里存的路径字符串：相对诊断落盘根目录（根目录是它的 ``problem_feedback`` 子目录）。"""
        return f"{self._snapshot_root.name}/{self._snapshot_file(feedback_id, created_at_ms).relative_to(self._snapshot_root).as_posix()}"

    async def attach_snapshot(self, feedback_id: int, created_at_ms: int, image: bytes) -> Dict[str, Any]:
        """把一张画面存成文件并追加一条 ``snapshot`` 证据，返回这条证据字典。

        图片打不开（不是能识别的图片）或记录不存在抛 ``ValueError``；文件写入与
        证据替换失败原样上抛（调用方兜住，截图失败只意味着这条记录没有画面）。
        """
        if self._snapshot_root is None:
            raise ValueError("这个仓储实例没有配置截图根目录，不能附画面")

        def _measure() -> Tuple[int, int]:
            try:
                with Image.open(BytesIO(image)) as img:
                    return int(img.width), int(img.height)
            except Exception as exc:
                raise ValueError(f"截图不是能打开的图片（{len(image)} 字节）") from exc

        width, height = await self._run_in_executor(_measure)

        record = await self.get_feedback(feedback_id)
        if record is None:
            raise ValueError(f"问题反馈不存在: #{feedback_id}")

        file_path = self._snapshot_file(feedback_id, created_at_ms)
        relative_path = self._snapshot_relative_path(feedback_id, created_at_ms)
        entry: Dict[str, Any] = {
            "type": "snapshot",
            "path": relative_path,
            "width": width,
            "height": height,
            "at_ms": int(created_at_ms),
        }

        def _write() -> None:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(image)

        await self._run_in_executor(_write)
        replaced = await self.replace_evidence(feedback_id, [*record.evidence, entry])
        if not replaced:
            raise ValueError(f"问题反馈不存在: #{feedback_id}")
        return entry

    async def read_snapshot(self, record: GameProblemFeedbackRecord) -> Optional[bytes]:
        """读一条记录的截图文件；没有 ``snapshot`` 证据或文件不在返回 ``None``。

        路径按根目录 + 记录创建日期 + 记录编号重新拼，不采信证据里的 ``path``
        字符串——数据库目录整体搬走后仍能读到，也不可能被引到目录外面。
        """
        if self._snapshot_root is None:
            return None
        if not any(item.get("type") == "snapshot" for item in record.evidence):
            return None
        file_path = self._snapshot_file(record.id, record.created_at_ms)

        def _read() -> Optional[bytes]:
            if not file_path.is_file():
                return None
            return file_path.read_bytes()

        return await self._run_in_executor(_read)

    async def create_feedback(
        self,
        *,
        game: str,
        source: str,
        kind: str,
        intent: str,
        observed: str,
        evidence: Sequence[Mapping[str, Any]] = (),
        save_id: str = "",
        save_name: str = "",
        live_session_id: Optional[int] = None,
        created_at_ms: Optional[int] = None,
    ) -> int:
        """创建一条问题反馈记录，返回自增编号。

        ``created_at_ms`` 缺省 ``None`` 时取当前时刻；传入时用传入值（调用方注入
        时钟、要求事件载荷与落库行时刻一致时使用）。
        """
        evidence_json = _dump_evidence(evidence)
        ts = int(created_at_ms) if created_at_ms is not None else now_ms()

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO game_problem_feedback("
                    "live_session_id, game, save_id, save_name, source, kind, intent, observed, evidence, created_at_ms"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (live_session_id, game, save_id, save_name, source, kind, intent, observed, evidence_json, ts),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def get_feedback(self, feedback_id: int) -> Optional[GameProblemFeedbackRecord]:
        """按编号取一条记录；没有返回 ``None``。"""

        def _exec() -> Optional[GameProblemFeedbackRecord]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback WHERE id = ?",  # noqa: S608 常量列名
                    (feedback_id,),
                ).fetchone()
                if row is None:
                    return None
                return _record_from_row(row)

        return await self._run_in_executor(_exec)

    async def list_feedback(
        self,
        *,
        live_session_id: Optional[int] = None,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[GameProblemFeedbackRecord], int]:
        """按创建时刻倒序列出记录，同时返回符合条件的总数。

        ``live_session_id`` / ``kind`` / ``status`` 为 ``None`` 表示不加该条件；给了值则只列
        该场次 / 该类型 / 该解决状态的记录。
        """
        conditions: List[str] = []
        params: List[object] = []
        if live_session_id is not None:
            conditions.append("live_session_id = ?")
            params.append(live_session_id)
        if kind is not None:
            conditions.append("kind = ?")
            params.append(kind)
        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""

        def _exec() -> Tuple[List[GameProblemFeedbackRecord], int]:
            with self._manager.transaction() as conn:
                total = int(
                    conn.execute(f"SELECT COUNT(*) AS n FROM game_problem_feedback{where}", params).fetchone()["n"]
                )  # noqa: S608 常量表名与列名
                rows = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback{where}"  # noqa: S608 常量列名
                    " ORDER BY created_at_ms DESC, id DESC LIMIT ? OFFSET ?",
                    [*params, limit, offset],
                ).fetchall()
                return [_record_from_row(row) for row in rows], total

        return await self._run_in_executor(_exec)

    async def replace_evidence(self, feedback_id: int, evidence: Sequence[Mapping[str, Any]]) -> bool:
        """把一条记录的证据列表整体替换；记录不存在返回 ``False``。"""
        evidence_json = _dump_evidence(evidence)

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "UPDATE game_problem_feedback SET evidence = ? WHERE id = ?",
                    (evidence_json, feedback_id),
                )
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def mark_closed(
        self,
        feedback_id: int,
        *,
        close_reason: str,
        closed_at_ms: Optional[int] = None,
    ) -> Optional[GameProblemFeedbackRecord]:
        """把一条记录标记为已解决，成对写解决状态三值；返回更新后的记录。

        ``close_reason`` 必须在 ``FEEDBACK_CLOSE_REASONS`` 内，不在抛 ``ValueError``
        （接口层转 422）。记录不存在返回 ``None``；已关闭的记录幂等返回现状，不刷新
        关闭时刻。``closed_at_ms`` 缺省 ``None`` 时取当前时刻（调用方注入时钟时传入）。
        """
        if close_reason not in FEEDBACK_CLOSE_REASONS:
            raise ValueError(f"非法的关闭原因: {close_reason}")
        ts = int(closed_at_ms) if closed_at_ms is not None else now_ms()

        def _exec() -> Optional[GameProblemFeedbackRecord]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback WHERE id = ?",  # noqa: S608 常量列名
                    (feedback_id,),
                ).fetchone()
                if row is None:
                    return None
                if str(row["status"]) == FEEDBACK_STATUS_CLOSED:
                    return _record_from_row(row)
                cur = conn.execute(
                    "UPDATE game_problem_feedback SET status = ?, closed_at_ms = ?, close_reason = ? WHERE id = ?",
                    (FEEDBACK_STATUS_CLOSED, ts, close_reason, feedback_id),
                )
                if cur.rowcount <= 0:
                    return None
                updated = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback WHERE id = ?",  # noqa: S608 常量列名
                    (feedback_id,),
                ).fetchone()
                return _record_from_row(updated)

        return await self._run_in_executor(_exec)

    async def reopen(self, feedback_id: int) -> Optional[GameProblemFeedbackRecord]:
        """撤销一条记录的解决标记，成对清解决状态三值；返回更新后的记录。

        记录不存在返回 ``None``；本来就未解决的记录幂等返回现状。
        """

        def _exec() -> Optional[GameProblemFeedbackRecord]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback WHERE id = ?",  # noqa: S608 常量列名
                    (feedback_id,),
                ).fetchone()
                if row is None:
                    return None
                if str(row["status"]) == FEEDBACK_STATUS_OPEN:
                    return _record_from_row(row)
                cur = conn.execute(
                    "UPDATE game_problem_feedback SET status = ?, closed_at_ms = NULL, close_reason = '' WHERE id = ?",
                    (FEEDBACK_STATUS_OPEN, feedback_id),
                )
                if cur.rowcount <= 0:
                    return None
                updated = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback WHERE id = ?",  # noqa: S608 常量列名
                    (feedback_id,),
                ).fetchone()
                return _record_from_row(updated)

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def _replace_in_value(value: Any, nickname: str, label: str) -> Any:
    """递归替换 JSON 结构里每个字符串值中出现的昵称。"""
    if isinstance(value, str):
        return value.replace(nickname, label)
    if isinstance(value, list):
        return [_replace_in_value(item, nickname, label) for item in value]
    if isinstance(value, dict):
        return {key: _replace_in_value(item, nickname, label) for key, item in value.items()}
    return value


def scrub_replace_nickname_in_problem_feedback(conn: sqlite3.Connection, *, nickname: str, label: str) -> int:
    """游戏问题反馈记录（intent、observed 与 evidence JSON 各字符串值）中出现的名字换成代称。

    不按场次限定：不在开播中记下的记录没有场次（live_session_id 为空），只按场次筛会漏掉
    它们，故按全表处理。evidence 是 JSON 文本，解开后递归替换每个字符串值再写回
    （ensure_ascii=False，否则非 ASCII 的昵称被转义成 \\uXXXX 而替换不到）；读不懂时退回
    对整段文本替换，至少不残留明文。返回改写的记录行数。
    """
    if not nickname or not table_exists(conn, "game_problem_feedback"):
        return 0
    pattern = _like_contains(nickname)
    rows = conn.execute(
        "SELECT id, intent, observed, evidence FROM game_problem_feedback"
        " WHERE (intent LIKE ? ESCAPE '\\' OR observed LIKE ? ESCAPE '\\' OR evidence LIKE ? ESCAPE '\\')",
        (pattern, pattern, pattern),
    ).fetchall()
    changed = 0
    for row in rows:
        new_intent = str(row["intent"] or "").replace(nickname, label)
        new_observed = str(row["observed"] or "").replace(nickname, label)
        raw_evidence = str(row["evidence"] or "[]")
        try:
            parsed = json.loads(raw_evidence)
        except (TypeError, ValueError):
            new_evidence = raw_evidence.replace(nickname, label)
        else:
            new_evidence = json.dumps(
                _replace_in_value(parsed, nickname, label), ensure_ascii=False, separators=(",", ":")
            )
        conn.execute(
            "UPDATE game_problem_feedback SET intent = ?, observed = ?, evidence = ? WHERE id = ?",
            (new_intent, new_observed, new_evidence, int(row["id"])),
        )
        changed += 1
    return changed
