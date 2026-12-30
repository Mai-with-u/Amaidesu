"""ViewerRepo —— viewers 观众表仓储。

一行 = 某个平台上的一位观众，``viewers.id`` 是内部观众 ID。外部身份记在同一行：
``account_id``（平台账号 ID，B 站 uid）与 ``open_id`` + ``open_app_id``（开放平台
发给某个应用的 ID）。记录器对每条观众消息先 ``resolve_viewer`` 归到一位观众，
再按观众 ID 记计数。

**解析规则**（同一平台内）：

1. 同种 ID 命中就是这个人；每次命中刷新 ``name_seen_ms``，昵称变了则改名并
   记入昵称记录（``viewer_names``）。
2. ID 未命中时，在同平台、同 ``simulated`` 的观众里找当前昵称完全相同、且对应
   ID 列空着的候选。对应列已有另一个值的同名观众不是候选——同一种 ID 不同值
   就是另一个账号，说明昵称已经易主。
3. 没有候选就新建；时限大于 0、唯一候选且它的昵称在时限内出现过，就把新 ID
   记到它身上；时限为 0（默认，不自动关联）、超出时限或候选不止一个，则新建并
   标为待确认，建议并入昵称最近出现的候选。
4. 占位昵称（采集器拿不到昵称时填的值、打码昵称）不参与匹配，也不覆盖已知昵称。

只按当前昵称匹配，曾用名不参与：旧昵称可能已经被别人拿走。

计数口径为**历史累计**：场次删除会级联清理明细，但本表计数不随之回滚，
WebUI 以"历史累计 / 现存记录"口径标注这一差异。付费统计（``paid_count`` /
``paid_amount``）：付费次数 = 礼物 + SC + 上舰，金额单位 = 平台最小虚拟货币
单位（B 站金瓜子）；免费礼物（银瓜子）由调用方按 ``currency`` 过滤后不计入。

来访记账（``sessions_count`` / ``prev_seen_ms`` / ``last_session_id``）是跨场
交往的累计层，原始明细落 ``viewer_visits``（进房）与 ``viewer_likes``（点赞）：
弹幕、进房、点赞都触发同一条来访链（``_mark_session_visit``）——跨场首笔事件把
原 ``last_active_ms`` 抄进 ``prev_seen_ms``、``sessions_count + 1``、
``last_session_id`` 记为本场；同场内后续事件靠 ``last_session_id`` 天然不重复
计次。

读接口按内部观众 ID 取数；只拿得到消息里外部 ID 的调用方先经 ``find_viewer_id``
换算。返回的观众行带 ``user_id`` 列 = 代表外部 ID（账号 ID 优先，其次开放平台 ID，
没有真实 ID 时为空串），供展示用。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, time as dt_time
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from src.modules.storage.models.memory import Viewer, ViewerName, ViewerSelfNote
from src.modules.storage.repos._base import BaseRepo
from src.modules.utils.time_utils import now_ms

IdKind = Literal["account", "open"]
ResolveOutcome = Literal["matched_id", "linked_by_name", "created", "pending"]
FamiliarityTier = Literal["close", "regular", "none"]

# 采集器拿不到昵称时填的占位名：官方开放平台填 unknown，LAPLACE 与旧版填"未知用户"，
# 早期主播回复尚未建档的观众时记过"?"；这些名字不代表任何人
_PLACEHOLDER_NAMES = frozenset({"", "?", "unknown", "未知用户"})
# 未登录连接拿到的昵称会被打码成"用***"一类，同样不能拿来认人
_MASK_MARK = "***"

# 代表外部 ID：账号 ID 优先，其次开放平台 ID
_USER_ID_EXPR = "COALESCE(account_id, open_id, '')"
_SELECT_VIEWER = f"SELECT *, {_USER_ID_EXPR} AS user_id FROM viewers"
_MATCH_EXTERNAL = "platform=? AND (account_id=? OR open_id=?)"
# 展示曾用名时最多带几个（最近用过的在前）；在场认人与老观众线索最多带 2 个且过滤单字昵称
_FORMER_NAMES_LIMIT = 2
_MIN_FORMER_NAME_LEN = 2


def is_placeholder_name(name: Optional[str]) -> bool:
    """昵称是否为占位值（不参与昵称匹配、不覆盖已知昵称、不进昵称记录）。"""
    text = (name or "").strip()
    return text.lower() in _PLACEHOLDER_NAMES or _MASK_MARK in text


@dataclass(frozen=True)
class ViewerResolution:
    """一次身份解析的结果：归到哪位观众，以及是怎么归过去的。"""

    viewer_id: int
    outcome: ResolveOutcome
    # outcome=pending 时为建议并入的老观众；linked_by_name 时为被关联的观众（同 viewer_id）
    candidate_id: Optional[int] = None


@dataclass(frozen=True)
class ViewerNameMatch:
    """按昵称找到的观众：``by_former_name`` 为真表示命中的是他的曾用名。"""

    viewer_id: int
    current_name: str
    by_former_name: bool


@dataclass(frozen=True)
class ViewerPresenceStats:
    """观众在场认人用的合并统计：把待确认（pending）身份关联簇合并后计算的过往场次数、互动计数与曾用名。"""

    primary_viewer_id: int
    cluster_viewer_ids: Tuple[int, ...]
    user_name: str
    earlier_sessions: int
    prev_seen_ms: Optional[int]
    forget_requested_at_ms: Optional[int]
    replied_count: int = 0
    paid_count: int = 0
    has_guard: bool = False
    former_names: Tuple[str, ...] = ()

    @property
    def familiarity_tier(self) -> FamiliarityTier:
        """按过往来访场次与互动、付费、大航海记录分层判定熟悉度；待删观众一律降为 none。"""
        if self.forget_requested_at_ms is not None:
            return "none"
        if (
            self.has_guard
            or (self.earlier_sessions >= 6 and self.replied_count >= 5)
            or (self.earlier_sessions >= 4 and self.paid_count >= 3)
        ):
            return "close"
        if self.earlier_sessions >= 3 or (
            self.earlier_sessions >= 2 and (self.replied_count >= 3 or self.paid_count >= 1)
        ):
            return "regular"
        return "none"


class ViewerRepo(BaseRepo):
    """viewers 观众表与 viewer_names 昵称记录的读写。"""

    # list_viewer_stats 排序白名单——防 SQL 注入，禁止字符串拼接列名
    _ORDER_BY_WHITELIST: tuple = (
        "message_count",
        "gift_count",
        "like_count",
        "replied_count",
        "interaction_count",
        "paid_count",
        "paid_amount",
        "last_active_ms",
    )
    # 排序方向白名单，与列名同样只做白名单拼接
    _ORDER_DIR_WHITELIST: tuple = ("ASC", "DESC")
    # 活跃时段过滤取值：today=本地时区今日零点后，week=近 7 天（含今日）
    _ACTIVE_WITHIN_CHOICES: tuple = ("today", "week")

    # -------------------- 读取 --------------------

    async def get_viewer(self, *, viewer_id: int) -> Optional[Viewer]:
        """按内部观众 ID 取观众行（带 ``user_id`` 代表外部 ID 列）；不存在返回 None。"""

        def _exec() -> Optional[Viewer]:
            with self._manager.transaction() as conn:
                row = conn.execute(f"{_SELECT_VIEWER} WHERE id=?", (int(viewer_id),)).fetchone()  # noqa: S608
                return Viewer.model_validate(dict(row)) if row else None

        return await self._run_in_executor(_exec)

    async def get_avatar_urls(self, *, viewer_ids: Sequence[int]) -> Dict[int, str]:
        """批量取观众头像图床 URL（回看明细行补头像用）；未采集到的观众不出现在结果里。"""
        ids = sorted({int(vid) for vid in viewer_ids if vid})
        if not ids:
            return {}

        def _exec() -> Dict[int, str]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT id, avatar_url FROM viewers WHERE id IN ({placeholders}) AND avatar_url<>''",  # noqa: S608 占位符由代码生成
                    ids,
                ).fetchall()
                return {int(row["id"]): str(row["avatar_url"]) for row in rows}

        return await self._run_in_executor(_exec)

    async def list_names(self, *, viewer_id: int) -> List[ViewerName]:
        """观众用过的昵称（含当前昵称），最近出现的在前。"""

        def _exec() -> List[ViewerName]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT user_name, first_seen_ms, last_seen_ms FROM viewer_names WHERE viewer_id=?"
                    " ORDER BY last_seen_ms DESC, first_seen_ms DESC",
                    (int(viewer_id),),
                ).fetchall()
                return [ViewerName.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_former_names(self, *, viewer_id: int, current_name: str) -> List[str]:
        """曾用名（不含当前昵称），最近用过的在前，最多几个——给主播认人用。"""
        rows = await self.list_names(viewer_id=viewer_id)
        names = [row.user_name for row in rows if row.user_name != current_name]
        return names[:_FORMER_NAMES_LIMIT]

    async def list_known_names(self) -> List[str]:
        """全部已知观众昵称（当前昵称与曾用名去重，按名字排序）。

        回忆工具用它做两件事：把跨场结果里出现的昵称替换成"某位观众"、认出
        "关键词本身就是某位观众的名字"。占位昵称（采集器拿不到昵称时填的值、
        打码昵称）不代表任何人，不返回；2 字以上的长度门槛由调用方按遮名规则过滤。
        """

        def _exec() -> List[str]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT user_name FROM viewers WHERE user_name <> ''"
                    " UNION SELECT user_name FROM viewer_names WHERE user_name <> ''"
                    " ORDER BY user_name"
                ).fetchall()
                return [str(row[0]) for row in rows if not is_placeholder_name(str(row[0]))]

        return await self._run_in_executor(_exec)

    async def list_viewer_stats(
        self,
        *,
        platform: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
        order_by: str = "message_count",
        order_dir: str = "DESC",
        active_within: Optional[str] = None,
        exclude_simulated: bool = False,
    ) -> Tuple[List[Viewer], int]:
        """列出观众（支持平台过滤 / 搜索 / 活跃时段 / 分页），返回 ``(rows, total)``。

        ``platform`` 为 None 时返回全部平台；``search`` 对账号 ID / 开放平台 ID /
        昵称做 LIKE 模糊匹配（``%`` / ``_`` / ``\\`` 按字面解释，经 ESCAPE 转义）；
        ``active_within`` 为 None 时不过滤活跃时段；``exclude_simulated`` 为真时
        排除模拟观众（回放造的数据），默认不过滤；``total`` 为命中过滤条件的全量
        行数，供分页器使用。``order_by`` / ``order_dir`` / ``active_within`` 仅接受
        白名单取值，非法值直接 ``ValueError``——避免任何字符串拼接。
        """
        if order_by not in self._ORDER_BY_WHITELIST:
            raise ValueError(f"list_viewer_stats order_by 非法: {order_by!r}，允许值: {self._ORDER_BY_WHITELIST}")
        if order_dir not in self._ORDER_DIR_WHITELIST:
            raise ValueError(f"list_viewer_stats order_dir 非法: {order_dir!r}，允许值: {self._ORDER_DIR_WHITELIST}")
        if active_within is not None and active_within not in self._ACTIVE_WITHIN_CHOICES:
            raise ValueError(
                f"list_viewer_stats active_within 非法: {active_within!r}，允许值: {self._ACTIVE_WITHIN_CHOICES}"
            )

        clauses: List[str] = []
        params: List[Any] = []
        if platform:
            clauses.append("platform=?")
            params.append(platform)
        if exclude_simulated:
            clauses.append("simulated=0")
        if active_within is not None:
            if active_within == "today":
                threshold_ms = int(datetime.combine(datetime.now().date(), dt_time.min).timestamp() * 1000)
            else:
                threshold_ms = now_ms() - 7 * 86_400_000
            clauses.append("last_active_ms >= ?")
            params.append(threshold_ms)
        if search:
            # LIKE 元字符按字面匹配：手工转义 + ESCAPE 子句，杜绝搜索框注入通配符
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            clauses.append(
                "(account_id LIKE ? ESCAPE '\\' OR open_id LIKE ? ESCAPE '\\' OR user_name LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        def _exec() -> Tuple[List[Viewer], int]:
            with self._manager.transaction() as conn:
                total_row = conn.execute("SELECT COUNT(*) AS n FROM viewers" + where_sql, params).fetchone()
                total = int(total_row["n"]) if total_row else 0
                cur = conn.execute(
                    f"{_SELECT_VIEWER}{where_sql} ORDER BY {order_by} {order_dir} LIMIT ? OFFSET ?",  # noqa: S608
                    [*params, limit, offset],
                )
                return [Viewer.model_validate(dict(row)) for row in cur.fetchall()], total

        return await self._run_in_executor(_exec)

    async def viewer_insight_buckets(self) -> Dict[str, int]:
        """观众活跃分桶与互动覆盖计数（互动分析页查询接口）。

        分桶互斥：``active_today``（本地时区今日零点后活跃）、``active_week``
        （近 7 天但非今日）、``active_month``（近 30 天但非近 7 天）、
        ``active_older``（更早）。``never_replied`` 为主播从未回复过的观众数，
        ``gift_viewers`` 为送过礼的观众数。
        """

        now = now_ms()
        today_start_ms = int(datetime.combine(datetime.now().date(), dt_time.min).timestamp() * 1000)
        week_ms = now - 7 * 86_400_000
        month_ms = now - 30 * 86_400_000

        def _exec() -> Dict[str, int]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT"
                    " COUNT(*) AS total,"
                    " COALESCE(SUM(CASE WHEN last_active_ms >= ? THEN 1 ELSE 0 END), 0) AS active_today,"
                    " COALESCE(SUM(CASE WHEN last_active_ms >= ? AND last_active_ms < ? THEN 1 ELSE 0 END), 0) AS active_week,"
                    " COALESCE(SUM(CASE WHEN last_active_ms >= ? AND last_active_ms < ? THEN 1 ELSE 0 END), 0) AS active_month,"
                    " COALESCE(SUM(CASE WHEN last_active_ms < ? THEN 1 ELSE 0 END), 0) AS active_older,"
                    " COALESCE(SUM(CASE WHEN replied_count = 0 THEN 1 ELSE 0 END), 0) AS never_replied,"
                    " COALESCE(SUM(CASE WHEN gift_count > 0 THEN 1 ELSE 0 END), 0) AS gift_viewers"
                    " FROM viewers",
                    (today_start_ms, week_ms, today_start_ms, month_ms, week_ms, month_ms),
                ).fetchone()
                return {key: int(row[key]) if row is not None else 0 for key in row.keys()} if row is not None else {}

        return await self._run_in_executor(_exec)

    # -------------------- 身份解析 --------------------

    async def resolve_viewer(
        self,
        *,
        platform: str,
        id_kind: IdKind,
        external_id: str,
        user_name: str,
        timestamp_ms: int,
        name_match_window_ms: int,
        open_app_id: str = "",
        simulated: bool = False,
        avatar_url: str = "",
    ) -> ViewerResolution:
        """把一条消息的外部身份归到一位观众（规则见模块说明），必要时新建观众。

        ``avatar_url`` 非空时随身份解析写入观众行（建行带上、认出即刷新），
        用户换头像自动跟随；空串不动既有值。
        """

        def _exec() -> ViewerResolution:
            # 先查后建必须拿写锁再查：记录器并发处理同一位新观众的两条消息时，
            # 后到的一条要等先到的建档提交后再查，才不会重复新建、撞唯一约束丢统计
            with self._manager.transaction(immediate=True) as conn:
                # 先按 ID 找人：找到了就是他，顺带刷新昵称与头像
                viewer_id = _find_by_id(conn, platform, id_kind, external_id, open_app_id)
                if viewer_id is not None:
                    _touch_name(conn, viewer_id, user_name, timestamp_ms)
                    _refresh_avatar(conn, viewer_id, avatar_url)
                    return ViewerResolution(viewer_id, "matched_id")
                # ID 没见过：按当前昵称找同平台的老观众。时限为 0（默认）时一律不自动关联，
                # 同名的新 ID 只挂并入建议：起个同名新号就能被认成老观众，要运营者确认才算数；
                # 使用者填了时限，才在时限内唯一候选时自动关联
                candidates = (
                    []
                    if is_placeholder_name(user_name)
                    else _name_candidates(conn, platform, id_kind, open_app_id, user_name, simulated)
                )
                if (
                    name_match_window_ms > 0
                    and len(candidates) == 1
                    and timestamp_ms - int(candidates[0]["name_seen_ms"]) <= name_match_window_ms
                ):
                    linked = int(candidates[0]["id"])
                    _attach_id(conn, linked, id_kind, external_id, open_app_id)
                    _touch_name(conn, linked, user_name, timestamp_ms)
                    _refresh_avatar(conn, linked, avatar_url)
                    return ViewerResolution(linked, "linked_by_name", linked)
                # 不自动关联、超出时限或候选不唯一：先建新观众照常处理消息，挂一条并入建议等人工确认
                suggested = max(candidates, key=lambda r: int(r["name_seen_ms"]))["id"] if candidates else None
                new_id = _insert_viewer(
                    conn,
                    platform=platform,
                    id_kind=id_kind,
                    external_id=external_id,
                    open_app_id=open_app_id,
                    user_name=user_name,
                    timestamp_ms=timestamp_ms,
                    simulated=simulated,
                    candidate_id=int(suggested) if suggested is not None else None,
                    avatar_url=avatar_url,
                )
                if suggested is None:
                    return ViewerResolution(new_id, "created")
                return ViewerResolution(new_id, "pending", int(suggested))

        return await self._run_in_executor(_exec)

    async def find_viewer_id(self, *, platform: str, external_id: str) -> Optional[int]:
        """按外部 ID（账号 ID 或开放平台 ID）查观众 ID；只查不建，未命中返回 None。"""

        def _exec() -> Optional[int]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT id FROM viewers WHERE {_MATCH_EXTERNAL} ORDER BY id LIMIT 1",  # noqa: S608 常量片段
                    (platform, external_id, external_id),
                ).fetchone()
                return int(row["id"]) if row else None

        return await self._run_in_executor(_exec)

    async def find_viewer_id_by_identity(
        self, *, platform: str, id_kind: IdKind, external_id: str, open_app_id: str = ""
    ) -> Optional[int]:
        """按"平台 + ID 种类 + 外部 ID"查观众 ID；只查不建，未命中返回 None。

        与 ``find_viewer_id`` 的差别：按 ID 种类选列查（账号 ID 查 account_id、
        开放平台 ID 查 open_id），不把两种 ID 混着比——混着比会把同平台下
        恰好同串的账号 ID 与开放平台 ID 认成同一人。
        """
        found = await self.find_viewer_ids_by_identity(
            platform=platform, id_kind=id_kind, external_ids=[external_id], open_app_id=open_app_id
        )
        return found.get(external_id)

    async def find_viewer_ids_by_identity(
        self, *, platform: str, id_kind: IdKind, external_ids: Sequence[str], open_app_id: str = ""
    ) -> Dict[str, int]:
        """批量按"平台 + ID 种类 + 外部 ID"查观众 ID；只查不建，未命中的不出现在结果里。

        一次查询覆盖整批弹幕（每条消息一次查询会拖慢决策回合），账号 ID 查
        account_id、开放平台 ID 查 open_id——两种 ID 不混着比。
        """
        ids = [str(x) for x in external_ids if str(x)]
        if not ids:
            return {}

        def _exec() -> Dict[str, int]:
            placeholders = ",".join("?" * len(ids))
            with self._manager.transaction() as conn:
                if id_kind == "account":
                    rows = conn.execute(
                        "SELECT account_id AS external_id, id FROM viewers"  # noqa: S608 占位符由代码拼
                        f" WHERE platform=? AND account_id IN ({placeholders})",
                        (platform, *ids),
                    ).fetchall()
                else:
                    # 存量迁移来的行不知道应用（应用 ID 为空）也算命中
                    rows = conn.execute(
                        "SELECT open_id AS external_id, id FROM viewers"  # noqa: S608 占位符由代码拼
                        f" WHERE platform=? AND open_id IN ({placeholders})"
                        " AND (open_app_id=? OR open_app_id='') ORDER BY (open_app_id=?) DESC",
                        (platform, *ids, open_app_id, open_app_id),
                    ).fetchall()
                found: Dict[str, int] = {}
                for row in rows:
                    external_id = str(row["external_id"])
                    # 同串命中多行时取最先命中的（开放平台 ID 的应用优先级已由排序保证）
                    found.setdefault(external_id, int(row["id"]))
                return found

        return await self._run_in_executor(_exec)

    async def resolve_presence_stats(
        self,
        *,
        platform: str = "",
        external_id: str = "",
        user_name: str = "",
        viewer_id: Optional[int] = None,
        current_session_id: Optional[int] = None,
    ) -> Optional[ViewerPresenceStats]:
        """解析一位发言或进房观众的合并来访统计，不把待确认（pending）身份关联拆成两份。

        - 先按 ``viewer_id``、``(platform, external_id)``（不限平台时仅按外部 ID 查唯一非模拟行）或当前昵称定位主行；
        - 再把该行与 ``link_status='pending'`` 指向它（或它指向的候选老观众）归成一个同人簇；
        - ``earlier_sessions`` 综合两方面且不重复计场：① 明细表（弹幕/礼物/醒目留言/上舰/进房）在非本场正式场上的去重场次数；
          ② 各行历史累计 ``sessions_count`` 扣除本场与同场重叠后的累加值，取较大者（兼顾历史删场后明细已清的情形）。
          点赞明细不参与"来过几场"：点赞必然发生在进房之后，到场以进房为准，两个口径不混算。
        """

        def _exec() -> Optional[ViewerPresenceStats]:
            with self._manager.transaction() as conn:
                anchor = None
                if viewer_id is not None:
                    anchor = conn.execute(
                        f"{_SELECT_VIEWER} WHERE id=?",  # noqa: S608
                        (int(viewer_id),),
                    ).fetchone()
                if anchor is None and external_id:
                    if platform:
                        anchor = conn.execute(
                            f"{_SELECT_VIEWER} WHERE {_MATCH_EXTERNAL} ORDER BY id LIMIT 1",  # noqa: S608
                            (platform, external_id, external_id),
                        ).fetchone()
                    else:
                        anchor = conn.execute(
                            f"{_SELECT_VIEWER} WHERE (account_id=? OR open_id=?) AND simulated=0 ORDER BY id LIMIT 1",  # noqa: S608
                            (external_id, external_id),
                        ).fetchone()
                if anchor is None and user_name and not is_placeholder_name(user_name):
                    if platform:
                        anchor = conn.execute(
                            f"{_SELECT_VIEWER} WHERE platform=? AND user_name=? COLLATE NOCASE AND simulated=0"  # noqa: S608
                            " ORDER BY name_seen_ms DESC, id ASC LIMIT 1",
                            (platform, user_name.strip()),
                        ).fetchone()
                    else:
                        anchor = conn.execute(
                            f"{_SELECT_VIEWER} WHERE user_name=? COLLATE NOCASE AND simulated=0"  # noqa: S608
                            " ORDER BY name_seen_ms DESC, id ASC LIMIT 1",
                            (user_name.strip(),),
                        ).fetchone()
                if anchor is None:
                    return None

                anchor_id = int(anchor["id"])
                root_id = (
                    int(anchor["link_candidate_id"])
                    if anchor["link_status"] == "pending" and anchor["link_candidate_id"] is not None
                    else anchor_id
                )
                cluster_rows = conn.execute(
                    f"{_SELECT_VIEWER} WHERE id=? OR id=? OR (link_status='pending' AND link_candidate_id=?)"  # noqa: S608
                    " ORDER BY id ASC",
                    (anchor_id, root_id, root_id),
                ).fetchall()
                if not cluster_rows:
                    return None

                cluster_ids = tuple(int(r["id"]) for r in cluster_rows)
                placeholders = ",".join("?" for _ in cluster_ids)

                # 明细现存的跨场正式场去重数 + 重叠扣除量
                exclude_clause = " AND s.id <> ?" if current_session_id is not None else ""
                base_params: List[Any] = list(cluster_ids)
                if current_session_id is not None:
                    base_params.append(int(current_session_id))

                union_parts = [
                    f"SELECT DISTINCT t.live_session_id AS sid, t.viewer_id AS vid FROM {tbl} t"  # noqa: S608
                    f" JOIN live_sessions s ON s.id = t.live_session_id"
                    f" WHERE t.viewer_id IN ({placeholders}) AND s.kind='live'{extra}{exclude_clause}"
                    for tbl, extra in (
                        ("live_chat", " AND t.sender_role='viewer'"),
                        ("gifts", ""),
                        ("super_chats", ""),
                        ("guards", ""),
                        ("viewer_visits", ""),
                    )
                ]
                pair_rows = conn.execute(
                    f"SELECT DISTINCT sid, vid FROM ({' UNION '.join(union_parts)})",  # noqa: S608
                    base_params * 5,
                ).fetchall()
                distinct_sids = {int(r["sid"]) for r in pair_rows}
                # 同一场里簇内多个 viewer_id 同时发过消息的重叠次数，从各行累加值里扣掉防虚高
                overlap_extra = max(0, len(pair_rows) - len(distinct_sids))

                summed_earlier = 0
                for r in cluster_rows:
                    sc = int(r["sessions_count"] or 0)
                    last_sid = int(r["last_session_id"]) if r["last_session_id"] is not None else None
                    if current_session_id is not None and last_sid == int(current_session_id):
                        sc = max(0, sc - 1)
                    summed_earlier += sc
                earlier_sessions = max(len(distinct_sids), max(0, summed_earlier - overlap_extra))

                # 取簇内本场之前最近一次活跃时刻与累计互动、付费计数
                prev_candidates: List[int] = []
                forget_candidates: List[int] = []
                replied_total = 0
                paid_total = 0
                for r in cluster_rows:
                    replied_total += max(0, int(r["replied_count"] or 0))
                    paid_total += max(0, int(r["paid_count"] or 0))
                    if r["forget_requested_at_ms"] is not None:
                        forget_candidates.append(int(r["forget_requested_at_ms"]))
                    last_sid = int(r["last_session_id"]) if r["last_session_id"] is not None else None
                    if current_session_id is not None and last_sid == int(current_session_id):
                        if r["prev_seen_ms"] is not None:
                            prev_candidates.append(int(r["prev_seen_ms"]))
                    elif int(r["sessions_count"] or 0) > 0 and r["last_active_ms"]:
                        prev_candidates.append(int(r["last_active_ms"]))

                has_guard = (
                    conn.execute(
                        f"SELECT 1 FROM guards WHERE viewer_id IN ({placeholders}) AND simulated=0 LIMIT 1",  # noqa: S608
                        list(cluster_ids),
                    ).fetchone()
                    is not None
                )

                chosen_name = str(anchor["user_name"] or user_name or "")
                chosen_trimmed = chosen_name.strip()
                former_list: List[str] = []
                seen_former: set[str] = set()
                name_rows = conn.execute(
                    f"SELECT user_name FROM viewer_names WHERE viewer_id IN ({placeholders})"  # noqa: S608
                    " ORDER BY last_seen_ms DESC, first_seen_ms DESC",
                    list(cluster_ids),
                ).fetchall()
                for nrow in name_rows:
                    candidate = str(nrow["user_name"] or "").strip()
                    if (
                        not candidate
                        or candidate == chosen_trimmed
                        or is_placeholder_name(candidate)
                        or len(candidate) < _MIN_FORMER_NAME_LEN
                        or candidate in seen_former
                    ):
                        continue
                    seen_former.add(candidate)
                    former_list.append(candidate)
                    if len(former_list) >= _FORMER_NAMES_LIMIT:
                        break

                return ViewerPresenceStats(
                    primary_viewer_id=root_id,
                    cluster_viewer_ids=cluster_ids,
                    user_name=chosen_name,
                    earlier_sessions=earlier_sessions,
                    prev_seen_ms=max(prev_candidates) if prev_candidates else None,
                    forget_requested_at_ms=min(forget_candidates) if forget_candidates else None,
                    replied_count=replied_total,
                    paid_count=paid_total,
                    has_guard=has_guard,
                    former_names=tuple(former_list),
                )

        return await self._run_in_executor(_exec)

    async def approved_viewer_notes(self, *, viewer_ids: Sequence[int], limit: int = 2) -> List[ViewerSelfNote]:
        """场内老观众线索用：读取同人簇内已批准的老观众近况（最近批准的在前；待审与已驳回绝不返回）。"""
        ids = sorted({int(vid) for vid in viewer_ids})
        if not ids or limit <= 0:
            return []

        def _exec() -> List[ViewerSelfNote]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT id, title, decided_at_ms FROM viewer_candidates"
                    f" WHERE viewer_id IN ({placeholders}) AND kind='viewer_self' AND status='approved'"  # noqa: S608
                    " ORDER BY decided_at_ms DESC, id DESC LIMIT ?",
                    (*ids, max(1, int(limit))),
                ).fetchall()
            return [ViewerSelfNote.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    # -------------------- 计数（按观众 ID） --------------------

    async def record_message(
        self,
        *,
        viewer_id: int,
        timestamp_ms: int,
        formal_session_id: Optional[int] = None,
        live_session_id: Optional[int] = None,
        simulated: bool = False,
    ) -> None:
        """观众发言：``message_count`` +1，``interaction_count`` +1；正式场首条弹幕顺带计入来访场次。

        传入 ``formal_session_id``，或传入 ``live_session_id``（非模拟且在 ``live_sessions`` 中为 ``kind='live'``）
        时走 ``_mark_session_visit`` 来访链；同场后续弹幕不重复计次。
        """

        def _exec() -> None:
            with self._manager.transaction() as conn:
                effective_formal_id = formal_session_id
                if effective_formal_id is None and not simulated and live_session_id is not None:
                    row = conn.execute(
                        "SELECT 1 FROM live_sessions WHERE id = ? AND kind = 'live'",
                        (int(live_session_id),),
                    ).fetchone()
                    if row is not None:
                        effective_formal_id = int(live_session_id)
                if effective_formal_id is not None:
                    self._mark_session_visit(
                        conn, viewer_id=viewer_id, timestamp_ms=timestamp_ms, formal_session_id=effective_formal_id
                    )
                conn.execute(
                    "UPDATE viewers SET message_count=message_count+1, interaction_count=interaction_count+1,"
                    " last_active_ms=? WHERE id=?",
                    (timestamp_ms, viewer_id),
                )

        await self._run_in_executor(_exec)

    @staticmethod
    def _mark_session_visit(
        conn: sqlite3.Connection, *, viewer_id: int, timestamp_ms: int, formal_session_id: int
    ) -> None:
        """正式场首笔交往事件的来访链（调用方事务内执行；弹幕/进房/点赞共用）。

        该观众 ``last_session_id`` 不是本场时：把原 ``last_active_ms`` 抄进 ``prev_seen_ms``
        （新观众建档与首笔事件同毫秒时保持 None，避免"上次来访"与本次同刻的假象）、
        ``sessions_count + 1``、``last_session_id`` 记为本场；同场内重复调用零变更。
        注意拆分语义：本语句只管来访链与 ``last_active_ms``，调用方的计数列
        （``message_count`` 等）在自己的 UPDATE 里加，两者同事务先后执行。
        """
        conn.execute(
            "UPDATE viewers SET"
            " prev_seen_ms = CASE"
            "   WHEN last_session_id IS NULL AND sessions_count = 0 AND last_active_ms = ? THEN prev_seen_ms"
            "   WHEN last_session_id IS NULL OR last_session_id <> ? THEN last_active_ms"
            "   ELSE prev_seen_ms"
            " END,"
            " sessions_count = sessions_count + CASE"
            "   WHEN last_session_id IS NULL OR last_session_id <> ? THEN 1 ELSE 0"
            " END,"
            " last_session_id = ?,"
            " last_active_ms = ?"
            " WHERE id = ?",
            (timestamp_ms, formal_session_id, formal_session_id, formal_session_id, timestamp_ms, viewer_id),
        )

    async def record_visit(
        self,
        *,
        viewer_id: int,
        timestamp_ms: int,
        live_session_id: int,
        simulated: bool = False,
    ) -> None:
        """观众进房：``viewer_visits`` 追加一行（每次进房一行，不去重），正式场首笔顺带计入来访场次。

        不去重是定案口径：重连与真实往返的区分下沉到查询层按时间窗合并，写入层不固化
        "几分钟算重连"的假设。非正式场（彩排/模拟）只刷新 ``last_active_ms``，不计来访。
        """

        def _exec() -> None:
            with self._manager.transaction() as conn:
                conn.execute(
                    "INSERT INTO viewer_visits(live_session_id, timestamp_ms, viewer_id, simulated) VALUES (?, ?, ?, ?)",
                    (int(live_session_id), int(timestamp_ms), int(viewer_id), 1 if simulated else 0),
                )
                effective_formal_id = None
                if not simulated:
                    row = conn.execute(
                        "SELECT 1 FROM live_sessions WHERE id = ? AND kind = 'live'",
                        (int(live_session_id),),
                    ).fetchone()
                    if row is not None:
                        effective_formal_id = int(live_session_id)
                if effective_formal_id is not None:
                    self._mark_session_visit(
                        conn, viewer_id=viewer_id, timestamp_ms=timestamp_ms, formal_session_id=effective_formal_id
                    )
                else:
                    conn.execute("UPDATE viewers SET last_active_ms=? WHERE id=?", (int(timestamp_ms), int(viewer_id)))

        await self._run_in_executor(_exec)

    async def record_like(
        self,
        *,
        viewer_id: int,
        like_num: int,
        timestamp_ms: int,
        live_session_id: int,
        simulated: bool = False,
    ) -> None:
        """观众点赞：``viewer_likes`` 追加一行（每次聚合推送一行），``like_count`` 按推送的点赞数累加。

        ``like_num`` 是本次推送携带的点赞次数（B 站按 2 秒聚合推送，官方字段
        ``like_count``）；正式场首笔顺带计入来访场次——点赞与进房同属交往事件，
        只点赞不发言的观众同样有来访痕迹。
        """

        def _exec() -> None:
            with self._manager.transaction() as conn:
                conn.execute(
                    "INSERT INTO viewer_likes(live_session_id, timestamp_ms, viewer_id, like_num, simulated)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        int(live_session_id),
                        int(timestamp_ms),
                        int(viewer_id),
                        max(0, int(like_num)),
                        1 if simulated else 0,
                    ),
                )
                effective_formal_id = None
                if not simulated:
                    row = conn.execute(
                        "SELECT 1 FROM live_sessions WHERE id = ? AND kind = 'live'",
                        (int(live_session_id),),
                    ).fetchone()
                    if row is not None:
                        effective_formal_id = int(live_session_id)
                if effective_formal_id is not None:
                    self._mark_session_visit(
                        conn, viewer_id=viewer_id, timestamp_ms=timestamp_ms, formal_session_id=effective_formal_id
                    )
                conn.execute(
                    "UPDATE viewers SET like_count=like_count+?, last_active_ms=? WHERE id=?",
                    (max(0, int(like_num)), int(timestamp_ms), int(viewer_id)),
                )

        await self._run_in_executor(_exec)

    async def count_session_visitors(self, *, live_session_ids: List[int]) -> Dict[int, int]:
        """逐场到场人数：进房明细的去重观众数（复盘记分板"到场 X 人"数据源）。

        口径 = ``viewer_visits`` 在该场 ``COUNT(DISTINCT viewer_id)``（非模拟、观众 ID 非空）；
        同场多次进房按人合并，"来过几场"的反向口径见 ``resolve_presence_stats``。
        没有进房明细的场次不出现在返回里。
        """
        if not live_session_ids:
            return {}

        def _exec() -> Dict[int, int]:
            placeholders = ",".join("?" for _ in live_session_ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id AS sid, COUNT(DISTINCT viewer_id) AS n FROM viewer_visits"
                    f" WHERE live_session_id IN ({placeholders}) AND simulated=0 AND viewer_id IS NOT NULL"  # noqa: S608 占位符由代码生成
                    " GROUP BY live_session_id",
                    [int(sid) for sid in live_session_ids],
                ).fetchall()
            return {int(row["sid"]): int(row["n"]) for row in rows}

        return await self._run_in_executor(_exec)

    async def sum_session_likes(self, *, live_session_ids: List[int]) -> Dict[int, int]:
        """逐场点赞总次数：点赞明细按场累加推送携带的点赞数（计分板"点赞"数据源）。

        口径 = ``viewer_likes`` 在该场 ``SUM(like_num)``（非模拟）；明细行
        本身就是约 2 秒聚合推送的次数，直接求和即总次数。没有点赞明细的
        场次不出现在返回里（缺席口径同 ``count_session_visitors``）。
        """
        if not live_session_ids:
            return {}

        def _exec() -> Dict[int, int]:
            placeholders = ",".join("?" for _ in live_session_ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id AS sid, SUM(like_num) AS total FROM viewer_likes"
                    f" WHERE live_session_id IN ({placeholders}) AND simulated=0"  # noqa: S608 占位符由代码生成
                    " GROUP BY live_session_id",
                    [int(sid) for sid in live_session_ids],
                ).fetchall()
            return {int(row["sid"]): int(row["total"] or 0) for row in rows}

        return await self._run_in_executor(_exec)

    async def record_gift(self, *, viewer_id: int, timestamp_ms: int) -> None:
        """观众送礼：``gift_count`` +1，``interaction_count`` +1（付费金额另走 ``record_paid``）。"""
        await self._bump(viewer_id, timestamp_ms, "gift_count=gift_count+1, interaction_count=interaction_count+1")

    async def record_paid(self, *, viewer_id: int, amount: int, timestamp_ms: int) -> None:
        """观众付费：``paid_count`` +1，``paid_amount`` +amount（金瓜子）。

        付费即互动，但只在这是该观众的第一笔互动时记 1：礼物的互动已由
        ``record_gift`` 记过，避免一次事件计两次。
        """
        await self._bump(
            viewer_id,
            timestamp_ms,
            "paid_count=paid_count+1, paid_amount=paid_amount+?,"
            " interaction_count=interaction_count+(CASE WHEN interaction_count=0 THEN 1 ELSE 0 END)",
            (int(amount),),
        )

    async def record_replied(self, *, viewer_id: int, timestamp_ms: int) -> None:
        """主播回复了该观众：``replied_count`` +1，``interaction_count`` +1。"""
        await self._bump(
            viewer_id, timestamp_ms, "replied_count=replied_count+1, interaction_count=interaction_count+1"
        )

    async def _bump(self, viewer_id: int, timestamp_ms: int, set_sql: str, params: Tuple[Any, ...] = ()) -> None:
        """按观众 ID 累加计数并刷新最近活跃时刻（``set_sql`` 只来自本类常量）。"""

        def _exec() -> None:
            with self._manager.transaction() as conn:
                conn.execute(
                    f"UPDATE viewers SET {set_sql}, last_active_ms=? WHERE id=?",  # noqa: S608 常量片段
                    (*params, timestamp_ms, viewer_id),
                )

        await self._run_in_executor(_exec)

    async def find_by_name(self, *, platform: str, user_name: str) -> Optional[ViewerNameMatch]:
        """按昵称找人：先比当前昵称（最近活跃优先），没有再比曾用名（最近用过的优先）。

        画像查询的"昵称找人"路径：画像表不存昵称（昵称随改名漂移，权威在
        viewers），注入/工具查询时经本方法实时解析。主播口中的"那个叫甲的"
        可能指已经改名的老观众，所以曾用名也要能找到。
        """

        def _exec() -> Optional[ViewerNameMatch]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT id, user_name FROM viewers WHERE platform=? AND user_name=?"
                    " ORDER BY last_active_ms DESC LIMIT 1",
                    (platform, user_name),
                ).fetchone()
                if row is not None:
                    return ViewerNameMatch(int(row["id"]), str(row["user_name"]), False)
                row = conn.execute(
                    "SELECT v.id AS id, v.user_name AS user_name FROM viewer_names n JOIN viewers v ON v.id = n.viewer_id"
                    " WHERE v.platform=? AND n.user_name=? ORDER BY n.last_seen_ms DESC LIMIT 1",
                    (platform, user_name),
                ).fetchone()
                return ViewerNameMatch(int(row["id"]), str(row["user_name"]), True) if row else None

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_mark_viewer_forget_requested(conn: sqlite3.Connection, *, viewer_id: int, at_ms: int) -> int:
    """观众发"忘了我"时在观众行记下宽限删除时刻；已有时刻不覆盖，返回受影响行数。"""
    cur = conn.execute(
        "UPDATE viewers SET forget_requested_at_ms = COALESCE(forget_requested_at_ms, ?) WHERE id = ?",
        (at_ms, viewer_id),
    )
    return int(cur.rowcount or 0)


def scrub_clear_viewer_forget_requested(conn: sqlite3.Connection, *, viewer_id: int) -> int:
    """撤回遗忘请求时清掉观众行上的宽限删除时刻，返回受影响行数。"""
    cur = conn.execute("UPDATE viewers SET forget_requested_at_ms = NULL WHERE id = ?", (viewer_id,))
    return int(cur.rowcount or 0)


def scrub_clear_viewer_forget_requested_by_external(conn: sqlite3.Connection, *, id_kind: str, external_id: str) -> int:
    """按外部 ID 种类（account/open）清宽限删除时刻，返回受影响行数；列名取自封闭集合。"""
    col = "account_id" if id_kind == "account" else "open_id"
    cur = conn.execute(
        f"UPDATE viewers SET forget_requested_at_ms = NULL WHERE {col} = ?",  # noqa: S608 常量列名
        (external_id,),
    )
    return int(cur.rowcount or 0)


def scrub_confirm_viewer_links(conn: sqlite3.Connection, *, viewer_ids: Sequence[int]) -> int:
    """被删观众曾被提议关联的观众行改为已确认（去掉指向已删 ID 的待确认关联），返回受影响行数。"""
    if not viewer_ids:
        return 0
    placeholders = ",".join("?" for _ in viewer_ids)
    cur = conn.execute(
        f"UPDATE viewers SET link_status = 'confirmed', link_candidate_id = NULL"  # noqa: S608 占位符由代码生成
        f" WHERE link_candidate_id IN ({placeholders})",
        list(viewer_ids),
    )
    return int(cur.rowcount or 0)


def scrub_delete_viewer_names(conn: sqlite3.Connection, *, viewer_ids: Sequence[int]) -> int:
    """删除这些观众的曾用名记录，返回删除行数。"""
    if not viewer_ids:
        return 0
    placeholders = ",".join("?" for _ in viewer_ids)
    cur = conn.execute(f"DELETE FROM viewer_names WHERE viewer_id IN ({placeholders})", list(viewer_ids))  # noqa: S608 占位符由代码生成
    return int(cur.rowcount or 0)


def scrub_delete_viewer_engagement(conn: sqlite3.Connection, *, viewer_ids: Sequence[int]) -> int:
    """删除这些观众的进房与点赞明细行，返回删除行数合计。

    交往明细的全部价值都在 ``viewer_id``（交往记忆本体），不像付费明细那样
    清身份后还留金额可统计——删观众时随行一起删，不留无主行。
    """
    if not viewer_ids:
        return 0
    placeholders = ",".join("?" for _ in viewer_ids)
    cur = conn.execute(f"DELETE FROM viewer_visits WHERE viewer_id IN ({placeholders})", list(viewer_ids))  # noqa: S608 占位符由代码生成
    cur2 = conn.execute(f"DELETE FROM viewer_likes WHERE viewer_id IN ({placeholders})", list(viewer_ids))  # noqa: S608 占位符由代码生成
    return int(cur.rowcount or 0) + int(cur2.rowcount or 0)


def scrub_delete_viewers(conn: sqlite3.Connection, *, viewer_ids: Sequence[int]) -> int:
    """删除观众行（本人与模拟回放副本），返回删除行数。"""
    if not viewer_ids:
        return 0
    placeholders = ",".join("?" for _ in viewer_ids)
    cur = conn.execute(f"DELETE FROM viewers WHERE id IN ({placeholders})", list(viewer_ids))  # noqa: S608 占位符由代码生成
    return int(cur.rowcount or 0)


# -------------------- 解析用的同步小步骤（在调用方事务内执行） --------------------


def _find_by_id(
    conn: sqlite3.Connection, platform: str, id_kind: IdKind, external_id: str, open_app_id: str
) -> Optional[int]:
    """同平台按同种 ID 找观众。

    开放平台 ID 优先找同一应用发的；存量迁移来的行不知道应用（应用 ID 为空），
    也算命中，并就地补上当前应用。
    """
    if id_kind == "account":
        row = conn.execute(
            "SELECT id FROM viewers WHERE platform=? AND account_id=?", (platform, external_id)
        ).fetchone()
        return int(row["id"]) if row else None
    row = conn.execute(
        "SELECT id, open_app_id FROM viewers WHERE platform=? AND open_id=? AND (open_app_id=? OR open_app_id='')"
        " ORDER BY (open_app_id=?) DESC LIMIT 1",
        (platform, external_id, open_app_id, open_app_id),
    ).fetchone()
    if row is None:
        return None
    if not row["open_app_id"] and open_app_id:
        conn.execute("UPDATE viewers SET open_app_id=? WHERE id=?", (open_app_id, int(row["id"])))
    return int(row["id"])


def _name_candidates(
    conn: sqlite3.Connection,
    platform: str,
    id_kind: IdKind,
    open_app_id: str,
    user_name: str,
    simulated: bool,
) -> List[Any]:
    """同平台、同真假、当前昵称相同、且对应 ID 列"空着"的老观众。

    账号 ID：候选的 ``account_id`` 为空。开放平台 ID：候选的 ``open_id`` 为空，
    或它的 ``open_id`` 来自另一个已知应用（换了开放平台应用）；应用不明的存量
    ``open_id`` 无法判断是不是同一个应用，按"已有另一个值"处理。

    返回行是调用方事务里的原始查询行（仅本模块解析流程内部消费，
    不出仓储边界），类型标注用 Any 承接。
    """
    rows = conn.execute(
        "SELECT id, name_seen_ms, account_id, open_id, open_app_id FROM viewers"
        " WHERE platform=? AND simulated=? AND user_name=?",
        (platform, 1 if simulated else 0, user_name),
    ).fetchall()
    if id_kind == "account":
        return [r for r in rows if r["account_id"] is None]
    return [r for r in rows if r["open_id"] is None or (r["open_app_id"] and r["open_app_id"] != open_app_id)]


def _attach_id(conn: sqlite3.Connection, viewer_id: int, id_kind: IdKind, external_id: str, open_app_id: str) -> None:
    """把新 ID 记到观众身上；换开放平台应用时覆盖旧的 open_id 与应用 ID。"""
    if id_kind == "account":
        conn.execute("UPDATE viewers SET account_id=? WHERE id=?", (external_id, viewer_id))
    else:
        conn.execute("UPDATE viewers SET open_id=?, open_app_id=? WHERE id=?", (external_id, open_app_id, viewer_id))


def _record_name(conn: sqlite3.Connection, viewer_id: int, user_name: str, timestamp_ms: int) -> None:
    """昵称记录：首次出现建行，改回用过的旧名沿用原行并推后最晚出现时刻。"""
    conn.execute(
        "INSERT INTO viewer_names(viewer_id, user_name, first_seen_ms, last_seen_ms) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(viewer_id, user_name) DO UPDATE SET last_seen_ms=MAX(last_seen_ms, excluded.last_seen_ms)",
        (viewer_id, user_name, timestamp_ms, timestamp_ms),
    )


def _touch_name(conn: sqlite3.Connection, viewer_id: int, user_name: str, timestamp_ms: int) -> None:
    """按 ID 认出观众后更新昵称。

    昵称没变只刷新 ``name_seen_ms``；变了就改名：旧昵称在昵称记录里的最晚出现
    时刻定为改名前的 ``name_seen_ms``，再记下新昵称。占位昵称不覆盖已知昵称。
    """
    if is_placeholder_name(user_name):
        return
    row = conn.execute("SELECT user_name, name_seen_ms FROM viewers WHERE id=?", (viewer_id,)).fetchone()
    if row is None:
        return
    if row["user_name"] == user_name:
        conn.execute("UPDATE viewers SET name_seen_ms=MAX(name_seen_ms, ?) WHERE id=?", (timestamp_ms, viewer_id))
        return
    conn.execute(
        "UPDATE viewer_names SET last_seen_ms=MAX(last_seen_ms, ?) WHERE viewer_id=? AND user_name=?",
        (int(row["name_seen_ms"]), viewer_id, row["user_name"]),
    )
    _record_name(conn, viewer_id, user_name, timestamp_ms)
    conn.execute("UPDATE viewers SET user_name=?, name_seen_ms=? WHERE id=?", (user_name, timestamp_ms, viewer_id))


def _insert_viewer(
    conn: sqlite3.Connection,
    *,
    platform: str,
    id_kind: IdKind,
    external_id: str,
    open_app_id: str,
    user_name: str,
    timestamp_ms: int,
    simulated: bool,
    candidate_id: Optional[int],
    avatar_url: str = "",
) -> int:
    """新建观众（计数全 0），有并入建议时标为待确认；返回内部观众 ID。"""
    cur = conn.execute(
        "INSERT INTO viewers(platform, account_id, open_id, open_app_id, user_name, name_seen_ms, avatar_url,"
        " simulated, link_status, link_candidate_id, last_active_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            platform,
            external_id if id_kind == "account" else None,
            external_id if id_kind == "open" else None,
            open_app_id if id_kind == "open" else None,
            user_name,
            timestamp_ms,
            avatar_url,
            1 if simulated else 0,
            "pending" if candidate_id is not None else "confirmed",
            candidate_id,
            timestamp_ms,
        ),
    )
    viewer_id = int(cur.lastrowid or 0)
    if not is_placeholder_name(user_name):
        _record_name(conn, viewer_id, user_name, timestamp_ms)
    return viewer_id


def _refresh_avatar(conn: sqlite3.Connection, viewer_id: int, avatar_url: str) -> None:
    """认出观众后刷新头像 URL：消息带非空值且与现值不同才写（换头像自动跟随）。"""
    if not avatar_url:
        return
    conn.execute("UPDATE viewers SET avatar_url=? WHERE id=? AND avatar_url<>?", (avatar_url, viewer_id, avatar_url))


__all__ = [
    "FamiliarityTier",
    "ViewerNameMatch",
    "ViewerPresenceStats",
    "ViewerRepo",
    "ViewerResolution",
    "is_placeholder_name",
]
