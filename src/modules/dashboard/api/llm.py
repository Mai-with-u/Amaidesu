"""
LLM 管理 API

提供 LLM 用量统计、用量趋势图表和请求历史的查询接口。
"""

import asyncio
from typing import TYPE_CHECKING, Annotated, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from src.modules.dashboard.dependencies import get_dashboard_server
from src.modules.dashboard.schemas.llm import (
    EmbeddingStatusResponse,
    LLMContextBreakdownResponse,
    LLMHistoryListResponse,
    LLMHistoryStatisticsModelStats,
    LLMHistoryStatisticsResponse,
    LLMModelTestRequest,
    LLMModelTestResponse,
    LLMRequestHistoryListItem,
    LLMRequestHistoryResponse,
    LLMRequestImagesResponse,
    LLMRequestStatsBatchRequest,
    LLMRequestStatsBatchResponse,
    LLMRequestStatsItem,
    LLMUsageStatsResponse,
    LLMUsageSummaryResponse,
    LLMUsageTrendsResponse,
)
from src.modules.dashboard.services.llm_stats import (
    build_context_breakdown_response,
    build_history_list_item,
    build_usage_trends,
    cache_hit_rate,
    convert_record_to_response,
    extract_image_data_urls,
    merge_payload_from_file,
)
from src.modules.dashboard.services.model_test import find_saved_provider, test_model_connectivity
from src.modules.dashboard.services.request_thumbnails import (
    generate_and_cache_thumbnail,
    read_thumbnail_cache,
)
from src.modules.llm.readers import (
    read_llm_request_payload,
    read_request_breakdown,
)
from src.modules.llm.quota import ProviderQuota
from src.modules.logging import get_logger

if TYPE_CHECKING:
    from src.modules.dashboard.server import DashboardServer

router = APIRouter()

logger = get_logger("LLMApi")

# 类型别名，用于依赖注入
ServerDep = Annotated["DashboardServer", Depends(get_dashboard_server)]


@router.get("/usage", response_model=Dict[str, LLMUsageStatsResponse])
async def get_all_models_usage(server: ServerDep) -> Dict[str, LLMUsageStatsResponse]:
    """获取所有模型的用量统计（SQLite ``llm_usage`` 聚合）。

    库空（冷启动）返回空对象而非报错；旧 JSON 记录历史不迁移，切换后从零统计。
    """
    llm_repo = server.repo("llm")
    if llm_repo is None:
        return {}

    rows = await llm_repo.llm_usage_by_model()
    # 上下文窗口：装配期由 LLMManager 按 model_identifier 建索引；未注入
    # / 未配置时一律取 0，前端据此隐藏占比条（不显示 0%）
    context_windows: Dict[str, int] = _context_windows_of(server)

    result: Dict[str, LLMUsageStatsResponse] = {}
    for row in rows:
        model_name = row.get("model_name") or "unknown"
        hit = int(row.get("cache_hit_tokens", 0))
        miss = int(row.get("cache_miss_tokens", 0))
        result[model_name] = LLMUsageStatsResponse(
            model_name=model_name,
            total_prompt_tokens=int(row.get("total_prompt_tokens", 0)),
            total_completion_tokens=int(row.get("total_completion_tokens", 0)),
            total_tokens=int(row.get("total_tokens", 0)),
            total_calls=int(row.get("total_calls", 0)),
            total_cost=float(row.get("total_cost", 0.0)),
            cache_hit_tokens=hit,
            cache_miss_tokens=miss,
            cache_hit_rate=cache_hit_rate(hit, miss),
            first_call_time=row.get("first_call_time"),
            last_call_time=row.get("last_call_time"),
            last_updated=row.get("last_updated"),
            context_window=int(context_windows.get(model_name, 0)),
            peak_prompt_tokens=row.get("peak_prompt_tokens"),
            peak_request_id=row.get("peak_request_id"),
        )

    return result


def _context_windows_of(server: "DashboardServer") -> Dict[str, int]:
    """取 LLMManager 装配期的每模型窗口索引（未注入/未配置一律空）。"""
    llm_manager = server.llm_manager
    return llm_manager.get_model_context_windows() if llm_manager is not None else {}


@router.get(
    "/context-breakdown/{request_id}",
    response_model=Optional[LLMContextBreakdownResponse],
)
async def get_context_breakdown_by_request(request_id: str, server: ServerDep) -> Optional[LLMContextBreakdownResponse]:
    """按请求 ID 取单次调用的上下文分段占用（时间线决策卡占用胶囊悬停明细）。

    分段占用存诊断文件（按库行 ``timestamp_ms`` 定位回查）；文件未命中
    （估算不可用的行）或行不存在一律返回 null（前端按空态渲染，不报错）；
    窗口上限同口径取 LLMManager 装配索引。
    """
    llm_repo = server.repo("llm")
    if llm_repo is None:
        return None

    row = await llm_repo.get_llm_request_by_id(request_id)
    if row is None:
        return None

    # 文件回查线性扫描小时文件，挪线程池避免冻结事件循环（悬停触发，低频）
    breakdown = await asyncio.to_thread(
        read_request_breakdown, request_id, int(row.get("timestamp_ms") or 0), server.diagnostics_writer
    )
    if not isinstance(breakdown, dict):
        return None
    model_name = str(row.get("model_name") or "")
    return build_context_breakdown_response(
        breakdown, model_name=model_name, row=row, context_windows=_context_windows_of(server)
    )


@router.get("/embedding", response_model=EmbeddingStatusResponse)
async def get_embedding_status(server: ServerDep) -> EmbeddingStatusResponse:
    """语义检索眼下实际开没开（模型页语义检索区的状态标签）。

    嵌入客户端只在启动时按 model.toml 建一次：建起来了、没在退避才算开着；没建起来时给装配时的
    原因。改了配置要重启才生效，所以这里不看配置文件里的密钥字段。
    """
    setup = server.embedding_setup
    if setup is None:
        return EmbeddingStatusResponse(ready=False, text="语义检索没开：没有装配嵌入服务")
    client = setup.client
    if client is None:
        return EmbeddingStatusResponse(ready=False, text=setup.note)
    if client.failures:
        return EmbeddingStatusResponse(
            ready=False, text=f"语义检索暂不可用：嵌入服务连续失败 {client.failures} 次，退避中"
        )
    return EmbeddingStatusResponse(ready=True, text=setup.note)


@router.get("/quota", response_model=Optional[ProviderQuota])
async def get_provider_quota(
    server: ServerDep,
    model_name: Annotated[str, Query(min_length=1, description="API 模型标识（与用量统计的 model_name 同口径）")],
) -> Optional[ProviderQuota]:
    """模型所属 provider 的平台额度（上下文面板 Usage 区数据源）。

    模型标识走查询参数而非路径段：OpenRouter 等平台的标识含斜杠。平台不支持、
    未配置 Key、查询失败或未注入 LLMManager 时一律返回 null，前端隐藏 Usage 区。
    """
    service = server.provider_quota
    if service is None:
        return None
    return await service.get_quota_for_model(model_name)


@router.get("/usage/trends", response_model=LLMUsageTrendsResponse)
async def get_usage_trends(
    server: ServerDep,
    days: Annotated[int, Query(ge=1, le=365, description="回看天数")] = 30,
) -> LLMUsageTrendsResponse:
    """获取近 N 天逐日用量趋势（图表数据源）。

    日期对齐、缺失日期补零与聚合在 ``services.llm_stats.build_usage_trends``。
    """
    return await build_usage_trends(server.repo("llm"), days)


@router.get("/usage/summary", response_model=LLMUsageSummaryResponse)
async def get_usage_summary(server: ServerDep) -> LLMUsageSummaryResponse:
    """获取总费用摘要（SQLite ``llm_usage`` 聚合；库空返回全零）。"""
    llm_repo = server.repo("llm")
    if llm_repo is None:
        return LLMUsageSummaryResponse()

    summary = await llm_repo.llm_usage_summary()
    hit = int(summary.get("cache_hit_tokens", 0))
    miss = int(summary.get("cache_miss_tokens", 0))
    return LLMUsageSummaryResponse(
        total_cost=float(summary.get("total_cost", 0.0)),
        total_prompt_tokens=int(summary.get("total_prompt_tokens", 0)),
        total_completion_tokens=int(summary.get("total_completion_tokens", 0)),
        total_tokens=int(summary.get("total_tokens", 0)),
        total_calls=int(summary.get("total_calls", 0)),
        cache_hit_tokens=hit,
        cache_miss_tokens=miss,
        cache_hit_rate=cache_hit_rate(hit, miss),
        model_count=int(summary.get("model_count", 0)),
    )


@router.get("/history", response_model=LLMHistoryListResponse)
async def get_history(
    server: ServerDep,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页数量")] = 50,
    model_name: Annotated[Optional[str], Query(description="模型名称筛选")] = None,
    profile_name: Annotated[Optional[str], Query(description="用途筛选")] = None,
    start_time: Annotated[Optional[int], Query(description="开始时间（毫秒时间戳）")] = None,
    end_time: Annotated[Optional[int], Query(description="结束时间（毫秒时间戳）")] = None,
    success_only: Annotated[Optional[bool], Query(description="只返回成功的请求")] = None,
    latency_gt_ms: Annotated[Optional[int], Query(ge=0, description="只返回耗时超过该值（毫秒）的请求")] = None,
    live_session_id: Annotated[Optional[int], Query(description="直播场次主键筛选（明细行的场次归属）")] = None,
) -> LLMHistoryListResponse:
    """获取请求历史列表"""
    history_manager = server.request_history_manager
    result = await history_manager.get_history(
        profile_name=profile_name,
        model_name=model_name,
        start_time=start_time,
        end_time=end_time,
        success_only=success_only,
        latency_gt_ms=latency_gt_ms,
        live_session_id=live_session_id,
        page=page,
        page_size=page_size,
    )

    items: List[LLMRequestHistoryListItem] = []
    for record in result.get("records", []):
        items.append(build_history_list_item(record))

    return LLMHistoryListResponse(
        items=items,
        total=result.get("total", 0),
        page=result.get("page", 1),
        page_size=result.get("page_size", 50),
        total_pages=result.get("total_pages", 0),
    )


@router.get("/history/models", response_model=List[str])
async def get_available_models(server: ServerDep) -> List[str]:
    """获取历史记录中出现过的模型名（去重升序；供筛选下拉全量候选项）"""
    history_manager = server.request_history_manager
    return await history_manager.get_available_models()


@router.get("/history/profiles", response_model=List[str])
async def get_available_profiles(server: ServerDep) -> List[str]:
    """获取历史记录中出现过的用途名（去重升序；供筛选下拉全量候选项）

    取历史里实际出现过的名字：早期记录里的旧用途名（现行封闭集合已不含）同样筛得到。
    """
    history_manager = server.request_history_manager
    return await history_manager.get_available_profiles()


@router.get("/history/statistics", response_model=LLMHistoryStatisticsResponse)
async def get_statistics(
    server: ServerDep,
    start_time: Annotated[Optional[int], Query(description="开始时间（毫秒时间戳）")] = None,
    end_time: Annotated[Optional[int], Query(description="结束时间（毫秒时间戳）")] = None,
    live_session_id: Annotated[Optional[int], Query(description="直播场次主键筛选（与列表筛选同口径）")] = None,
) -> LLMHistoryStatisticsResponse:
    """获取历史统计信息"""
    history_manager = server.request_history_manager
    stats = await history_manager.get_statistics(
        start_time=start_time, end_time=end_time, live_session_id=live_session_id
    )

    # 转换 model_stats
    model_stats: Dict[str, LLMHistoryStatisticsModelStats] = {}
    for model_name, model_data in stats.get("model_stats", {}).items():
        model_hit = model_data.get("cache_hit_tokens", 0)
        model_miss = model_data.get("cache_miss_tokens", 0)
        model_stats[model_name] = LLMHistoryStatisticsModelStats(
            count=model_data.get("count", 0),
            total_tokens=model_data.get("total_tokens", 0),
            total_cost=model_data.get("total_cost", 0.0),
            cache_hit_tokens=model_hit,
            cache_miss_tokens=model_miss,
            cache_hit_rate=cache_hit_rate(model_hit, model_miss),
        )

    return LLMHistoryStatisticsResponse(
        total_requests=stats.get("total_requests", 0),
        successful_requests=stats.get("successful_requests", 0),
        failed_requests=stats.get("failed_requests", 0),
        success_rate=stats.get("success_rate", 0.0),
        total_prompt_tokens=stats.get("total_prompt_tokens", 0),
        total_completion_tokens=stats.get("total_completion_tokens", 0),
        total_tokens=stats.get("total_tokens", 0),
        total_cost=stats.get("total_cost", 0.0),
        cache_hit_tokens=stats.get("cache_hit_tokens", 0),
        cache_miss_tokens=stats.get("cache_miss_tokens", 0),
        cache_hit_rate=cache_hit_rate(stats.get("cache_hit_tokens", 0), stats.get("cache_miss_tokens", 0)),
        avg_latency_ms=stats.get("avg_latency_ms", 0.0),
        model_stats=model_stats,
        client_stats=stats.get("client_stats", {}),
        time_range=stats.get("time_range"),
    )


@router.get("/history/{request_id}", response_model=Optional[LLMRequestHistoryResponse])
async def get_request_by_id(request_id: str, server: ServerDep) -> Optional[LLMRequestHistoryResponse]:
    """获取单个请求详情"""
    history_manager = server.request_history_manager
    record = await history_manager.get_request_by_id(request_id)

    if not record:
        return None

    # 正文回查线性扫描小时文件（峰值 18.7MB/文件），同步跑在事件循环里会
    # 冻结整个 WebUI；挪线程池（浏览器逐卡展开时触发，低频）
    merged = await asyncio.to_thread(merge_payload_from_file, record, server.diagnostics_writer)
    return convert_record_to_response(merged)


@router.post("/models/test", response_model=LLMModelTestResponse)
async def test_model(request: LLMModelTestRequest, server: ServerDep) -> LLMModelTestResponse:
    """模型连通性测试（模型注册表"测试"按钮查询接口）。

    前端只报提供商名 + 模型标识（非敏感字符串）；连接参数与密钥按名从
    已保存配置解析（改完先保存再测试），密钥全程不出服务端。提供商未
    保存属业务级失败，与密钥错误同以 ``ok=False`` + 原因返回。同步长请求
    （最长 timeout_ms），前端需放宽超时并做 loading 防连点。
    """
    provider_cfg = find_saved_provider(server.config_service, request.provider)
    if provider_cfg is None:
        return LLMModelTestResponse(ok=False, error=f"提供商「{request.provider}」尚未保存到配置，请先保存后再测试")
    return await test_model_connectivity(provider_cfg, request.model, request.timeout_ms)


@router.post("/history/stats", response_model=LLMRequestStatsBatchResponse)
async def get_request_stats_batch(
    request: LLMRequestStatsBatchRequest, server: ServerDep
) -> LLMRequestStatsBatchResponse:
    """按 id 批量取请求统计（仅库查询统计列，不含正文大字段）。

    时间线统计胶囊合批懒取专用：一次回看首屏有数百张带请求指针的卡，
    逐卡 GET /history/{id} 会回传整段请求正文并触发读侧诊断文件回查
    （统计胶囊只消费 usage/model 几个数），合批轻端点把 N 个重请求收敛
    为 1 个轻请求。
    """
    history_manager = server.request_history_manager
    stats = await history_manager.get_request_stats_by_ids(request.request_ids)
    return LLMRequestStatsBatchResponse(
        stats={request_id: LLMRequestStatsItem(**item) for request_id, item in stats.items()}
    )


@router.get("/history/{request_id}/images", response_model=LLMRequestImagesResponse)
async def get_request_images(request_id: str, server: ServerDep) -> LLMRequestImagesResponse:
    """取单次请求实际挂载的图片（直播控制台卡片图片列数据源）。

    图片只存在于诊断正文（``request_params.messages`` 的图像片段，落盘前
    已注水为内联 data URL），按库行 ``timestamp_ms`` 定位回查，data URL
    原样透传。请求行不存在返回 404；正文文件缺失/被清理（诊断保留期外）
    同样 404，前端弹层原样展示该文案。文件回查线性扫描小时文件，挪线程池。
    """
    llm_repo = server.repo("llm")
    if llm_repo is None:
        raise HTTPException(status_code=404, detail="请求不存在")
    row = await llm_repo.get_llm_request_by_id(request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="请求不存在")

    payload = await asyncio.to_thread(
        read_llm_request_payload, request_id, int(row.get("timestamp_ms") or 0), server.diagnostics_writer
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="请求正文已过保留期或不存在")
    return LLMRequestImagesResponse(
        request_id=request_id,
        images=extract_image_data_urls(payload.get("request_params")),
    )


@router.get("/history/{request_id}/images/thumbnail")
async def get_request_image_thumbnail(request_id: str, server: ServerDep) -> Response:
    """取单次请求首图的内联缩略（时间线卡片图片胶囊直接可看，点击弹层仍走 images 端点）。

    404 语义与 images 端点一致：请求行不存在、正文缺失/过保留期同文案；正文
    无图或首图解码失败（脏数据）也按 404 处理，前端胶囊退化为纯文本。缩略是
    派生数据（请求正文不可变），按 request_id 落盘缓存，命中直接回图、不回查
    诊断文件——正文过保留期后缓存图照常回。
    """
    llm_repo = server.repo("llm")
    if llm_repo is None:
        raise HTTPException(status_code=404, detail="请求不存在")
    row = await llm_repo.get_llm_request_by_id(request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="请求不存在")

    cached = read_thumbnail_cache(request_id)
    if cached is not None:
        return _thumbnail_response(cached)

    payload = await asyncio.to_thread(
        read_llm_request_payload, request_id, int(row.get("timestamp_ms") or 0), server.diagnostics_writer
    )
    if payload is None:
        raise HTTPException(status_code=404, detail="请求正文已过保留期或不存在")
    images = extract_image_data_urls(payload.get("request_params"))
    if not images:
        # 统计计数说有图而正文里没有，属于数据不一致；胶囊按无图降级
        logger.warning(f"请求 {request_id} 统计有图但正文无图片片段，缩略按 404 降级")
        raise HTTPException(status_code=404, detail="请求无可用图片")
    thumbnail = await asyncio.to_thread(generate_and_cache_thumbnail, request_id, images[0])
    if thumbnail is None:
        raise HTTPException(status_code=404, detail="请求无可用图片")
    return _thumbnail_response(thumbnail)


def _thumbnail_response(content: bytes) -> Response:
    """缩略字节响应：JPEG + 长缓存（派生数据按 request_id 不可变，浏览器缓存
    挡住同指针多卡的重复请求）。"""
    return Response(
        content=content,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
