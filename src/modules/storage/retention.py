"""数据保留期清理器：默认不自动删除，按使用者配置的保留天数清理到期工作数据并执行宽限删除。

清理范围：
- 到期的"忘了我"宽限删除请求（始终检查，不受保留期为 0 影响）
- ``raw_days > 0`` 时（从场次结束时刻算起）：
  1. 删除 ``live_chat`` 到期的观众行（保留主播台词行；人批准进记忆的观众候选或老观众近况挂着的那条弹幕也保留，
     删了它档案行或已批近况会随外键级联消失——保留期只清工作数据，不清记忆）；游戏公屏游戏聊天同一口径，删到期场次里
     玩家说的与认不出是谁的占位行，她自己在游戏公屏说的留着
  2. 清空付费三表（``gifts`` / ``super_chats`` / ``guards``）到期行的观众身份、昵称、留言与原始消息，保留金额、类型、时刻；
     删除进房与点赞明细（``viewer_visits`` / ``viewer_likes``）到期行——明细的全部价值在观众身份上，清了身份就没了，
     与付费三表"保留统计"不同
  3. 删除到期场次的话题与时间线摘要（``topics`` / ``timeline_summary``），以及委派记录（``game_events`` 里
     ``delegation_*`` 类型的行：她的原话与终态摘要，只给下播核对与续播认领用）
  4. 清空 ``llm_requests`` 到期行的响应正文与预览（保留 token/耗时/费用统计列）
  5. 删除 ``<db目录>/backups/`` 下最后修改时间早于截止时刻的整库备份文件与迁移前移入的
     旧记忆目录（``memory-pre-v*``）：迁移前快照与普通备份同一口径，都受使用者配置的保留期管理
- ``viewer_absence_days > 0`` 时：对最后活跃早于截止时刻的观众调用统一删除函数（不加入不记录名单）
- 有数据库行被删除或擦除时，执行 ``PRAGMA wal_checkpoint(TRUNCATE)`` 截断预写日志残留。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from src.modules.logging import get_logger
from src.modules.storage.connection import SQLiteConnectionManager
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.repos.events import DELEGATION_EVENT_PREFIX
from src.modules.storage.run_in_executor import run_in_executor
from src.modules.utils.time_utils import now_ms

logger = get_logger("RetentionService")

_DAY_MS: int = 86_400_000


@dataclass(frozen=True)
class _CleanupRule:
    """保留期清理的单条声明：目标表、统计口径与 SQL 模板。

    模板里的 ``{expired_sessions}`` / ``{orphan_sessions}`` 展开为到期场次判定子查询；
    ``cutoff_slots`` 是模板中按序填入截止时刻参数的占位符个数；``prefix_params`` 是排在
    截止时刻参数之前的固定参数（如委派记录的类型前缀）。
    """

    table: str
    counter: str
    sql: str
    cutoff_slots: int = 0
    prefix_params: Tuple[str, ...] = ()


# 与 RetentionResult 统计字段一一对应的计数口径名
_COUNTER_CHAT = "chat_deleted"
_COUNTER_PAYMENTS = "payments_scrubbed"
_COUNTER_ENGAGEMENT = "engagement_deleted"
_COUNTER_SUMMARIES = "summaries_deleted"
_COUNTER_DELEGATIONS = "delegations_deleted"
_COUNTER_LLM = "llm_bodies_scrubbed"

# 到期场次删数据；不挂任何场次的孤儿行（live_session_id 不在 live_sessions 里）按时刻兜底删
_EXPIRED_SESSIONS_SQL = "SELECT id FROM live_sessions WHERE ended_at_ms IS NOT NULL AND ended_at_ms <= ?"
_ORPHAN_SESSIONS_SQL = "SELECT id FROM live_sessions"

# 保留期清理的逐表声明：删到期观众弹幕与游戏公屏玩家聊天（批准进记忆/玩家线索挂着的行除外）、
# 清空付费三表身份与留言、删到期话题与时间线摘要、删到期委派记录、清空到期请求正文。
# 各条的范围与豁免条件和逐条手写时期保持一致
_CLEANUP_RULES: Tuple[_CleanupRule, ...] = (
    _CleanupRule(
        table="live_chat",
        counter=_COUNTER_CHAT,
        sql=(
            "DELETE FROM live_chat WHERE sender_role = 'viewer'"
            " AND (live_session_id IN ({expired_sessions})"
            "      OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?))"
            # 批准进记忆的观众候选或老观众近况挂着的弹幕留着：删了它，那一行档案或已批近况会被外键级联删掉
            " AND id NOT IN (SELECT viewer_chat_id FROM archive_lines WHERE viewer_chat_id IS NOT NULL)"
            " AND id NOT IN ("
            "SELECT viewer_chat_id FROM viewer_candidates"
            " WHERE kind = 'viewer_self' AND status = 'approved' AND viewer_chat_id IS NOT NULL"
            ")"
        ),
        cutoff_slots=2,
    ),
    _CleanupRule(
        table="game_chat",
        counter=_COUNTER_CHAT,
        sql=(
            "DELETE FROM game_chat WHERE direction <> 'streamer'"
            " AND (live_session_id IN ({expired_sessions})"
            "      OR (live_session_id NOT IN ({orphan_sessions}) AND at_ms <= ?))"
            # 批准进玩家线索的自述挂着的他那句留着：删了它，那条自述会被外键级联删掉
            " AND id NOT IN (SELECT player_chat_id FROM player_candidates WHERE status = 'approved')"
        ),
        cutoff_slots=2,
    ),
    _CleanupRule(
        table="gifts",
        counter=_COUNTER_PAYMENTS,
        sql=(
            "UPDATE gifts SET viewer_id = NULL, user_id = '', user_name = '', id_kind = '',"
            " fans_medal_name = '', raw_data = NULL"
            " WHERE (live_session_id IN ({expired_sessions})"
            "        OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?))"
            "   AND (viewer_id IS NOT NULL OR user_id <> '' OR user_name <> '' OR raw_data IS NOT NULL)"
        ),
        cutoff_slots=2,
    ),
    _CleanupRule(
        table="super_chats",
        counter=_COUNTER_PAYMENTS,
        sql=(
            "UPDATE super_chats SET viewer_id = NULL, user_id = '', user_name = '', id_kind = '',"
            " message = '', fans_medal_name = '', raw_data = NULL"
            " WHERE (live_session_id IN ({expired_sessions})"
            "        OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?))"
            "   AND (viewer_id IS NOT NULL OR user_id <> '' OR user_name <> ''"
            "        OR message <> '' OR raw_data IS NOT NULL)"
        ),
        cutoff_slots=2,
    ),
    _CleanupRule(
        table="guards",
        counter=_COUNTER_PAYMENTS,
        sql=(
            "UPDATE guards SET viewer_id = NULL, user_id = '', user_name = '', id_kind = '',"
            " fans_medal_name = '', raw_data = NULL"
            " WHERE (live_session_id IN ({expired_sessions})"
            "        OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?))"
            "   AND (viewer_id IS NOT NULL OR user_id <> '' OR user_name <> '' OR raw_data IS NOT NULL)"
        ),
        cutoff_slots=2,
    ),
    # 进房与点赞明细清了身份就什么都没剩，直接删行（与付费三表"保留统计"不同）
    _CleanupRule(
        table="viewer_visits",
        counter=_COUNTER_ENGAGEMENT,
        sql=(
            "DELETE FROM viewer_visits WHERE live_session_id IN ({expired_sessions})"
            "      OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?)"
        ),
        cutoff_slots=2,
    ),
    _CleanupRule(
        table="viewer_likes",
        counter=_COUNTER_ENGAGEMENT,
        sql=(
            "DELETE FROM viewer_likes WHERE live_session_id IN ({expired_sessions})"
            "      OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?)"
        ),
        cutoff_slots=2,
    ),
    _CleanupRule(
        table="topics",
        counter=_COUNTER_SUMMARIES,
        sql="DELETE FROM topics WHERE live_session_id IN ({expired_sessions})",
        cutoff_slots=1,
    ),
    _CleanupRule(
        table="timeline_summary",
        counter=_COUNTER_SUMMARIES,
        sql=("DELETE FROM timeline_summary WHERE live_session_id IN ({expired_sessions}) OR end_ms <= ?"),
        cutoff_slots=2,
    ),
    # 委派记录是工作数据：下播整理核对完、续播认领过就不再要，到期场次的随话题一起删
    _CleanupRule(
        table="game_events",
        counter=_COUNTER_DELEGATIONS,
        sql=(
            # substr 的长度取前缀字符数，是常量不是绑定参数
            f"DELETE FROM game_events WHERE substr(event_type, 1, {len(DELEGATION_EVENT_PREFIX)}) = ?"
            " AND (live_session_id IN ({expired_sessions})"
            "      OR (live_session_id NOT IN ({orphan_sessions}) AND timestamp_ms <= ?))"
        ),
        cutoff_slots=2,
        prefix_params=(DELEGATION_EVENT_PREFIX,),
    ),
    _CleanupRule(
        table="llm_requests",
        counter=_COUNTER_LLM,
        sql=(
            "UPDATE llm_requests SET response_content = NULL, preview_text = ''"
            " WHERE timestamp_ms <= ? AND (response_content IS NOT NULL OR preview_text <> '')"
        ),
        cutoff_slots=1,
    ),
)


@dataclass(frozen=True)
class RetentionResult:
    """单次保留期与宽限删除清理统计。"""

    forget_deleted: int = 0
    chat_deleted: int = 0
    payments_scrubbed: int = 0
    engagement_deleted: int = 0
    summaries_deleted: int = 0
    delegations_deleted: int = 0
    llm_bodies_scrubbed: int = 0
    backups_deleted: int = 0
    absent_viewers_deleted: int = 0


class RetentionService:
    """保留期与到期遗忘删除统一调度器。"""

    def __init__(
        self,
        manager: SQLiteConnectionManager,
        privacy: PrivacyService,
        *,
        db_path: Path,
        raw_days: int = 0,
        viewer_absence_days: int = 0,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        self._manager = manager
        self._privacy = privacy
        self._db_path = Path(db_path)
        self._raw_days = max(0, int(raw_days))
        self._viewer_absence_days = max(0, int(viewer_absence_days))
        self._clock = clock

    @property
    def raw_days(self) -> int:
        return self._raw_days

    @property
    def viewer_absence_days(self) -> int:
        return self._viewer_absence_days

    async def run_cleanup(
        self,
        *,
        now_ms: Optional[int] = None,
        after_stream_end: bool = False,
    ) -> RetentionResult:
        """执行到期宽限删除与配置的保留期清理。"""
        current = int(now_ms) if now_ms is not None else int(self._clock())

        forget_deleted = await self._privacy.execute_due_forget_deletions(
            now_ms=current,
            force_after_stream_end=after_stream_end,
        )

        if self._raw_days <= 0 and self._viewer_absence_days <= 0:
            return RetentionResult(forget_deleted=forget_deleted)

        chat_del = pay_scrub = engagement_del = sum_del = deleg_del = llm_scrub = backups_del = 0
        if self._raw_days > 0:
            raw_cutoff = current - self._raw_days * _DAY_MS
            chat_del, pay_scrub, engagement_del, sum_del, deleg_del, llm_scrub, backups_del = await run_in_executor(
                self._cleanup_raw_blocking, raw_cutoff
            )

        absent_del = 0
        if self._viewer_absence_days > 0:
            absence_cutoff = current - self._viewer_absence_days * _DAY_MS
            stale_ids = await run_in_executor(self._list_absent_viewer_ids_blocking, absence_cutoff)
            for vid in stale_ids:
                if await self._privacy.delete_viewer(viewer_id=vid, add_to_forget_list=False, at_ms=current):
                    absent_del += 1

        result = RetentionResult(
            forget_deleted=forget_deleted,
            chat_deleted=chat_del,
            payments_scrubbed=pay_scrub,
            engagement_deleted=engagement_del,
            summaries_deleted=sum_del,
            delegations_deleted=deleg_del,
            llm_bodies_scrubbed=llm_scrub,
            backups_deleted=backups_del,
            absent_viewers_deleted=absent_del,
        )
        if any((chat_del, pay_scrub, engagement_del, sum_del, deleg_del, llm_scrub, backups_del, absent_del)):
            logger.info(
                f"保留期清理完成: 弹幕={chat_del}, 付费脱敏={pay_scrub}, 交往明细={engagement_del}, "
                f"话题摘要={sum_del}, 委派记录={deleg_del}, 请求正文={llm_scrub}, 备份={backups_del}, "
                f"缺席观众={absent_del}"
            )
        return result

    def _cleanup_raw_blocking(self, cutoff_ms: int) -> tuple[int, int, int, int, int, int, int]:
        counts = {
            _COUNTER_CHAT: 0,
            _COUNTER_PAYMENTS: 0,
            _COUNTER_ENGAGEMENT: 0,
            _COUNTER_SUMMARIES: 0,
            _COUNTER_DELEGATIONS: 0,
            _COUNTER_LLM: 0,
        }
        with self._manager.transaction(immediate=True) as conn:
            for rule in _CLEANUP_RULES:
                sql = rule.sql.format(expired_sessions=_EXPIRED_SESSIONS_SQL, orphan_sessions=_ORPHAN_SESSIONS_SQL)
                params: List[object] = [*rule.prefix_params, *([cutoff_ms] * rule.cutoff_slots)]
                cur = conn.execute(sql, params)  # noqa: S608 表名与条件来自声明常量
                counts[rule.counter] += max(0, cur.rowcount)

        if any(counts.values()):
            conn = self._manager.connection()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        backups_del = self._delete_expired_backups(cutoff_ms)

        return (
            counts[_COUNTER_CHAT],
            counts[_COUNTER_PAYMENTS],
            counts[_COUNTER_ENGAGEMENT],
            counts[_COUNTER_SUMMARIES],
            counts[_COUNTER_DELEGATIONS],
            counts[_COUNTER_LLM],
            backups_del,
        )

    def _delete_expired_backups(self, cutoff_ms: int) -> int:
        """删除 backups/ 下到期的备份条目，返回删除数。

        参与清理的有两类，判定口径一致：迁移前整库快照（``*-pre-v*.db``，与普通
        ``*.db`` 备份同样按自身修改时刻）与迁移时移入的旧记忆目录
        （``memory-pre-v*``）。目录按**目录自身的修改时刻**判定：目录 mtime 只在其中
        增删改条目名时变化，目录里文件内容被改写不会改变它——这里判的是"整份备份有多旧"，
        这个口径即可，不跟随内容变化。保留期交给使用者：``raw_days = 0`` 时本方法不会被
        调用，备份永不自动删除；删不掉的条目记日志、不中断其余清理。
        """
        backup_dir = self._db_path.parent / "backups"
        if not backup_dir.is_dir():
            return 0
        deleted = 0
        for item in backup_dir.iterdir():
            is_db_backup = item.is_file() and item.suffix == ".db"
            is_memory_backup = item.is_dir() and item.name.startswith("memory-pre-v")
            if not (is_db_backup or is_memory_backup):
                continue
            try:
                if int(item.stat().st_mtime * 1000) > cutoff_ms:
                    continue
                if is_memory_backup:
                    shutil.rmtree(item)
                else:
                    item.unlink(missing_ok=True)
                deleted += 1
            except OSError as exc:  # noqa: BLE001 单个备份删除失败记日志不中断
                logger.warning(f"删除过期备份失败（{item}）: {exc}", exc=exc)
        return deleted

    def _list_absent_viewer_ids_blocking(self, cutoff_ms: int) -> List[int]:
        with self._manager.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM viewers WHERE last_active_ms <= ? ORDER BY id ASC",
                (cutoff_ms,),
            ).fetchall()
            return [int(r["id"]) for r in rows]


__all__ = ["RetentionResult", "RetentionService"]
