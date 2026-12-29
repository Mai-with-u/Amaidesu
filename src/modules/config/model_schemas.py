"""模型配置 Schema 定义（三层结构）

定义 ``config/model.toml`` 的 Pydantic 聚合模型，采用三层结构：

- ``[[llm_providers]]``：API 提供商（连接信息 / 鉴权 / 重试参数）
- ``[[llm_models]]``：模型注册表（model_identifier / api_provider / 价格）
- ``[llm_profiles.<name>]``：用途 profile（planner / replier / summary / settle /
  minecraft / minecraft_builder / vision / simulator / tts / verifier）；引用 model_list，
  由 LLMManager 做选择与故障切换
- ``[embedding]``：主播记忆语义检索用的嵌入服务（引用一个 provider；没填模型名就不开）

判据（谁改它的结构）：
- provider / model 字段 = 平台 / API 提供商侧调整 → 改 providers/models 段
- profile 字段 = 应用侧角色调整 → 改 llm_profiles 段

价格合流：价格唯一来源 = 本表 ``price_in`` / ``price_out`` / ``cache_price_in``，
费用计算（``observation.calculate_cost``）按模型标识从引擎装配的价格表取价。
"""

from __future__ import annotations

from typing import Any, List, Literal, get_args

from pydantic import Field, field_validator, model_validator

from src.modules.config.file_meta import FileMetaConfig
from src.modules.config.schemas.base import BaseConfig

QuotaPlatformName = Literal[
    "auto", "off", "minimax", "deepseek", "openrouter", "zhipu", "kimi_code", "moonshot", "siliconflow", "newapi"
]


def _strip_ref_name(value: Any) -> Any:
    """引用身份字段的规范化：字符串剥离首尾空白，非字符串原样返回交由类型校验。

    provider 名 / 模型名 / api_provider / model_list 是相互引用的身份字段，
    经 WebUI 手输产生，混入首尾空格后引用校验会报出"目标名在可用列表里
    却判未找到"的自相矛盾错误（报错 repr 中空格几乎不可见）；在 Schema
    层规范化使 TOML 加载、WebUI 写回与运行时装配共用同一口径。
    """
    return value.strip() if isinstance(value, str) else value


class LLMProviderConfig(BaseConfig):
    """API 提供商配置（``[[llm_providers]]`` 表条目）

    一个 provider 描述一个 API 端点（OpenAI 兼容）的连接细节，
    可被多个 model 与 profile 共享。

    Attributes:
        name: provider 唯一名称，供 model.api_provider 与 profile.provider 引用
        client_type: 客户端实现标识（如 "openai"）
        base_url: API 端点
        api_key: API 密钥
        auth_type: 鉴权方式（bearer/header/query/none）
        auth_header_name: header 鉴权时的 header 名
        auth_header_prefix: header 鉴权时值的前缀
        auth_query_name: query 鉴权时的 query 参数名
        default_headers: 每次请求附加的默认 header
        max_retries: 请求失败时的最大重试次数
        retry_delay: 重试间隔（秒）
        reasoning_parse_mode: 推理内容解析模式（auto/native/think_tag/none）
        supports_streaming: 是否支持 SSE；不支持时即使有增量回调也使用完整响应
        extra_body: provider 级方言逃生舱（自由 dict 原样合并进请求体；空 dict=不注入）
        quota_platform: Dashboard 用量面板查询余额 / 套餐额度的平台（auto 按域名识别）
    """

    name: str = Field(
        default="default", title="提供商名称", description="provider 唯一名称（被 model.api_provider 引用）"
    )
    client_type: str = Field(
        default="openai",
        title="客户端类型",
        description="客户端实现标识（如 openai）",
        json_schema_extra={"x-ui-type": "select", "x-options": ["openai"]},
    )
    base_url: str = Field(
        default="https://api.openai.com/v1",
        title="API 端点",
        description="API 端点（可自定义为任何 OpenAI 兼容服务）",
    )
    api_key: str = Field(
        default="",
        title="API 密钥",
        description="API 密钥（留空时客户端以占位符 sk-dummy 兜底，需填真实 Key 才能调用）",
    )
    auth_type: str = Field(
        default="bearer",
        title="鉴权方式",
        description="鉴权方式：bearer / header / query / none",
        json_schema_extra={"x-ui-type": "select", "x-options": ["bearer", "header", "query", "none"]},
    )
    # auth_* 三兄弟只在非默认鉴权方式下才有意义，标 x-ui-advanced 让 WebUI 收进折叠区
    auth_header_name: str = Field(
        default="Authorization",
        title="鉴权 Header 名",
        description="header 鉴权时的 header 名",
        json_schema_extra={"x-ui-advanced": True},
    )
    auth_header_prefix: str = Field(
        default="Bearer",
        title="鉴权前缀",
        description="header 鉴权时值的前缀",
        json_schema_extra={"x-ui-advanced": True},
    )
    auth_query_name: str = Field(
        default="api_key",
        title="鉴权参数名",
        description="query 鉴权时的 query 参数名",
        json_schema_extra={"x-ui-advanced": True},
    )
    default_headers: dict[str, str] = Field(
        default_factory=dict, title="默认 Header", description="每次请求附加的默认 header"
    )
    max_retries: int = Field(
        default=3,
        ge=0,
        title="重试次数",
        description="请求失败时的最大重试次数",
        json_schema_extra={"x-ui-advanced": True},
    )
    retry_delay: float = Field(
        default=1.0,
        ge=0.0,
        title="重试间隔",
        description="重试间隔时间（秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    account_fault_cooldown_ms: int = Field(
        default=120_000,
        ge=0,
        title="账户熔断冷却（毫秒）",
        description=(
            "同一账户（端点+凭证）出现余额不足/鉴权失败后暂停请求的时长（毫秒），到期只放行一次探测；"
            "0 = 不等待冷却。不同账户、不同模型互不影响"
        ),
        json_schema_extra={"x-ui-advanced": True},
    )
    reasoning_parse_mode: str = Field(
        default="auto",
        title="推理解析模式",
        description="推理内容解析模式：auto / native / think_tag / none",
        json_schema_extra={"x-ui-type": "select", "x-options": ["auto", "native", "think_tag", "none"]},
    )
    supports_streaming: bool = Field(
        default=True,
        title="支持流式响应",
        description="兼容端点不支持 SSE 时关闭；即使存在增量回调也使用非流式请求，仍返回完整回复",
        json_schema_extra={"x-ui-advanced": True},
    )
    # provider 级方言逃生舱：原样合并进请求体的自由字段集（仅适配端消费，
    # 引擎不读不传不存；空 dict = 不注入；非空 dict 由适配端合并进 JSON body）
    extra_body: dict[str, Any] = Field(
        default_factory=dict,
        title="请求体扩展",
        description="provider 级方言逃生舱：自由 dict 原样合并进请求体（OpenAI SDK create 的 extra_body 参数；空 dict=不注入）",
        json_schema_extra={"x-ui-advanced": True},
    )
    # 取值集合与 llm.quota 的平台注册表一致（契约测试守护）；auto 按 base_url
    # 域名识别，反代域名或 NewAPI 类中转站识别不到时在这里显式指定
    quota_platform: QuotaPlatformName = Field(
        default="auto",
        title="额度查询平台",
        description=(
            "Dashboard 上下文面板 Usage 区查询余额 / 套餐额度的平台：auto = 按 base_url 域名识别；"
            "off = 不查询；填平台名用于反代域名或 NewAPI 类中转站"
        ),
        json_schema_extra={
            "x-ui-type": "select",
            "x-options": list(get_args(QuotaPlatformName)),
            "x-ui-advanced": True,
        },
    )

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        return _strip_ref_name(value)


class LLMModelConfig(BaseConfig):
    """模型注册表条目（``[[llm_models]]`` 表）

    Attributes:
        name: 模型唯一名（被 profile.model_list 引用）
        model_identifier: 实际 API 模型标识（如 "gpt-4o-mini"）
        api_provider: 关联的 provider 名（对应 llm_providers[].name）
        enabled: 停用开关（false 时装配用途名单跳过本模型，注册表条目与名单引用保留）
        visual: 是否支持视觉（影响 chat_vision 是否装配）
        price_in: 输入 token 单价（每百万 token，缺失时 cost 计为 0）
        price_out: 输出 token 单价（每百万 token）
        cache: 缓存计费方式（none=全价；hit_discount=命中按 cache_price_in 分段）
        cache_price_in: 缓存命中输入 token 单价（每百万 token；cache 为 none 时必须为 0）
        context_window: 上下文窗口 token 总量（用于 Dashboard 占用展示；0 = 不展示）
        reasoning_echo: 工具循环内是否把该模型自己产出的思考原样回传给它
    """

    name: str = Field(default="default", title="模型名称", description="模型唯一名（被 profile.model_list 引用）")
    model_identifier: str = Field(
        default="gpt-4o-mini",
        title="模型标识",
        description="实际 API 模型标识（传给 OpenAI 兼容 endpoint 的 model 字段）",
    )
    api_provider: str = Field(
        default="default",
        title="所属提供商",
        description="关联的 provider 名（对应 llm_providers[].name）",
    )
    enabled: bool = Field(
        default=True,
        title="启用",
        description=(
            "停用开关：false = 启动装配用途模型名单时跳过本模型；注册表条目与用途名单引用保留，恢复只需改回 true"
        ),
    )
    visual: bool = Field(default=False, title="是否支持视觉", description="是否支持视觉（影响 chat_vision 是否装配）")
    price_in: float = Field(default=0.0, ge=0.0, title="输入单价", description="输入 token 单价（每百万 token）")
    price_out: float = Field(default=0.0, ge=0.0, title="输出单价", description="输出 token 单价（每百万 token）")
    cache: Literal["none", "hit_discount"] = Field(
        default="none",
        title="缓存计费",
        description=(
            "缓存计费方式：none = 缓存命中也按输入价（price_in）全价计费；"
            "hit_discount = 分段计费（命中 token 按 cache_price_in，未命中按 price_in）。"
            "用 DeepSeek 等缓存价差大的模型选 hit_discount 并填 cache_price_in"
        ),
        json_schema_extra={"x-ui-type": "select", "x-options": ["none", "hit_discount"]},
    )
    cache_price_in: float = Field(
        default=0.0, ge=0.0, title="缓存输入单价", description="缓存命中输入 token 单价（每百万 token）"
    )
    context_window: int = Field(
        default=0,
        ge=0,
        title="上下文窗口",
        description="上下文窗口 token 总量（用于 Dashboard 占用展示；0 = 不展示）",
    )
    # 是否回传取决于模型怎么处理历史，与用途无关：MiniMax、Kimi、智谱、千问的文档要求多步工具调用时
    # 带回思考，DeepSeek 官方端点按工具调用 id 在服务端自行拼回，回传只多算输入 token。
    # 只回传同一模型产出的思考，换到备用模型时自动不带。
    reasoning_echo: bool = Field(
        default=True,
        title="回传思考内容",
        description=(
            "多步工具调用时把该模型自己上一步的思考原样带回给它（按收到时的格式：reasoning_content 字段或正文 <think> 标签）；"
            "回传的思考计入输入 token。Kimi / 千问 / 智谱还需在 provider 的 extra_body 打开读取历史思考的参数"
            "（thinking.keep / preserve_thinking / clear_thinking）"
        ),
    )

    @model_validator(mode="after")
    def _validate_cache_pricing(self) -> "LLMModelConfig":
        """缓存计费自洽：声明 none 却填缓存价 = 配置矛盾（分段不会生效），启动拦下。"""
        if self.cache == "none" and self.cache_price_in > 0:
            raise ValueError(
                f"模型 {self.name!r} 配置矛盾：cache='none' 时缓存分段计费不生效，"
                f"但填了 cache_price_in={self.cache_price_in}；"
                "改为 'hit_discount' 启用分段计费，或把 cache_price_in 置 0"
            )
        return self

    @field_validator("name", "api_provider", mode="before")
    @classmethod
    def _strip_ref_fields(cls, value: Any) -> Any:
        return _strip_ref_name(value)


class LLMSelectionStrategy(BaseConfig):
    """profile 的 model_list 选择策略

    sequential：按顺序取第一个可用模型（默认）
    balance：按调用计数挑最闲的模型
    random：随机选一个
    """

    name: str = Field(default="sequential", title="策略名", description="选择策略名")
    seed: int = Field(
        default=0,
        title="随机种子",
        description="random 策略的可选 seed（0=不固定）",
        json_schema_extra={"x-ui-advanced": True},
    )


class LLMProfileConfig(BaseConfig):
    """LLM 用途 profile（``[llm_profiles.<name>]`` 段）

    Attributes:
        model_list: 引用的模型名列表（对应 llm_models[].name）
        selection_strategy: 选择策略
        slow_threshold_ms: 慢调用阈值（毫秒）；超阈值仅告警，不切换
        give_up_ms: 放弃等待时长（毫秒）；一个模型这么久没返回就放弃、切下一个；0 = 一直等
        temperature: 生成温度（0.0-2.0）
        reasoning_effort: 思考强度档位（自由字符串，如 low/medium/high；取值看模型支持；空串=不控制=请求不含该字段）
    """

    model_list: List[str] = Field(
        default_factory=list,
        title="模型名单",
        description="引用的模型名列表（对应 llm_models[].name，按顺序选择）",
    )
    selection_strategy: LLMSelectionStrategy = Field(
        default_factory=LLMSelectionStrategy,
        title="选择策略",
        description="model_list 选择策略",
    )
    slow_threshold_ms: int = Field(
        default=15_000,
        ge=100,
        title="慢调用阈值",
        description="调用超过该时长记一次慢调用告警（毫秒）；只告警不切换",
        json_schema_extra={"x-ui-advanced": True},
    )
    # 默认一直等：长回复不该被宿主设的时限从中间掐断。只有"晚了就没用"的用途（直播里的
    # 台词、主播的决策）才设上限——卡住的请求等到天荒地老，直播间就冷场多久
    give_up_ms: int = Field(
        default=0,
        ge=0,
        title="放弃等待时长",
        description=(
            "一个模型这么久还没返回就放弃这次调用，切到名单里的下一个模型（毫秒）；"
            "0 = 一直等到返回。只给晚了就没用的用途设，比如直播台词"
        ),
        json_schema_extra={"x-ui-advanced": True},
    )
    temperature: float = Field(
        default=0.3,
        ge=0.0,
        le=2.0,
        title="温度",
        description="生成温度 (0.0-2.0)",
        json_schema_extra={"x-ui-type": "number"},
    )
    reasoning_effort: str = Field(
        default="",
        title="思考强度",
        description="思考强度档位（自由字符串，如 low/medium/high；取值看模型支持；空串=不控制=请求不含该字段）",
    )
    fallback_profile: str = Field(
        default="",
        title="备用用途档",
        description=(
            "可选：本用途档的模型全部失败后，继续按这个用途档的模型名单故障切换（如 settle/summary 配 planner）；"
            "不能引用自己或形成循环，留空 = 只用 model_list"
        ),
        json_schema_extra={"x-ui-advanced": True},
    )

    @field_validator("model_list", mode="before")
    @classmethod
    def _strip_model_list(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [_strip_ref_name(item) for item in value]
        return value

    @field_validator("fallback_profile", mode="before")
    @classmethod
    def _strip_fallback_profile(cls, value: Any) -> Any:
        return _strip_ref_name(value)


#: 放弃等待时长给直播里"晚了就没用"的用途设：台词正常十几秒内出，决策正常半分钟内出
#: （实测最长约 36 秒），游戏里的长计划与建造动辄一两分钟（实测最长约 95 秒），
#: 上限各留几倍余量，只拦真正卡住的请求
_PROFILE_PRESETS: dict[str, dict[str, Any]] = {
    "planner": {"slow_threshold_ms": 15_000, "give_up_ms": 120_000, "temperature": 0.7},
    "replier": {"slow_threshold_ms": 8_000, "give_up_ms": 60_000, "temperature": 0.2},
    "summary": {"slow_threshold_ms": 30_000, "temperature": 0.3},
    "settle": {"slow_threshold_ms": 30_000, "temperature": 0.3},
    "minecraft": {"slow_threshold_ms": 15_000, "give_up_ms": 120_000, "temperature": 0.2},
    "minecraft_builder": {
        "slow_threshold_ms": 15_000,
        "give_up_ms": 120_000,
        "temperature": 0.5,
    },
    "vision": {"slow_threshold_ms": 10_000, "temperature": 0.3},
    "simulator": {"slow_threshold_ms": 15_000, "temperature": 0.9},
    "tts": {"slow_threshold_ms": 30_000, "temperature": 0.3},
    # 核对器在发言放行的关键路径上（每轮可能一调），晚回等于拖慢出声：
    # 给"晚了就没用"的上限；不设 reasoning_effort（空串 = 请求不含该字段，
    # 思考关——实测核对调用生成内容的 98% 是思考段，全部是浪费）
    "verifier": {"slow_threshold_ms": 8_000, "give_up_ms": 15_000, "temperature": 0.2},
}


def _seed_profile(name: str) -> LLMProfileConfig:
    """按用途档位构造 profile 缺省种子（缺省引用模型注册表的 default 条目）"""
    return LLMProfileConfig(model_list=["default"], **_PROFILE_PRESETS[name])


class LLMProfilesConfig(BaseConfig):
    """``[llm_profiles]`` 封闭用途集合

    用途集合是显式封闭的：成员由本模型的字段定义，``extra="forbid"``
    拒绝未知键（配置加载期硬错）；"缺"由字段缺省种子保证（全新安装
    各用途即可用），不依赖加载期的显式必填清单校验。
    """

    planner: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("planner"),
        description="planner：思考与工具编排，温度偏高",
    )
    replier: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("replier"),
        description="replier：主播回复生成，低温稳定",
    )
    summary: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("summary"),
        description="summary：话题总结，长超时",
    )
    settle: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("settle"),
        description="settle：每场收播后写承诺与档案，一场只调几次，可单独换更强的模型",
    )
    minecraft: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("minecraft"),
        description="minecraft：游戏 Agent 的决策循环（Minecraft）",
    )
    minecraft_builder: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("minecraft_builder"),
        description="minecraft_builder：按需建筑设计（独立于游戏决策的生成预算）",
    )
    vision: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("vision"),
        description="vision：屏幕/图像理解，少 token",
    )
    simulator: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("simulator"),
        description="simulator：虚拟用户消息生成，高温活跃",
    )
    tts: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("tts"),
        description="tts：omni_tts 引擎用（须指向带语音输出模态的模型）",
    )
    verifier: LLMProfileConfig = Field(
        default_factory=lambda: _seed_profile("verifier"),
        description="verifier：出声前核对器（三选一裁决，关思考；可换更小的模型）",
    )

    @model_validator(mode="before")
    @classmethod
    def seed_builder_models(cls, data: Any) -> Any:
        """已有安装新增设计用途时沿用游戏模型引用，避免引用不存在的 default 模型。"""
        if not isinstance(data, dict) or "minecraft_builder" in data:
            return data
        minecraft = data.get("minecraft", {})
        if isinstance(minecraft, LLMProfileConfig):
            minecraft = minecraft.model_dump()
        if not isinstance(minecraft, dict) or not isinstance(minecraft.get("model_list"), list):
            return data
        return {
            **data,
            "minecraft_builder": {
                **_PROFILE_PRESETS["minecraft_builder"],
                "model_list": list(minecraft["model_list"]),
            },
        }

    @model_validator(mode="before")
    @classmethod
    def seed_settle_models(cls, data: Any) -> Any:
        """没写整理用途时照抄摘要用途整段：下播整理原先就用摘要的模型，换模型整理结果会变。

        存量文件由 model.toml 2.0.47 的升级钩子落盘同样的内容；这里兜住没经过钩子的配置
        （手写的片段、测试里的最小配置），免得引用不存在的 default 模型。
        """
        if not isinstance(data, dict) or "settle" in data:
            return data
        summary = data.get("summary", {})
        if isinstance(summary, LLMProfileConfig):
            summary = summary.model_dump()
        if not isinstance(summary, dict) or not isinstance(summary.get("model_list"), list):
            return data
        return {**data, "settle": {**summary, "model_list": list(summary["model_list"])}}

    @model_validator(mode="before")
    @classmethod
    def seed_tts_models(cls, data: Any) -> Any:
        """已有安装新增语音合成用途时沿用决策模型引用，避免引用不存在的 default 模型。

        tts 档位须指向带语音输出模态的模型才能真正可用；此处只保证既有
        配置在封闭集扩员后照常加载，启用 omni_tts 引擎前须显式改配。
        """
        if not isinstance(data, dict) or "tts" in data:
            return data
        planner = data.get("planner", {})
        if isinstance(planner, LLMProfileConfig):
            planner = planner.model_dump()
        if not isinstance(planner, dict) or not isinstance(planner.get("model_list"), list):
            return data
        return {
            **data,
            "tts": {
                **_PROFILE_PRESETS["tts"],
                "model_list": list(planner["model_list"]),
            },
        }

    @model_validator(mode="before")
    @classmethod
    def seed_verifier_models(cls, data: Any) -> Any:
        """已有安装新增核对器用途时沿用表达档模型引用，避免引用不存在的 default 模型。

        核对器独立档的缺省口径是"沿用现模型引用但关思考"；既有配置
        在封闭集扩员后照常加载，用户可随后把 verifier.model_list 换成更小的模型。
        """
        if not isinstance(data, dict) or "verifier" in data:
            return data
        replier = data.get("replier", {})
        if isinstance(replier, LLMProfileConfig):
            replier = replier.model_dump()
        if not isinstance(replier, dict) or not isinstance(replier.get("model_list"), list):
            return data
        return {
            **data,
            "verifier": {
                **_PROFILE_PRESETS["verifier"],
                "model_list": list(replier["model_list"]),
            },
        }

    @model_validator(mode="after")
    def _validate_fallback_profiles(self) -> "LLMProfilesConfig":
        """备用用途档必须存在且不能指向自己或成环，避免故障时在用途档之间无限跳转。"""
        names = set(type(self).model_fields)
        graph: dict[str, str] = {}
        for name in names:
            profile = getattr(self, name)
            target = (profile.fallback_profile or "").strip()
            if not target:
                continue
            if target not in names:
                raise ValueError(f"llm_profiles[{name!r}].fallback_profile 引用未知用途档 {target!r}")
            if target == name:
                raise ValueError(f"llm_profiles[{name!r}].fallback_profile 不能指向自己")
            graph[name] = target
        for start in graph:
            seen = {start}
            current = graph[start]
            while current in graph:
                if current in seen:
                    raise ValueError(f"llm_profiles[{start!r}].fallback_profile 形成循环引用")
                seen.add(current)
                current = graph[current]
        return self


# 嵌入服务的默认服务商与模型：硅基流动的免费 bge-m3（1024 维，不支持截短维度）
SILICONFLOW_PROVIDER_NAME = "siliconflow"
SILICONFLOW_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"


class EmbeddingConfig(BaseConfig):
    """``[embedding]`` 嵌入服务：主播记忆的语义检索把文本变成向量用。

    配置了才开：默认指向硅基流动的 bge-m3，连接信息复用 ``[[llm_providers]]`` 里名为
    ``siliconflow`` 的条目（地址、密钥、鉴权方式），这里只填用哪个条目和模型名。那个条目的
    密钥留空、或这里的模型名留空，都视为"嵌入未配置"：记忆检索只走关键词与规则两路，日志
    和 WebUI 写明。她的台词、档案、承诺与游戏进展会发给这家服务商，和发给大模型服务商是
    同一类外发；不想出本机就填本地端点。
    """

    enabled: bool = Field(
        default=True,
        title="启用",
        description="总开关；开着但没填模型名时仍视为没配，语义检索不开",
    )
    provider: str = Field(
        default=SILICONFLOW_PROVIDER_NAME,
        title="API 提供商",
        description="用 llm_providers 里哪个条目的地址与密钥（填 provider 名）",
    )
    model_identifier: str = Field(
        default=DEFAULT_EMBEDDING_MODEL,
        title="嵌入模型",
        description="服务商那边的嵌入模型名（如 BAAI/bge-m3）；留空 = 不开语义检索",
    )
    dimensions: int = Field(
        default=0,
        ge=0,
        title="向量维度",
        description="请服务商截短到多少维；0 = 用模型默认维度（不支持截短的模型必须填 0）",
    )
    batch_size: int = Field(
        default=32,
        ge=1,
        le=256,
        title="每批条数",
        description="一次请求最多送几段文本",
        json_schema_extra={"x-ui-advanced": True},
    )
    timeout_ms: int = Field(
        default=15000,
        ge=1000,
        title="超时（毫秒）",
        description="单次请求的超时；超时按失败处理，由索引任务退避重试",
        json_schema_extra={"x-ui-advanced": True},
    )

    @field_validator("provider", "model_identifier", mode="before")
    @classmethod
    def _strip_ref_fields(cls, value: Any) -> Any:
        return _strip_ref_name(value)

    @property
    def configured(self) -> bool:
        """开着且填了模型名，才算配置了语义检索。"""
        return self.enabled and bool(self.model_identifier)


class ModelRootConfig(BaseConfig):
    """模型配置根类

    对应 ``config/model.toml`` 文件，三层结构：
    - ``llm_providers``：provider 列表（API 连接共享）
    - ``llm_models``：模型注册表（model_identifier + 价格）
    - ``llm_profiles``：用途 profile 字典（planner / replier / summary /
      minecraft / minecraft_builder / vision / simulator）；成员由用途 Schema 定义
    """

    __file_name__ = "model.toml"
    __section_label__ = "模型"

    meta: FileMetaConfig = Field(default_factory=FileMetaConfig, title="文件元数据", description="文件元数据")
    llm_providers: List[LLMProviderConfig] = Field(
        # 第二个条目是嵌入服务默认用的硅基流动，密钥留空 = 嵌入未配置（不影响大模型调用）
        default_factory=lambda: [
            LLMProviderConfig(),
            LLMProviderConfig(name=SILICONFLOW_PROVIDER_NAME, base_url=SILICONFLOW_BASE_URL),
        ],
        title="API 提供商列表",
        description="API provider 列表（被 llm_models.api_provider 引用）",
    )
    llm_models: List[LLMModelConfig] = Field(
        default_factory=lambda: [LLMModelConfig()],
        title="模型注册表",
        description="模型注册表（被 llm_profiles.model_list 引用）",
    )
    llm_profiles: LLMProfilesConfig = Field(
        default_factory=LLMProfilesConfig,
        title="用途 Profile 集合",
        description=("用途 profile 封闭集合（包含游戏决策与独立的建筑设计用途）"),
        json_schema_extra={"x-ui-type": "object"},
    )
    embedding: EmbeddingConfig = Field(
        default_factory=EmbeddingConfig,
        title="嵌入服务",
        description="主播记忆语义检索用的嵌入模型；提供方密钥或模型名留空就不开，只走关键词与规则",
    )

    @model_validator(mode="after")
    def _validate_references(self) -> "ModelRootConfig":
        """校验 provider.name 唯一性 + model.api_provider 引用 + profile.model_list 引用"""
        providers = self.llm_providers
        if not providers:
            raise ValueError("ModelRootConfig.llm_providers 至少需要 1 个 provider")

        # provider.name 唯一性
        names = [p.name for p in providers]
        duplicates = {n for n in names if names.count(n) > 1}
        if duplicates:
            raise ValueError(f"llm_providers 中存在重复的 provider name: {sorted(duplicates)}")

        valid_provider_names = set(names)
        valid_model_names = {m.name for m in self.llm_models}

        # model.api_provider 引用校验
        for model_cfg in self.llm_models:
            if model_cfg.api_provider not in valid_provider_names:
                raise ValueError(
                    f"llm_models[{model_cfg.name!r}].api_provider={model_cfg.api_provider!r} "
                    f"未在 llm_providers 中找到（可用：{sorted(valid_provider_names)}）"
                )

        # 嵌入服务的 provider 引用校验：开着且填了模型名就必须指向已有条目（关着的段不生效，不校验）
        embedding = self.embedding
        if embedding.configured and embedding.provider not in valid_provider_names:
            raise ValueError(
                f"embedding.provider={embedding.provider!r} 未在 llm_providers 中找到"
                f"（可用：{sorted(valid_provider_names)}）；不开语义检索就把 embedding.model_identifier 留空"
            )

        # profile.model_list 引用校验（封闭集合容器 dump 为 用途名 → profile 配置 dict）
        for profile_name, profile_cfg in self.llm_profiles.model_dump().items():
            for model_name in profile_cfg["model_list"]:
                if model_name not in valid_model_names:
                    raise ValueError(
                        f"llm_profiles[{profile_name!r}].model_list 含未知模型 "
                        f"{model_name!r}（可用：{sorted(valid_model_names)}）"
                    )

        return self


__all__ = [
    "LLMProviderConfig",
    "LLMModelConfig",
    "LLMSelectionStrategy",
    "LLMProfileConfig",
    "LLMProfilesConfig",
    "DEFAULT_EMBEDDING_MODEL",
    "EmbeddingConfig",
    "ModelRootConfig",
    "SILICONFLOW_BASE_URL",
    "SILICONFLOW_PROVIDER_NAME",
    # 向后兼容别名：旧测试 / 旧引用仍可访问 ModelConfig
    "ModelConfig",
]

# 向后兼容别名（测试与下游导入平滑迁移；T20 收尾时全量更新）
ModelConfig = ModelRootConfig
