"""MinecraftAgent 配置

只放"该游戏特有"的配置（其它公用依赖经构造器注入，不走配置）。
默认值即可构造——不连真实 Minecraft 世界也可启动（空闲零消耗，无副作用）。
"""

from __future__ import annotations


from pydantic import Field

from src.modules.config.schemas.base import BaseConfig
from src.modules.context import ContextBudgetConfig
from src.modules.mcp.config import McpServerConfig

#: 游戏 Mod MCP 服务的默认端点（MaiCraft 本机默认端口 8766）
DEFAULT_MAICRAFT_MCP_URL = "http://127.0.0.1:8766/mcp"

# 游戏决策使用独立用途。
MINECRAFT_PROFILE = "minecraft"
# 生物名册落库时的游戏标识（与发出的游戏事件同一个）
_GAME = "minecraft"


class MinecraftContextConfig(ContextBudgetConfig):
    """按模型窗口和本地预算，在发请求前按完整调用组移出旧记录。"""

    window_ratio: float = Field(
        default=0.5,
        gt=0.0,
        le=1.0,
        title="窗口占比",
        # 子类重声明不继承基类 FieldInfo（Pydantic v2），描述须就地重写
        description="预算占模型上下文窗口的比例",
    )
    max_tokens: int = Field(
        default=0,
        ge=0,
        title="预算上限",
        description="请求预算上限，计入工具声明与当前状态消息；0 表示不封顶，预算按窗口比例",
    )
    prepare_ratio: float = Field(
        default=0.7,
        gt=0.0,
        le=1.0,
        title="提前整理线",
        description="达到这一比例后优先移出较早的完整调用组",
    )
    target_ratio: float = Field(
        default=0.6,
        gt=0.0,
        lt=1.0,
        title="整理后回落线",
        description="移出较早的调用组后回落到的预算比例",
    )
    recent_turns: int = Field(
        default=6,
        ge=1,
        le=20,
        title="保留近期轮数",
        description="整理时优先保留的最近调用组数",
        json_schema_extra={"x-ui-advanced": True},
    )

    doc_exempt_max_tokens: int = Field(
        default=100_000,
        ge=0,
        title="说明书豁免上限",
        description="保留开局资料和最近查阅的静态文档。同一文档只保留最新一份，超过上限从最早查阅的文档开始移出。0 表示不额外保留。",
        json_schema_extra={"x-ui-advanced": True},
    )


class MinecraftPictureConfig(BaseConfig):
    """游戏 Agent 看画面（observe 的 picture 视图）的额度：一张图一两百 KB，看多了费钱也拖慢。

    超了额度不调 Mod，直接回一句改用结构化数据；Mod 自己只管同时一张、至少隔 1 秒。
    发给模型的画面（主动看与行动步画面都算）超过本段的最宽像素时，发送前等比缩小。
    """

    max_per_task: int = Field(
        default=6,
        ge=0,
        title="每个任务最多看几次",
        description="同一个委派任务里最多看几次画面（0 = 不让看）；超了直接回一句改用结构化数据，不调 Mod",
    )
    min_interval_ms: int = Field(
        default=10_000,
        ge=0,
        title="两次至少隔多久",
        description="两次看画面之间至少隔多久（毫秒）；不够就先用结构化数据",
        json_schema_extra={"x-ui-advanced": True},
    )
    max_width: int = Field(
        default=960,
        ge=320,
        le=7680,
        title="画面最宽像素",
        description="发给模型的画面最宽多少像素，超过就在发送前等比缩小（像素越少，模型读这张图的 token 越少）",
    )


class MinecraftStepPictureConfig(BaseConfig):
    """行动步画面：每个行动步推理请求前自动拍一张当前视角挂进易逝图。

    模型主动看画面（observe 的 picture 视图）的额度另算，不在此列；
    拍不成时重挂最近拍成的一张并注明可能过时，绝不打断行动循环。
    """

    enabled: bool = Field(
        default=True,
        title="启用行动步画面",
        description=(
            "每个行动步请求前自动拍一张当前视角画面给模型看一眼；"
            "模型主动看画面（observe 的 picture 视图）的额度另算，不在此列"
        ),
    )
    min_interval_ms: int = Field(
        default=1500,
        ge=0,
        title="自动拍图最小间隔",
        description="两次自动拍图尝试至少间隔多久（毫秒）；间隔内的行动步复用最近一张画面并注明可能过时",
        json_schema_extra={"x-ui-advanced": True},
    )
    max_consecutive_failures: int = Field(
        default=24,
        ge=0,
        title="连续失败停拍上限",
        description="自动拍图连续失败这么多次后，本任务内不再自动拍（成功一次就重新计数；0 表示连续失败也不停）",
        json_schema_extra={"x-ui-advanced": True},
    )
    busy_backoff_ms: int = Field(
        default=5000,
        ge=0,
        title="相机忙退避",
        description="Mod 回相机忙/限频后隔多久再自动拍（毫秒）；期间步骤复用最近画面，不每一步重试",
        json_schema_extra={"x-ui-advanced": True},
    )
    max_stale_frame_age_ms: int = Field(
        default=120000,
        ge=0,
        title="旧画面最长复用时间",
        description="最近拍成的自动画面超过这个年龄后不再复用挂载，避免把很旧的画面当现场",
        json_schema_extra={"x-ui-advanced": True},
    )


class MinecraftDrawingBuilderConfig(BaseConfig):
    """后台建筑图纸生成（minecraft_drawing 工具）。

    主模型调 minecraft_drawing 委派画图：后台用 minecraft_builder 档生成 drawing JSON，
    发 Mod design create 校验收档，成功/失败都以 [系统] 通知回主模型。
    """

    enabled: bool = Field(
        default=True,
        title="启用图纸工具",
        description="关闭后 minecraft_drawing 不进模型工具列表",
    )
    max_validation_retries: int = Field(
        default=3,
        ge=0,
        title="校验重试上限",
        description="图纸被 Mod 校验拒绝后带着错误重画的最多次数",
        json_schema_extra={"x-ui-advanced": True},
    )


class MinecraftIdleTodoNudgeConfig(BaseConfig):
    """主控态无在跑主目标时的待办提醒配置。

    自主主控期若连续一段时间没有在跑的主目标且游戏侧待办仍有未完成项，
    按冷却间隔注入一条中性事实提醒，只陈述当前状态与未完成条目，不指定顺序也不自动转目标。
    """

    threshold_ms: int = Field(
        default=180_000,
        ge=0,
        title="触发阈值",
        description=(
            "主控态没有在跑的主目标且待办清单仍有未完成项，持续达到该时长（毫秒）后注入中性提醒；0 表示关闭该提醒"
        ),
        json_schema_extra={"x-ui-advanced": True},
    )
    cooldown_ms: int = Field(
        default=300_000,
        ge=0,
        title="提醒冷却",
        description="两次待办提醒之间的最小间隔（毫秒），避免持续空闲时每步刷屏",
        json_schema_extra={"x-ui-advanced": True},
    )


class MinecraftProblemFeedbackPushConfig(BaseConfig):
    """问题反馈推送的配置（开发群自动推；GitHub issue 由人起草、不需要配置）。"""

    maigo_group: str = Field(
        default="",
        title="开发群频道",
        description="问题反馈推送发往哪个 MaiGO 群——填 infra.toml 的 [[maigo_sync.channels]] 里登记过的频道别名（如 dev）；留空则不往群里推送",
    )


class MinecraftProblemFeedbackConfig(BaseConfig):
    """问题反馈（minecraft_problem_feedback 工具）。

    麦麦遇到工具或能力层面的问题时自己调这个工具记下来：她填三项（类型、想做成什么、
    实际怎样），程序自动附上证据存进本地表并发一个事件，供运营者在管理后台查看。
    是否往开发群推送由 ``push.maigo_group`` 决定。
    """

    enabled: bool = Field(
        default=True,
        title="启用问题反馈工具",
        description="关闭后 minecraft_problem_feedback 不进模型工具列表",
    )
    push: MinecraftProblemFeedbackPushConfig = Field(
        default_factory=MinecraftProblemFeedbackPushConfig,
        title="问题反馈推送",
        description="问题反馈推送（她记的记录往开发群自动推；GitHub issue 由人起草，不需要配置）",
    )


class MinecraftConfig(BaseConfig):
    """MinecraftAgent 运行时配置

    Attributes:
        mcp: Agent 私有 MCP server 配置（位置即归属）。enabled=true 时
            _on_start 装配 McpToolProvider 并以逐工具可见名单（
            fail-closed）注册进 ToolRegistry；false 时不装配（Agent 命令
            驱动，MCP 不可用即降级）。
        events_wait_ms: 一次读事件流最多等多久；没有新事件就空手返回再等下一次。跟踪后台目标的读取
            与两个附属采集器（身体事件流、聊天流）共用。
        events_retry_interval_ms: 附属采集器连不上 Mod 或读失败后，隔多久重试（按倍数退避，最长 60 秒）。
        picture: 看画面的额度（每个任务最多几次、两次至少隔多久）。
        step_picture: 行动步画面（每个行动步请求前自动拍一张当前视角，不占看画面额度）。
        idle_todo_nudge: 主控态无在跑主目标且待办有未完成项时的中性事实提醒阈值与冷却。
        problem_feedback: 问题反馈（minecraft_problem_feedback 工具的开关，及问题反馈推送的开发群频道）。
    """

    context: MinecraftContextConfig = Field(
        default_factory=MinecraftContextConfig,
        title="上下文预算",
        description="游戏任务时带给模型的上下文体积预算（超出部分按完整调用组移出，原文可分页查回）",
    )
    events_wait_ms: int = Field(
        default=25_000,
        ge=1000,
        le=55_000,
        title="事件等待",
        description="一次读游戏事件流最多等多久（毫秒；跟踪后台目标与附属采集器共用，MaiCraft 上限 60 秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    events_retry_interval_ms: int = Field(
        default=5000,
        ge=200,
        title="事件重试间隔",
        description="身体事件流、聊天流连不上 Mod 或读失败后的重试间隔（毫秒，逐次加长到最长 60 秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    commentary_guard_window_ms: int = Field(
        default=2000,
        ge=0,
        title="解说前提守卫暂扣窗",
        description="世界操作目标刚下达后的瞬态暂扣窗（毫秒），窗内提交普通解说会被守卫拒回以防结果尚未落稳；"
        "辅助能力、纠偏、突发高优及收到静默提醒后的首次解说豁免本窗口",
        json_schema_extra={"x-ui-advanced": True},
    )
    mcp: McpServerConfig = Field(
        default_factory=lambda: McpServerConfig(url=DEFAULT_MAICRAFT_MCP_URL),
        title="MCP 连接",
        description="连接游戏 Mod 的 MCP 服务地址（关闭后 Agent 降级运行）",
    )
    picture: MinecraftPictureConfig = Field(
        default_factory=MinecraftPictureConfig,
        title="看画面",
        description="游戏 Agent 看画面的次数与间隔（默认每个任务最多 6 次、两次至少隔 10 秒），画面最宽像素也在此段",
    )
    step_picture: MinecraftStepPictureConfig = Field(
        default_factory=MinecraftStepPictureConfig,
        title="行动步画面",
        description="每个行动步请求前自动拍一张当前视角画面（不占看画面额度）",
    )
    drawing_builder: MinecraftDrawingBuilderConfig = Field(
        default_factory=MinecraftDrawingBuilderConfig,
        title="图纸生成",
        description="后台建筑图纸生成（minecraft_drawing 工具，用 minecraft_builder 档画图）",
    )
    idle_todo_nudge: MinecraftIdleTodoNudgeConfig = Field(
        default_factory=MinecraftIdleTodoNudgeConfig,
        title="空闲待办提醒",
        description="主控态长时间无在跑主目标且待办有未完成项时的中性事实提醒阈值与冷却",
        json_schema_extra={"x-ui-type": "object", "x-ui-advanced": True},
    )
    problem_feedback: MinecraftProblemFeedbackConfig = Field(
        default_factory=MinecraftProblemFeedbackConfig,
        title="问题反馈",
        description="问题反馈（minecraft_problem_feedback 工具：她把工具或能力层面的问题记下来给开发者看）",
    )


__all__ = [
    "MinecraftConfig",
    "MinecraftContextConfig",
    "MinecraftDrawingBuilderConfig",
    "MinecraftIdleTodoNudgeConfig",
    "MinecraftPictureConfig",
    "MinecraftProblemFeedbackConfig",
    "MinecraftProblemFeedbackPushConfig",
    "MinecraftStepPictureConfig",
]
