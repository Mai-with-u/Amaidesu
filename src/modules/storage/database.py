"""
SQLiteDatabase —— 存储装配入口（组合根）

## 职责
- **连接与生命周期**：持有 ``SQLiteConnectionManager``（按线程连接 +
  WAL + SAVEPOINT），提供 ``initialize()`` / ``close()``
- **schema 迁移自动应用**：``initialize()`` 时自动 ``CREATE TABLE IF NOT EXISTS``、
  按版本执行 ``migrations/`` 注册表回调并写入 ``schema_migrations``
- **健康自检**：``is_healthy()`` / ``table_exists()`` / 表清单 / 版本号
- **按域装配仓储**：``sessions`` / ``chat`` / ``viewers`` / ``viewer_identity`` /
  ``commitments`` / ``archive`` / ``sim`` / ``events`` / ``llm`` / ``rundowns`` /
  ``rundown_instances`` / ``rundown_transitions`` / ``topics`` 等域仓储（见 ``repos/``）。
  业务消费者按需注入仓储，不经过本类做领域读写
- **原始执行侧**：``execute`` 系列保留给运维脚本、自检与测试；业务表读写一律走仓储

## 重要不变量
- 一个进程一个 ``SQLiteDatabase`` 单例（管理多线程连接；推荐复用
  ``sqlite_database()`` 工厂，也可独立实例化不同 DB 文件）
- 所有方法都是 ``async``；真同步调用放在 ``_run_in_executor`` 内部（防漏原则）
- 领域方法不在本类：宽门面已退役，按表域切分在 ``repos/``
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional

from src.modules.logging import get_logger
from src.modules.storage.connection import SQLiteConnectionManager
from src.modules.storage.run_in_executor import run_in_executor
from src.modules.storage.migrations import SCHEMA_MIGRATION_FILES, SCHEMA_MIGRATIONS
from src.modules.storage.migrations._common import compute_content_hash
from src.modules.storage.repos import (
    ArchiveRepo,
    ChatRepo,
    ClipRepo,
    CommitmentRepo,
    EventRepo,
    GameCreatureRepo,
    GamePlayerRepo,
    GameProblemFeedbackDeliveryRepo,
    GameProblemFeedbackRepo,
    GameWorkDocsRepo,
    GameWorkRepo,
    LearnedSkillRepo,
    LLMRepo,
    MemoryCorrectionRepo,
    MemoryCueLogRepo,
    MemoryIndexRepo,
    MemoryReviewRepo,
    RundownInstanceRepo,
    RundownRepo,
    RundownTransitionRepo,
    SessionRepo,
    SimRepo,
    SocialFactRepo,
    TalkCardRepo,
    ToolCallRepo,
    TopicRepo,
    ViewerCandidateRepo,
    ViewerIdentityRepo,
    ViewerRepo,
)
from src.modules.storage.schema import (
    SCHEMA_VERSION,
    build_schema_sql,
    list_expected_tables,
)


logger = get_logger("SQLiteDatabase")


class SchemaVersionDowngradeError(RuntimeError):
    """数据库 schema 版本高于当前代码（这份库来自更新的程序）。"""


class SchemaMigrationTamperedError(RuntimeError):
    """迁移记录表与迁移注册表不一致：已执行版本的脚本内容与记录表里的指纹对不上，或版本已不在注册表内。

    迁移机制隐含契约"同一版本号内容不可变"：版本号一经执行记录就不再重跑，
    脚本事后被改动不会重放，差异会静默留在库里。
    """


# =============================================================================
# 单实例工厂
# =============================================================================

_default_db: Optional["SQLiteDatabase"] = None


def sqlite_database() -> "SQLiteDatabase":
    """获取/创建默认 SQLiteDatabase（进程内单例）。"""
    global _default_db
    if _default_db is None:
        from src.modules.storage._default_path import DEFAULT_DB_PATH  # 延迟导入避免循环

        _default_db = SQLiteDatabase(db_path=DEFAULT_DB_PATH)
    return _default_db


# =============================================================================
# SQLiteDatabase 实现
# =============================================================================


class SQLiteDatabase:
    """存储装配入口：连接/生命周期/schema + 按域仓储。

    使用方式：
        db = SQLiteDatabase(Path("data/amaidesu.db"))
        await db.initialize()
        # 领域读写经仓储（组合根按消费者需要分发）
        rows = await db.chat.list_recent_live_chat(live_session_id=1)
        # 运维/自检的原始执行侧
        rows = await db.execute("SELECT * FROM viewers WHERE user_id = ?", ("123",))
        await db.close()

    多实例场景（不同 DB 文件）可独立创建；共用一个文件的不同实例
    会共享物理连接（SQLite 进程级锁），但每个实例持有独立的
    ``SQLiteConnectionManager``（按线程连接表互不干扰）。
    """

    def __init__(
        self,
        db_path: Path,
        *,
        timeout: float = 30.0,
        auto_apply_schema: bool = True,
        snapshot_root: Optional[Path] = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._manager = SQLiteConnectionManager(self._db_path, timeout=timeout)
        self._auto_apply_schema = auto_apply_schema
        self._initialized = False
        # 按域仓储（同一连接面；消费者按需注入其中一个或几个）
        self.sessions = SessionRepo(self._manager)
        self.chat = ChatRepo(self._manager)
        self.viewers = ViewerRepo(self._manager)
        # 观众身份的人工处理（待确认、合并、取消关联；WebUI 写操作）
        self.viewer_identity = ViewerIdentityRepo(self._manager)
        self.sim = SimRepo(self._manager)
        self.events = EventRepo(self._manager)
        # 游戏 Agent 的生物名册（主播起的名字、谁死了，按世界分开、跨场次记得）
        self.game_creatures = GameCreatureRepo(self._manager)
        # 游戏 Agent 的工作文档（工作笔记与待办，按游戏与存档跨重启保留）
        self.game_work = GameWorkRepo(self._manager)
        self.game_work_docs = GameWorkDocsRepo(self._manager)
        # 问题反馈截图是诊断产物：根目录由组合根传入（诊断落盘根下的 problem_feedback/），
        # 不进配置；None 表示本实例不装配截图存取
        self.game_problem_feedback = GameProblemFeedbackRepo(self._manager, snapshot_root=snapshot_root)
        # 问题反馈推送结果（每次往开发群或 GitHub 推一条问题反馈追加一行，成与不成都记）
        self.game_problem_feedback_delivery = GameProblemFeedbackDeliveryRepo(self._manager)
        # 游戏 Agent 自建技能卡（按游戏、作用域与存档持久化可复用操作流程）
        self.learned_skills = LearnedSkillRepo(self._manager)
        self.llm = LLMRepo(self._manager)
        self.rundowns = RundownRepo(self._manager)
        # 流程单实例快照与变更事实（崩溃恢复 / 分析数据来源；接线由流程单切片承担）
        self.rundown_instances = RundownInstanceRepo(self._manager)
        self.rundown_transitions = RundownTransitionRepo(self._manager)
        self.topics = TopicRepo(self._manager)
        # 话题卡（提问箱 / 往场趣事 / 二选一态度）：编排台维护，主播杂谈冷场时抽来开话头
        self.talk_cards = TalkCardRepo(self._manager)
        # 承诺表：承诺与场次档案（下播整理写入；WebUI 查看、纠错与手建）
        self.commitments = CommitmentRepo(self._manager)
        self.archive = ArchiveRepo(self._manager)
        # 记忆检索的派生索引（主播的索引任务补算，回忆与被动想起查询）
        self.memory_index = MemoryIndexRepo(self._manager)
        # 记忆线索记录（被动想起推了哪张、谁触发的、用上没有；复盘面板读）
        self.memory_cue_log = MemoryCueLogRepo(self._manager)
        # 记忆页人工审核（改标题、标稳定、放回、新增、删行、标已审，连同改动记录）
        self.memory_review = MemoryReviewRepo(self._manager)
        # 观众候选：整理写进待审区，记忆页批准或驳回（批准前对她完全不可见）
        self.viewer_candidates = ViewerCandidateRepo(self._manager)
        # 游戏里的人：按 UUID 认出的玩家、和她的互动、游戏公屏、运营者确认的观众关联
        self.game_players = GamePlayerRepo(self._manager)
        # 切片段：AI 提议 + 运营手调的切片时段（WebUI 切片页与切割器读写）
        self.clips = ClipRepo(self._manager)
        # 工具调用记录：ToolRegistry 埋点落库，复盘看板的工具统计读这里
        self.tool_calls = ToolCallRepo(self._manager)
        # 游戏社交事实：她与游戏里的人怎么相处的可核对事实（场内工具登记，下播整理归纳）
        self.social_facts = SocialFactRepo(self._manager)
        # 场内更正：主播决策工具或运营递话在本场对记忆摘要行或承诺的当场纠正
        self.memory_corrections = MemoryCorrectionRepo(self._manager)

    # -------------------- 属性 --------------------

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def manager(self) -> SQLiteConnectionManager:
        return self._manager

    @property
    def initialized(self) -> bool:
        return self._initialized

    # -------------------- 生命周期 --------------------

    async def initialize(self) -> None:
        """初始化：建库目录、应用 schema、写入版本记录。幂等。"""
        if self._initialized:
            return

        # 确保父目录存在
        parent = self._db_path.parent
        if parent and not parent.exists():
            await self._run_in_executor(parent.mkdir, parents=True, exist_ok=True)

        # 应用 schema（DDL 全 IF NOT EXISTS，幂等）
        if self._auto_apply_schema:
            await self._run_in_executor(self._apply_schema_blocking)

        self._initialized = True
        logger.info(f"SQLiteDatabase 初始化完成: {self._db_path}")

    async def close(self) -> None:
        """关闭全部线程持有的连接（正在事务中的连接由其线程在事务收尾后关闭）。"""
        await self._run_in_executor(self._manager.close_all)
        self._initialized = False
        logger.info(f"SQLiteDatabase 已关闭: {self._db_path}")

    # -------------------- 健康检查 / 自检 --------------------

    async def is_healthy(self) -> bool:
        """运行 ``SELECT 1`` 检查数据库可达。"""
        try:
            row = await self.execute_fetchone("SELECT 1 AS ok")
            return bool(row and row["ok"] == 1)
        except Exception as exc:  # noqa: BLE001 边界处吸收 + 日志
            logger.warning(f"SQLiteDatabase 健康检查失败: {exc}")
            return False

    async def table_exists(self, table_name: str) -> bool:
        """检查指定表是否存在（sqlite_master）。"""
        rows = await self.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        return len(rows) > 0

    async def list_tables(self) -> List[str]:
        """返回当前 sqlite_master 中所有用户表的名称。"""
        rows = await self.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return [row["name"] for row in rows]

    async def assert_schema_ready(self) -> None:
        """断言业务表 + schema_migrations 全部存在；缺一即抛 RuntimeError。

        用于启动健康检查；不通过即阻止启动。
        """
        actual = set(await self.list_tables())
        expected = set(list_expected_tables())
        missing = expected - actual
        if missing:
            raise RuntimeError(f"SQLiteDatabase schema 不完整，缺失表: {sorted(missing)}。已存在: {sorted(actual)}")
        logger.debug(f"SQLiteDatabase schema 自检通过: {len(expected)} 张表齐备")

    async def get_schema_version(self) -> int:
        """返回当前已应用的 schema 版本（无记录则 0）。"""
        rows = await self.execute("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1")
        if not rows:
            return 0
        return int(rows[0]["version"])

    # -------------------- 原始执行侧（async 包装） --------------------
    # 仅供运维脚本、自检与测试使用；业务表读写一律走 repos/ 的域仓储。

    async def execute(
        self,
        sql: str,
        params: Any = (),
    ) -> List[sqlite3.Row]:
        """执行单条 SQL，返回 ``sqlite3.Row`` 列表。

        - SELECT：返回行列表
        - INSERT/UPDATE/DELETE：返回空行列表，rowcount/ lastrowid 通过
          ``execute_returning`` 拿
        """

        def _exec() -> List[sqlite3.Row]:
            with self._manager.transaction() as conn:
                cursor = conn.execute(sql, params if params is not None else ())
                rows = cursor.fetchall()
                return list(rows)

        return await self._run_in_executor(_exec)

    async def execute_returning(
        self,
        sql: str,
        params: Any = (),
    ) -> Optional[sqlite3.Row]:
        """执行 INSERT/UPDATE/DELETE 并 RETURNING 一行（如 last_insert_rowid）。

        RETURNING 未产生行（如 DELETE 未命中任何行）时返回 ``None``，
        调用方以 ``None`` 判定"无行受影响"。
        """

        def _exec() -> Optional[sqlite3.Row]:
            with self._manager.transaction() as conn:
                cursor = conn.execute(sql, params if params is not None else ())
                return cursor.fetchone()

        return await self._run_in_executor(_exec)

    async def execute_fetchone(
        self,
        sql: str,
        params: Any = (),
    ) -> Optional[sqlite3.Row]:
        """fetchone 版便捷调用，未命中返回 ``None``。"""

        def _exec() -> Optional[sqlite3.Row]:
            with self._manager.transaction() as conn:
                cursor = conn.execute(sql, params if params is not None else ())
                return cursor.fetchone()

        return await self._run_in_executor(_exec)

    async def execute_script(self, script_sql: str) -> None:
        """执行多语句脚本（DDL 首选）。自动包裹事务。"""

        def _exec() -> None:
            with self._manager.transaction() as conn:
                conn.executescript(script_sql)

        await self._run_in_executor(_exec)

    # -------------------- 内部 --------------------

    async def _run_in_executor(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """统一 ``asyncio.to_thread`` 防漏（内部所有同步调用都走这里）。"""
        return await run_in_executor(fn, *args, **kwargs)

    # -------------------- Schema 应用（同步，仅本类内部） --------------------

    def _apply_schema_blocking(self) -> None:
        """同步执行 schema 应用；由 ``initialize()`` 在 executor 内调度。"""
        # 迁移记录校验在 DDL 之前：库停在可疑状态时不继续改库
        self._validate_migration_records_blocking()

        # 升版前先快照旧库（备份失败只告警，不阻塞迁移）
        pre_version = self._peek_pre_migration_version_blocking()
        if pre_version is not None:
            self._backup_before_migration(pre_version)

        # 应用 DDL（IF NOT EXISTS 幂等，含最新列）
        with self._manager.transaction() as conn:
            conn.executescript(build_schema_sql())

        # 推进版本：执行 [current+1, SCHEMA_VERSION] 区间内的迁移回调
        # （回调原地修改、幂等），随后写入版本记录
        with self._manager.transaction() as conn:
            existing = conn.execute("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone()
            current_version = int(existing["version"]) if existing else 0
            if current_version < SCHEMA_VERSION:
                for version in range(current_version + 1, SCHEMA_VERSION + 1):
                    migration = SCHEMA_MIGRATIONS.get(version)
                    if migration is not None:
                        migration(conn)
                    self._record_migration_blocking(conn, version)
                logger.info(f"SQLiteDatabase schema 已应用: version={SCHEMA_VERSION}（前版本={current_version}）")
            elif current_version > SCHEMA_VERSION:
                raise SchemaVersionDowngradeError(
                    f"数据库 schema 版本 ({current_version}) 高于代码期望 ({SCHEMA_VERSION})："
                    f"这份库来自更新的版本，旧代码继续使用会按旧建库语句重建已删除的表并与新口径分叉。"
                    f"请换回新版本程序，或先用升级前备份恢复。"
                )
            else:
                logger.debug(f"SQLiteDatabase schema 已是当前版本: {SCHEMA_VERSION}")

    def _validate_migration_records_blocking(self) -> None:
        """DDL 前校验迁移记录表：已记录版本的脚本指纹与当前文件比对，不一致即硬错。

        指纹为空的记录（v46 回填前的老记录）视为"指纹未知"放行，由本轮迁移的
        回填迁移补齐；高于 ``SCHEMA_VERSION`` 的记录交给降版检查处理，此处跳过。
        """
        if not self._db_path.exists():
            return
        try:
            conn = sqlite3.connect(str(self._db_path))
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "schema_migrations" not in tables:
                    return
                columns = {row[1] for row in conn.execute("PRAGMA table_info(schema_migrations)")}
                if "content_hash" in columns:
                    rows = conn.execute("SELECT version, content_hash FROM schema_migrations").fetchall()
                else:
                    rows = [(row[0], None) for row in conn.execute("SELECT version FROM schema_migrations")]
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(f"读取迁移记录表失败（跳过指纹校验）: {exc}")
            return

        for version_raw, stored_hash in rows:
            version = int(version_raw)
            if version > SCHEMA_VERSION:
                continue
            if version not in SCHEMA_MIGRATIONS:
                raise SchemaMigrationTamperedError(
                    f"迁移记录表中记录了版本 {version}，但当前代码的迁移注册表里没有这个版本的迁移脚本。"
                    f"这通常意味着脚本文件被删除或版本号被改动，记录表与代码已对不上。"
                    f"请恢复该版本对应的迁移脚本，或用升级前备份恢复数据库。"
                )
            if stored_hash is None:
                continue
            current_hash = compute_content_hash(SCHEMA_MIGRATION_FILES[version])
            if current_hash != stored_hash:
                raise SchemaMigrationTamperedError(
                    f"迁移版本 {version} 的脚本在执行后被改动过：记录表中存的指纹与当前脚本文件不一致。"
                    f"已执行过的迁移不会重跑，改动内容不会落到库里。"
                    f"若确认改动无害，请显式更新记录表中该版本的指纹；否则请回退脚本改动。"
                )

    def _record_migration_blocking(self, conn: sqlite3.Connection, version: int) -> None:
        """写入版本记录；记录表已有指纹列时一并记入当前脚本文件的内容指纹。

        指纹列是否在位以 PRAGMA 为准：旧库升到 v46 之前记录表还没有该列，
        此时按两列写入，指纹由 v46 回填补齐。
        """
        applied_at_ms = int(time.time() * 1000)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(schema_migrations)")}
        if "content_hash" in columns:
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at_ms, content_hash) VALUES (?, ?, ?)",
                (version, applied_at_ms, compute_content_hash(SCHEMA_MIGRATION_FILES[version])),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at_ms) VALUES (?, ?)",
                (version, applied_at_ms),
            )

    def _peek_pre_migration_version_blocking(self) -> Optional[int]:
        """DDL 前探测旧库版本；返回 ``None`` 表示无需备份（全新库或已是最新版本）。"""
        if not self._db_path.exists():
            return None
        try:
            conn = sqlite3.connect(str(self._db_path))
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not tables:
                    return None
                if "schema_migrations" not in tables:
                    # 有业务表但无版本记录：前版本时代的旧库，按版本 0 处理
                    return 0
                row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
                version = int(row[0]) if row and row[0] is not None else 0
                return version if version < SCHEMA_VERSION else None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(f"探测 schema 版本失败（跳过迁移前备份）: {exc}")
            return None

    def _backup_before_migration(self, pre_version: int) -> None:
        """用 SQLite 在线备份 API 快照当前库到 ``<db目录>/backups/``。

        备份默认不自动清理；配置了 ``[retention].raw_days`` 后随保留期统一清理（与迁移时
        移入的旧记忆目录同一口径）。备份失败仅告警，不阻塞迁移（启动可用性优先于备份完备性）。
        """
        try:
            backup_dir = self._db_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            # 微秒精度：尽量让同秒多次备份（或极快重连）的文件名不同
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
            base_name = f"{self._db_path.stem}-pre-v{SCHEMA_VERSION}-{stamp}"
            target = backup_dir / f"{base_name}.db"
            # Windows 时钟分辨率较粗，连续两次备份可能拿到同一时间戳；目标已存在时追加
            # -1、-2 序号避让，否则 backup() 会覆盖上一份，违背"多次备份共存"的约定
            suffix = 0
            while target.exists():
                suffix += 1
                target = backup_dir / f"{base_name}-{suffix}.db"
            source = sqlite3.connect(str(self._db_path))
            try:
                destination = sqlite3.connect(str(target))
                try:
                    source.backup(destination)
                finally:
                    destination.close()
            finally:
                source.close()
            logger.info(f"schema 迁移前备份完成（v{pre_version} → v{SCHEMA_VERSION}）: {target}")
        except Exception as exc:  # noqa: BLE001 备份失败不阻塞迁移
            logger.warning(f"schema 迁移前备份失败，继续迁移: {exc}")


__all__ = ["SQLiteDatabase", "sqlite_database"]
