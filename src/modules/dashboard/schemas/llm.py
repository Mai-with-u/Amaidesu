"""
LLM 管理 Schema

定义 LLM 用量统计和请求历史相关的数据模型。
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class TokenUsageSchema(BaseModel):
    """Token 使用量"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class LLMUsageStatsResponse(BaseModel):
    """单个模型的用量统计响应"""

    model_name: str
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    total_calls: int = 0
    total_cost: float = 0.0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 缓存命中率（hit / (hit+miss)，0-1）；None 表示上游从未上报缓存用量
    cache_hit_rate: Optional[float] = None
    first_call_time: Optional[int] = None
    last_call_time: Optional[int] = None
    last_updated: Optional[int] = None
    # 上下文窗口 token 总量（来自 [[llm_models]]）；0 = 未配置，前端隐藏占比条
    context_window: int = 0
    # 全历史中最大一笔调用的输入 token（"单笔峰值占用"分子）；无记录时 None
    peak_prompt_tokens: Optional[int] = None
    # 峰值那一笔请求的请求 ID（悬停明细按它回查分段占用）；该行未关联请求时 None
    peak_request_id: Optional[str] = None


class LLMContextSectionItemResponse(BaseModel):
    """上下文分段内明细行（一条工具 / 一组同角色消息 / 一项技能）"""

    name: str
    tokens: int = 0


class LLMContextSectionResponse(BaseModel):
    """一个上下文分段（messages / mcp_tools / system_tools / skills / system 之一；旧记录可能是 tools）"""

    key: str
    tokens: int = 0
    raw_tokens: int = 0
    count: int = 0
    items: List[LLMContextSectionItemResponse] = []


class LLMContextBreakdownResponse(BaseModel):
    """单次调用的上下文分段占用（按请求 ID 回查端点的响应，悬停明细用）"""

    model_name: str
    profile_name: str = ""
    request_id: str = ""
    timestamp_ms: Optional[int] = None
    # 模型上下文窗口 token 总量；0 = 未配置（前端隐藏水位与剩余）
    context_window: int = 0
    # API 回报的输入 token 精确总数（分段展示的校准基准）
    api_prompt_tokens: int = 0
    calibrated: bool = False
    sections: List[LLMContextSectionResponse] = []
    # 窗口剩余（max(0, context_window - api_prompt_tokens)）；未配置窗口时 None
    free_tokens: Optional[int] = None


class LLMUsageSummaryResponse(BaseModel):
    """所有模型的总费用摘要响应"""

    total_cost: float = 0.0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    total_calls: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 缓存命中率（hit / (hit+miss)，0-1）；None 表示上游从未上报缓存用量
    cache_hit_rate: Optional[float] = None
    model_count: int = 0


class LLMRequestHistoryResponse(BaseModel):
    """单个 LLM 请求历史记录响应"""

    request_id: str
    timestamp_ms: int
    # LLM 用途 profile 名（planner/replier/vision/minecraft/simulator/...）；
    # 与 LLMProviderConfig.client_type（客户端实现标识）概念不同
    profile_name: str
    model_name: str
    request_params: Dict[str, Any] = {}
    response_content: Optional[str] = None
    reasoning_content: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    usage: Optional[TokenUsageSchema] = None
    cost: float = 0.0
    success: bool = True
    error: Optional[str] = None
    latency_ms: int = 0
    # 上游上报的缓存 token 明细；二者均为 0 表示上游未上报（≠零命中）
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 思考 token 数（OpenAI completion_tokens_details.reasoning_tokens）；None = 上游未上报
    reasoning_tokens: Optional[int] = None
    # 上游原始 usage 字典（JSON 字符串）；解析失败链路兜底，详情展开 JSON 查看
    usage_raw_json: Optional[str] = None


class LLMRequestHistoryListItem(BaseModel):
    """历史列表行摘要；完整参数与响应正文经详情接口按行获取"""

    request_id: str
    timestamp_ms: int
    profile_name: str
    model_name: str
    prompt_preview: str = ""
    response_preview: str = ""
    usage: Optional[TokenUsageSchema] = None
    cost: float = 0.0
    success: bool = True
    error: Optional[str] = None
    latency_ms: int = 0
    # 上游上报的缓存 token 明细；二者均为 0 表示上游未上报（≠零命中）
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: Optional[int] = None
    usage_raw_json: Optional[str] = None
    # 本次请求注入的截图数（写侧从消息图像片段统计）；0 不渲染徽标
    image_count: int = 0


class LLMHistoryListResponse(BaseModel):
    """LLM 请求历史列表响应"""

    items: List[LLMRequestHistoryListItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class LLMHistoryStatisticsModelStats(BaseModel):
    """按模型的统计"""

    count: int = 0
    total_tokens: int = 0
    total_cost: float = 0.0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 缓存命中率（0-1）；None 表示窗口内上游从未上报缓存用量
    cache_hit_rate: Optional[float] = None


class LLMHistoryStatisticsResponse(BaseModel):
    """LLM 请求历史统计响应"""

    # cache 两列：上游未上报缓存用量时入库记 0，因此 0 可能代表"未上报"而非真实零命中
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    success_rate: float = 0.0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    total_cost: float = 0.0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 缓存命中率（0-1）；None 表示窗口内上游从未上报缓存用量
    cache_hit_rate: Optional[float] = None
    avg_latency_ms: float = 0.0
    model_stats: Dict[str, LLMHistoryStatisticsModelStats] = {}
    client_stats: Dict[str, int] = {}
    time_range: Optional[Dict[str, Optional[int]]] = None


class LLMUsageTrendPoint(BaseModel):
    """单日用量聚合点（补零对齐后的连续时间轴）"""

    date: str
    timestamp_ms: int
    total_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    cache_hit_rate: Optional[float] = None


class LLMUsageTrendModelPoint(BaseModel):
    """单日单模型用量聚合点（仅有数据的日子）"""

    date: str
    model_name: str
    total_calls: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    cache_hit_rate: Optional[float] = None


class LLMUsageTrendsResponse(BaseModel):
    """用量趋势响应（近 N 天逐日聚合）"""

    days: int
    points: List[LLMUsageTrendPoint] = []
    model_points: List[LLMUsageTrendModelPoint] = []


class LLMRequestStatsItem(BaseModel):
    """单条请求的统计列（不含正文大字段，统计胶囊合批懒取专用）"""

    model_name: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 本次请求注入的截图数（写侧从消息图像片段统计落库）；0 不渲染徽标
    image_count: int = 0


class LLMRequestStatsBatchRequest(BaseModel):
    """按 id 批量取请求统计的请求体（一次回看首屏可达数百个请求指针）"""

    request_ids: List[str] = Field(..., min_length=1, max_length=500)


class LLMRequestStatsBatchResponse(BaseModel):
    """批量统计响应：id → 统计；未命中的 id 不在映射中"""

    stats: Dict[str, LLMRequestStatsItem] = Field(default_factory=dict)


class LLMRequestImagesResponse(BaseModel):
    """单次请求挂载图片的响应：images 为内联 data URL，按消息顺序排列"""

    request_id: str
    images: List[str] = Field(default_factory=list)


class EmbeddingStatusResponse(BaseModel):
    """语义检索眼下实际开没开：看启动时嵌入客户端建没建起来、是不是在退避，不看配置里的密钥字段。"""

    ready: bool
    text: str


class LLMModelTestRequest(BaseModel):
    """模型连通性测试请求（模型注册表"测试"按钮查询接口）

    前端只报名字：provider 名 + 模型标识都是非敏感字符串；连接参数与
    密钥由服务端按名从已保存配置解析（改完先保存再测试），密钥全程不出
    服务端。
    """

    provider: str = Field(..., min_length=1, description="提供商名（llm_models.api_provider 引用的名字）")
    model: str = Field(..., min_length=1, description="API 模型标识（llm_models.model_identifier）")
    timeout_ms: int = Field(default=15_000, ge=1_000, le=60_000, description="单次请求超时（毫秒）")


class LLMModelTestResponse(BaseModel):
    """模型连通性测试结果：可达性、时延与失败原因"""

    ok: bool
    # 请求往返耗时；失败发生在建连前（如端点未配置）时为 None
    latency_ms: Optional[int] = None
    # 服务端回显的实际模型名（中转站改写模型路由时与请求标识可能不同）
    model: Optional[str] = None
    finish_reason: Optional[str] = None
    # 失败原因（平实中文 + 服务端响应体关键原文）；成功时为 None
    error: Optional[str] = None
