"""LLMRepo —— LLM 调用记录仓储（llm_usage + llm_requests）。

- ``llm_usage``：每次 LLM 调用的 token/费用记录（observation 写入）。
- ``llm_requests``：请求历史（observation 写入）。usage 拆平为列以便 SQL
  聚合（statistics/费用汇总）；正文大字段出库到诊断文件，库行只存统计与
  摘要（``response_content`` 为活跃写入的正文存档）。dashboard 历史页按
  时间倒序分页查询。
- 两表经 ``request_id`` 连接；``insert_llm_call`` 把两表写入放进同一事务，
  供调用方把"聚合用量 + 请求明细"两处各记一份并保持原子。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from src.modules.storage.repos._base import BaseRepo
from src.modules.utils.time_utils import now_ms


@dataclass
class LLMUsageInsert:
    """``llm_usage`` 单行插入载荷（时间戳 None 表示入库时取当前毫秒）。"""

    model_name: str
    provider_name: str
    request_type: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0
    cost: float = 0.0
    duration_ms: int = 0
    profile_name: Optional[str] = None
    assign_name: Optional[str] = None
    live_session_id: Optional[int] = None
    request_id: Optional[str] = None
    timestamp_ms: Optional[int] = None


@dataclass
class LLMRequestInsert:
    """``llm_requests`` 单行插入载荷。

    ``profile_name`` 替换历史 ``client_type``：该列实际承载的是 LLM 用途
    profile 名，与 ``LLMProviderConfig.client_type``（客户端实现标识）概念
    不同。旧值域 ``llm/llm_fast/llm_summary/vlm`` 原样保留以备历史查询
    （不映射），新行一律为 profile 闭集合成员。
    """

    request_id: str
    timestamp_ms: int
    profile_name: str = ""
    model_name: str = ""
    response_content: Optional[str] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0
    cost: float = 0.0
    success: bool = True
    error: Optional[str] = None
    latency_ms: int = 0
    # 列表页 Prompt 预览摘要（写侧从正文最后一条有正文的消息截取；正文出库后
    # 新行唯一预览来源）
    preview_text: str = ""
    # 注入截图计数（写侧从消息图像片段统计；正文出库后列表徽标唯一来源）
    image_count: int = 0
    # 归属直播场次主键（与 llm_usage 同口径：调用完成时刻的活跃场次；
    # None = 场间消耗）
    live_session_id: Optional[int] = None


class LLMRepo(BaseRepo):
    """llm_usage / llm_requests 两张表的读写。"""

    @staticmethod
    def _usage_row_params(row: LLMUsageInsert) -> tuple:
        """组装 llm_usage 插入参数（时间戳在入库时刻解析）。"""
        ts = row.timestamp_ms if row.timestamp_ms is not None else now_ms()
        return (
            row.live_session_id,
            row.model_name,
            row.assign_name,
            row.profile_name,
            row.provider_name,
            row.request_type,
            row.prompt_tokens,
            row.completion_tokens,
            row.total_tokens,
            row.cache_hit_tokens,
            row.cache_miss_tokens,
            row.reasoning_tokens,
            row.cost,
            row.duration_ms,
            ts,
            row.request_id,
        )

    @staticmethod
    def _usage_insert_sql() -> str:
        return (
            "INSERT INTO llm_usage ("
            "live_session_id, model_name, assign_name, profile_name, provider_name,"
            " request_type, prompt_tokens, completion_tokens, total_tokens,"
            " cache_hit_tokens, cache_miss_tokens, reasoning_tokens, cost, duration_ms,"
            " timestamp_ms, request_id"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )

    @staticmethod
    def _request_row_params(row: LLMRequestInsert) -> tuple:
        """组装 llm_requests 插入参数。"""
        return (
            row.request_id,
            row.timestamp_ms,
            row.profile_name,
            row.model_name,
            row.response_content,
            row.prompt_tokens,
            row.completion_tokens,
            row.total_tokens,
            row.cache_hit_tokens,
            row.cache_miss_tokens,
            row.reasoning_tokens,
            row.cost,
            1 if row.success else 0,
            row.error,
            row.latency_ms,
            row.preview_text,
            row.image_count,
            row.live_session_id,
        )

    @staticmethod
    def _request_insert_sql() -> str:
        return (
            "INSERT OR IGNORE INTO llm_requests ("
            "request_id, timestamp_ms, profile_name, model_name, response_content,"
            " prompt_tokens, completion_tokens, total_tokens,"
            " cache_hit_tokens, cache_miss_tokens, reasoning_tokens, cost, success, error,"
            " latency_ms, preview_text, image_count, live_session_id"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )

    async def insert_llm_usage_row(self, row: LLMUsageInsert) -> int:
        """按插入载荷写一条 ``llm_usage``，返回 lastrowid（dataclass 直插面）。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(self._usage_insert_sql(), self._usage_row_params(row))
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def insert_llm_usage(self, **kwargs: Any) -> int:
        """插入一条 ``llm_usage`` 调用记录，返回 lastrowid。"""
        return await self.insert_llm_usage_row(LLMUsageInsert(**kwargs))

    async def insert_llm_request(
        self,
        *,
        request_id: str,
        timestamp_ms: int,
        profile_name: str = "",
        model_name: str = "",
        response_content: Optional[str] = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        reasoning_tokens: int = 0,
        cost: float = 0.0,
        success: bool = True,
        error: Optional[str] = None,
        latency_ms: int = 0,
        preview_text: str = "",
        image_count: int = 0,
        live_session_id: Optional[int] = None,
    ) -> bool:
        """插入一条请求历史行；``request_id`` 冲突时忽略（幂等）。

        Returns:
            True 实际插入；False 已存在被忽略。
        """
        row = LLMRequestInsert(
            request_id=request_id,
            timestamp_ms=timestamp_ms,
            profile_name=profile_name,
            model_name=model_name,
            response_content=response_content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cache_hit_tokens=cache_hit_tokens,
            cache_miss_tokens=cache_miss_tokens,
            reasoning_tokens=reasoning_tokens,
            cost=cost,
            success=success,
            error=error,
            latency_ms=latency_ms,
            preview_text=preview_text,
            image_count=image_count,
            live_session_id=live_session_id,
        )

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(self._request_insert_sql(), self._request_row_params(row))
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def insert_llm_call(
        self,
        *,
        usage: LLMUsageInsert,
        request: LLMRequestInsert,
    ) -> int:
        """同事务写入 ``llm_usage`` 与 ``llm_requests`` 两行，返回 usage 行 rowid。

        连接键由调用方保证：两载荷填同一个 ``request_id`` 时聚合记录与请求
        明细可 join。第二步失败（如约束/触发器报错）整体回滚，两表均无新行。
        """

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(self._usage_insert_sql(), self._usage_row_params(usage))
                usage_rowid = int(cur.lastrowid or 0)
                conn.execute(self._request_insert_sql(), self._request_row_params(request))
                return usage_rowid

        return await self._run_in_executor(_exec)

    @staticmethod
    def _llm_request_where(
        *,
        profile_name: Optional[str],
        model_name: Optional[str],
        start_time: Optional[int],
        end_time: Optional[int],
        success_only: Optional[bool],
        latency_gt_ms: Optional[int] = None,
        live_session_id: Optional[int] = None,
    ) -> "tuple[str, List[Any]]":
        """组装 llm_requests 查询的 WHERE 子句（子句全部为代码内常量）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if profile_name:
            clauses.append("profile_name = ?")
            params.append(profile_name)
        if model_name:
            clauses.append("model_name = ?")
            params.append(model_name)
        if start_time is not None:
            clauses.append("timestamp_ms >= ?")
            params.append(start_time)
        if end_time is not None:
            clauses.append("timestamp_ms <= ?")
            params.append(end_time)
        if success_only is not None:
            clauses.append("success = ?")
            params.append(1 if success_only else 0)
        if latency_gt_ms is not None:
            clauses.append("latency_ms > ?")
            params.append(latency_gt_ms)
        if live_session_id is not None:
            clauses.append("live_session_id = ?")
            params.append(int(live_session_id))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    async def query_llm_requests(
        self,
        *,
        profile_name: Optional[str] = None,
        model_name: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        success_only: Optional[bool] = None,
        latency_gt_ms: Optional[int] = None,
        live_session_id: Optional[int] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        """按条件分页查询请求历史（时间倒序），返回 ``{"total", "rows"}``（原始 dict 行）。"""
        where, params = self._llm_request_where(
            profile_name=profile_name,
            model_name=model_name,
            start_time=start_time,
            end_time=end_time,
            success_only=success_only,
            latency_gt_ms=latency_gt_ms,
            live_session_id=live_session_id,
        )

        def _exec() -> Dict[str, Any]:
            with self._manager.transaction() as conn:
                total = int(
                    conn.execute(f"SELECT COUNT(*) AS n FROM llm_requests{where}", tuple(params)).fetchone()["n"]  # noqa: S608 子句为代码内常量
                )
                offset = max(0, (page - 1) * page_size)
                rows = conn.execute(
                    f"SELECT * FROM llm_requests{where} ORDER BY timestamp_ms DESC LIMIT ? OFFSET ?",  # noqa: S608 子句为代码内常量
                    (*params, page_size, offset),
                ).fetchall()
                return {"total": total, "rows": [dict(row) for row in rows]}

        return await self._run_in_executor(_exec)

    async def get_llm_request_by_id(self, request_id: str) -> Optional[Dict[str, Any]]:
        """按 request_id 取单条请求历史，未命中返回 None。"""
        rows = await self._execute("SELECT * FROM llm_requests WHERE request_id = ?", (request_id,))
        return dict(rows[0]) if rows else None

    async def get_llm_request_stats(self, request_ids: List[str]) -> List[Dict[str, Any]]:
        """按 id 批量取请求统计列（不含正文）。

        只读观察者统计胶囊合批懒取专用：只回统计列，避免逐卡取详情时回传整段
        请求正文。未命中的 id 不在结果中。
        """

        def _exec() -> List[Dict[str, Any]]:
            placeholders = ",".join("?" for _ in request_ids)
            with self._manager.transaction() as conn:
                cursor = conn.execute(
                    "SELECT request_id, model_name, prompt_tokens, completion_tokens,"
                    " cache_hit_tokens, cache_miss_tokens, image_count"
                    f" FROM llm_requests WHERE request_id IN ({placeholders})",
                    list(request_ids),
                )
                return [dict(row) for row in cursor.fetchall()]

        return await self._run_in_executor(_exec)

    async def delete_llm_requests_before(self, *, before_date: Optional[str] = None) -> int:
        """删除请求历史；``before_date``（本地日 YYYY-MM-DD）为 None 时清空全部，返回删除行数。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                if before_date is None:
                    cur = conn.execute("DELETE FROM llm_requests")
                else:
                    cutoff_ms = int(datetime.strptime(before_date, "%Y-%m-%d").timestamp() * 1000)
                    cur = conn.execute("DELETE FROM llm_requests WHERE timestamp_ms < ?", (cutoff_ms,))
                return int(cur.rowcount or 0)

        return await self._run_in_executor(_exec)

    async def llm_request_available_dates(self) -> List[str]:
        """列出有请求历史记录的本地日期（降序）。"""
        rows = await self._execute(
            "SELECT DISTINCT date(timestamp_ms / 1000, 'unixepoch', 'localtime') AS d FROM llm_requests ORDER BY d DESC"
        )
        return [str(row["d"]) for row in rows if row["d"] is not None]

    async def llm_request_models(self) -> List[str]:
        """列出请求历史中出现过的模型名（去重升序；空名不返回）。"""
        rows = await self._execute(
            "SELECT DISTINCT model_name FROM llm_requests WHERE model_name != '' ORDER BY model_name"
        )
        return [str(row["model_name"]) for row in rows]

    async def llm_request_profiles(self) -> List[str]:
        """列出请求历史中出现过的用途名（去重升序；空名不返回）。

        取历史里实际出现过的名字，不取当前封闭集合：封闭集合只管现行配置，
        早期记录里的旧用途名（如 llm / llm_fast）同样得能被筛到。
        """
        rows = await self._execute(
            "SELECT DISTINCT profile_name FROM llm_requests WHERE profile_name != '' ORDER BY profile_name"
        )
        return [str(row["profile_name"]) for row in rows]

    async def llm_request_statistics(
        self,
        *,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        live_session_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """聚合请求历史统计：总体指标 + 按模型 + 按 profile_name（一次方法三次查询）。"""
        where, params = self._llm_request_where(
            profile_name=None,
            model_name=None,
            start_time=start_time,
            end_time=end_time,
            success_only=None,
            live_session_id=live_session_id,
        )

        def _exec() -> Dict[str, Any]:
            with self._manager.transaction() as conn:
                overall = conn.execute(
                    "SELECT COUNT(*) AS total,"
                    " COALESCE(SUM(success), 0) AS success_count,"
                    " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                    " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,"
                    " COALESCE(SUM(cost), 0) AS total_cost,"
                    " COALESCE(AVG(latency_ms), 0) AS avg_latency,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens"
                    f" FROM llm_requests{where}",  # noqa: S608 子句为代码内常量
                    tuple(params),
                ).fetchone()
                model_rows = conn.execute(
                    "SELECT model_name, COUNT(*) AS count,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COALESCE(SUM(cost), 0) AS total_cost,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens"
                    f" FROM llm_requests{where} GROUP BY model_name",  # noqa: S608 子句为代码内常量
                    tuple(params),
                ).fetchall()
                client_rows = conn.execute(
                    f"SELECT profile_name, COUNT(*) AS count FROM llm_requests{where} GROUP BY profile_name",  # noqa: S608 子句为代码内常量
                    tuple(params),
                ).fetchall()
                return {
                    "overall": dict(overall) if overall else {},
                    "by_model": [dict(row) for row in model_rows],
                    "by_client": [dict(row) for row in client_rows],
                }

        return await self._run_in_executor(_exec)

    async def review_window_stats(
        self,
        *,
        windows: List[tuple],
        slow_thresholds: Optional[Dict[str, int]] = None,
    ) -> tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """场次复盘窗口聚合：总体 / 按 profile / 输入 token 序列（一次方法三查询）。

        ``windows`` 为 (start_ms, end_ms) 列表，多窗口 OR 合并（多选合并视图
        把场间空窗排除在统计外）。``slow_thresholds`` 为 profile → 慢调用阈值
        （毫秒，与运行期慢调用告警同源），未配置的 profile 用 15s 兜底缺省。
        返回 ``(overall, by_profile, series)``：series 为单笔输入 tokens 图时间序列行
        （timestamp_ms / profile_name / prompt_tokens，另带窗口归属场次），
        按时间升序；窗口归属按行时间落在哪个窗口判定（窗口互斥由场次边界保证）。
        """

        clauses = ["(timestamp_ms >= ? AND timestamp_ms <= ?)"] * len(windows)
        params: List[Any] = []
        for start, end in windows:
            params.extend([int(start), int(end)])
        where = f" WHERE ({' OR '.join(clauses)})" if clauses else ""
        thresholds = slow_thresholds or {}

        def _exec() -> tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
            with self._manager.transaction() as conn:
                overall = conn.execute(
                    "SELECT COUNT(*) AS calls,"
                    " COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) AS failed_calls,"
                    " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                    " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
                    " COALESCE(SUM(cost), 0) AS cost,"
                    " COALESCE(MAX(prompt_tokens), 0) AS max_prompt_tokens"
                    f" FROM llm_requests{where}",  # noqa: S608 子句为代码内常量
                    tuple(params),
                ).fetchone()
                profile_rows = conn.execute(
                    "SELECT profile_name, COUNT(*) AS calls,"
                    " COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) AS failed_calls,"
                    " COALESCE(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0) AS ok_calls,"
                    " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                    " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
                    " COALESCE(SUM(cost), 0) AS cost,"
                    " COALESCE(MAX(prompt_tokens), 0) AS max_prompt_tokens"
                    f" FROM llm_requests{where} GROUP BY profile_name ORDER BY calls DESC",  # noqa: S608 子句为代码内常量
                    tuple(params),
                ).fetchall()
                series_rows = conn.execute(
                    f"SELECT timestamp_ms, profile_name, prompt_tokens FROM llm_requests{where} ORDER BY timestamp_ms",  # noqa: S608 子句为代码内常量
                    tuple(params),
                ).fetchall()

                # 慢调用按 profile 阈值在 Python 侧判（SQL CASE 逐 profile 阈值不可参数化）
                slow_overall = 0
                slow_by_profile: Dict[str, int] = {}
                for row in profile_rows:
                    profile = str(row["profile_name"] or "")
                    threshold = int(thresholds.get(profile, 15_000))
                    slow = int(
                        conn.execute(
                            f"SELECT COUNT(*) AS n FROM llm_requests{where} AND profile_name = ? AND latency_ms > ?",  # noqa: S608 子句为代码内常量
                            (*params, profile, threshold),
                        ).fetchone()["n"]
                    )
                    slow_by_profile[profile] = slow
                    slow_overall += slow

                # 输入 token 序列行补窗口归属（场边界互斥，逐行判所属窗口即可）
                enriched_series = []
                for row in series_rows:
                    ts = int(row["timestamp_ms"])
                    session_id = 0
                    for idx, (start, end) in enumerate(windows):
                        if start <= ts <= end:
                            session_id = idx
                            break
                    enriched_series.append(
                        {
                            "timestamp_ms": ts,
                            "profile_name": str(row["profile_name"] or ""),
                            "prompt_tokens": int(row["prompt_tokens"] or 0),
                            "session_id": session_id,
                        }
                    )

                overall_dict = dict(overall) if overall else {}
                overall_dict["slow_calls"] = slow_overall
                profile_list = []
                for row in profile_rows:
                    item = dict(row)
                    item["slow_calls"] = slow_by_profile.get(str(item.get("profile_name") or ""), 0)
                    profile_list.append(item)
                return overall_dict, profile_list, enriched_series

        return await self._run_in_executor(_exec)

    async def summarize_usage_by_session(self, *, live_session_id: int) -> Dict[str, Any]:
        """按场次聚合 ``llm_usage`` 的请求次数与花费（单场记录页用）。"""

        def _exec() -> Dict[str, Any]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS calls, COALESCE(SUM(cost), 0) AS cost FROM llm_usage WHERE live_session_id=?",
                    (int(live_session_id),),
                ).fetchone()
            return {
                "calls": int(row["calls"]) if row else 0,
                "cost": float(row["cost"]) if row else 0.0,
            }

        return await self._run_in_executor(_exec)

    async def summarize_usage_cost_by_sessions(self, *, live_session_ids: List[int]) -> Dict[int, float]:
        """逐场聚合 ``llm_usage`` 花费（``summarize_usage_by_session`` 的多场批量面，场次列表页回填用）。

        口径与单场版一致（花费为按 model.toml 所配单价折算的估算值求和）；
        请求里的每个场次都在返回里，无 usage 行的场次为 0.0。调用方
        （页大小量级）一次 GROUP BY 取全，不逐场查询。
        """
        if not live_session_ids:
            return {}
        ids = [int(sid) for sid in live_session_ids]

        def _exec() -> Dict[int, float]:
            placeholders = ",".join("?" for _ in ids)
            result = {sid: 0.0 for sid in ids}
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id AS sid, COALESCE(SUM(cost), 0) AS cost FROM llm_usage"
                    f" WHERE live_session_id IN ({placeholders}) GROUP BY live_session_id",  # noqa: S608 占位符由代码生成
                    ids,
                ).fetchall()
            for row in rows:
                result[int(row["sid"])] = float(row["cost"])
            return result

        return await self._run_in_executor(_exec)

    async def summarize_usage_tokens_by_sessions(self, *, live_session_ids: List[int]) -> Dict[int, int]:
        """逐场聚合 ``llm_usage`` token 用量合计（场次列表页回填用）。

        口径为 ``llm_usage.total_tokens`` 按场求和（输入+输出）；请求里的
        每个场次都在返回里，无 usage 行的场次为 0。调用方（页大小量级）
        一次 GROUP BY 取全，不逐场查询。
        """
        if not live_session_ids:
            return {}
        ids = [int(sid) for sid in live_session_ids]

        def _exec() -> Dict[int, int]:
            placeholders = ",".join("?" for _ in ids)
            result = {sid: 0 for sid in ids}
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id AS sid, COALESCE(SUM(total_tokens), 0) AS tokens FROM llm_usage"
                    f" WHERE live_session_id IN ({placeholders}) GROUP BY live_session_id",  # noqa: S608 占位符由代码生成
                    ids,
                ).fetchall()
            for row in rows:
                result[int(row["sid"])] = int(row["tokens"])
            return result

        return await self._run_in_executor(_exec)

    async def review_session_stats(
        self,
        *,
        live_session_ids: List[int],
        slow_thresholds: Optional[Dict[str, int]] = None,
    ) -> Dict[int, Dict[str, Any]]:
        """逐场头行 LLM 指标（复盘对照分节用，多场一次查询，不做跨场合并）。

        每场一个 dict：calls / failed_calls / cost / cache_hit_tokens /
        cache_miss_tokens / slow_calls（慢调用按 profile 阈值 Python 侧判，
        口径与 :meth:`review_window_stats` 一致）。与窗口切片不同，本方法按
        ``live_session_id`` 归属行——无归属场次列的旧行不计入任何一场。
        """
        ids = [int(sid) for sid in live_session_ids]
        if not ids:
            return {}
        thresholds = slow_thresholds or {}

        def _exec() -> Dict[int, Dict[str, Any]]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT live_session_id, COUNT(*) AS calls,"
                    " COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) AS failed_calls,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
                    " COALESCE(SUM(cost), 0) AS cost"
                    f" FROM llm_requests WHERE live_session_id IN ({placeholders})"
                    " GROUP BY live_session_id",  # noqa: S608 子句为代码内常量
                    ids,
                ).fetchall()
                stats = {
                    int(row["live_session_id"]): {
                        "calls": int(row["calls"]),
                        "failed_calls": int(row["failed_calls"]),
                        "cache_hit_tokens": int(row["cache_hit_tokens"]),
                        "cache_miss_tokens": int(row["cache_miss_tokens"]),
                        "cost": float(row["cost"]),
                        "slow_calls": 0,
                    }
                    for row in rows
                }
                # 慢调用：逐 profile 阈值各查一次（SQL CASE 逐 profile 阈值不可参数化）
                profiles = {
                    str(row["profile_name"] or "")
                    for row in conn.execute(
                        f"SELECT DISTINCT profile_name FROM llm_requests WHERE live_session_id IN ({placeholders})",  # noqa: S608 子句为代码内常量
                        ids,
                    ).fetchall()
                }
                for profile in profiles:
                    threshold = int(thresholds.get(profile, 15_000))
                    slow_rows = conn.execute(
                        "SELECT live_session_id, COUNT(*) AS n FROM llm_requests"
                        f" WHERE live_session_id IN ({placeholders}) AND profile_name = ? AND latency_ms > ?"
                        " GROUP BY live_session_id",  # noqa: S608 子句为代码内常量
                        (*ids, profile, threshold),
                    ).fetchall()
                    for row in slow_rows:
                        sid = int(row["live_session_id"])
                        if sid in stats:
                            stats[sid]["slow_calls"] += int(row["n"])
            return stats

        return await self._run_in_executor(_exec)

    async def count_failed_requests_by_session(self, *, live_session_id: int) -> int:
        """按场次计 ``llm_requests`` 失败请求数（success=0 的行）。

        失败请求只写明细表、不产生 ``llm_usage`` 行，失败笔数只能从这里数。
        """
        rows = await self._execute(
            "SELECT COUNT(*) AS n FROM llm_requests WHERE live_session_id=? AND success=0",
            (int(live_session_id),),
        )
        return int(rows[0]["n"]) if rows else 0

    async def llm_usage_by_model(self) -> List[Dict[str, Any]]:
        """按模型聚合 ``llm_usage`` 全量用量（dashboard /usage 数据源）。

        每行含 prompt/completion/total token 与费用/调用次数聚合、cache 两列
        聚合，以及首次/最后调用时间与最后更新时间（毫秒时间戳，无记录时为 None）；
        另带全历史单笔峰值 ``peak_prompt_tokens`` 与峰值行 ``peak_request_id``
        （Dashboard"单笔峰值占用"分子，供悬停按请求 ID 回查分段明细；
        峰值行未关联请求时 ``peak_request_id`` 为 NULL）。
        """
        rows = await self._execute(
            "SELECT model_name,"
            " COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,"
            " COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,"
            " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
            " COUNT(*) AS total_calls,"
            " COALESCE(SUM(cost), 0) AS total_cost,"
            " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
            " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
            " COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,"
            " MIN(timestamp_ms) AS first_call_time,"
            " MAX(timestamp_ms) AS last_call_time,"
            " MAX(timestamp_ms) AS last_updated"
            " FROM llm_usage GROUP BY model_name ORDER BY total_cost DESC"
        )
        # 峰值行单查：主聚合里已有多个其他聚合函数，SQLite"裸列取自 MIN/MAX
        # 命中行"的保证只对单聚合查询成立，故用两段聚合回表——先按模型分组求
        # MAX(prompt_tokens)，再 JOIN 回表取峰值行的 request_id（避免关联子
        # 查询逐行触发）。并列峰值返回多行，请求 ID 任取其一即可（只是悬停
        # 明细的回查指针，占比值不变）。
        peak_rows = await self._execute(
            "SELECT t.model_name, t.prompt_tokens AS peak_prompt_tokens,"
            " t.request_id AS peak_request_id FROM llm_usage t"
            " JOIN ("
            "  SELECT model_name, MAX(prompt_tokens) AS max_pt FROM llm_usage GROUP BY model_name"
            " ) p ON p.model_name = t.model_name AND p.max_pt = t.prompt_tokens"
        )
        peak_by_model: Dict[str, Any] = {
            str(row["model_name"] or ""): (row["peak_prompt_tokens"], row["peak_request_id"]) for row in peak_rows
        }

        result: List[Dict[str, Any]] = []
        for row in rows:
            merged = dict(row)
            merged["peak_prompt_tokens"], merged["peak_request_id"] = peak_by_model.get(
                str(row["model_name"] or ""), (None, None)
            )
            result.append(merged)
        return result

    async def llm_usage_daily_trends(self, *, start_ms: int) -> Dict[str, Any]:
        """按本地日聚合 ``llm_usage`` 用量趋势（图表数据源）。

        返回 ``{"daily": [...], "by_model": [...]}``：daily 为整体逐日聚合
        （日期字符串 day + 调用/token/cache/费用），by_model 在 daily 维度上
        多一列 model_name。无数据的日期不产出行，由调用方补零对齐时间轴。
        """

        def _exec() -> Dict[str, Any]:
            with self._manager.transaction() as conn:
                daily = conn.execute(
                    "SELECT date(timestamp_ms / 1000, 'unixepoch', 'localtime') AS day,"
                    " COUNT(*) AS total_calls,"
                    " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                    " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COALESCE(SUM(cost), 0) AS cost,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
                    " COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens"
                    " FROM llm_usage WHERE timestamp_ms >= ?"
                    " GROUP BY day ORDER BY day",
                    (start_ms,),
                ).fetchall()
                by_model = conn.execute(
                    "SELECT date(timestamp_ms / 1000, 'unixepoch', 'localtime') AS day,"
                    " model_name, COUNT(*) AS total_calls,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COALESCE(SUM(cost), 0) AS cost,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
                    " COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens"
                    " FROM llm_usage WHERE timestamp_ms >= ?"
                    " GROUP BY day, model_name ORDER BY day",
                    (start_ms,),
                ).fetchall()
                return {
                    "daily": [dict(row) for row in daily],
                    "by_model": [dict(row) for row in by_model],
                }

        return await self._run_in_executor(_exec)

    async def llm_usage_summary(self) -> Dict[str, Any]:
        """聚合 ``llm_usage`` 全量摘要（dashboard /usage/summary 数据源）。"""

        def _exec() -> Dict[str, Any]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost), 0) AS total_cost,"
                    " COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,"
                    " COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,"
                    " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
                    " COUNT(*) AS total_calls,"
                    " COUNT(DISTINCT model_name) AS model_count,"
                    " COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens,"
                    " COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens,"
                    " COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens"
                    " FROM llm_usage"
                ).fetchone()
                return dict(row) if row else {}

        return await self._run_in_executor(_exec)

    async def _execute(self, sql: str, params: Any = ()) -> List[Dict[str, Any]]:
        """仓储内单条 SQL 执行（SELECT 为主），返回行 dict 列表（按列名取值）。"""

        def _exec() -> List[Dict[str, Any]]:
            with self._manager.transaction() as conn:
                cursor = conn.execute(sql, params if params is not None else ())
                return [dict(row) for row in cursor.fetchall()]

        return await self._run_in_executor(_exec)


__all__ = ["LLMRepo"]
