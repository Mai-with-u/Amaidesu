"""基础设施配置根模型（config/infra.toml）

聚合一切支撑设施段：TTS / 字幕 / 事件 / 拦截器 / 面板 / 日志 /
模拟直播间。段名与键名保持既有形态——文件重组不改键。
（口型分析共享件段已迁往 avatar.toml ``[avatar.lipsync]``。）
"""

from typing import Any

from pydantic import Field

from src.modules.config.core_schemas import (
    AgentSupervisorConfig,
    DashboardConfig,
    DiagnosticsConfig,
    EventHistoryConfig,
    SubtitleInfraConfig,
    TTSConfig,
)
from src.modules.config.file_meta import FileMetaConfig
from src.modules.config.schemas.base import BaseConfig
from src.modules.config.schemas.logging import LoggingConfig
from src.modules.clipping.config_schema import ClippingConfigSchema
from src.modules.maibot_sync.config_schema import MaiBotSyncConfigSchema
from src.modules.maigo_sync.config_schema import MaiGOSyncConfigSchema
from src.modules.simulator.config_schema import SimulatorConfigSchema


class PreliveConfigSchema(BaseConfig):
    """开播前候场倒计时与直播中临时维护（``infra.toml [prelive]``）。

    候场是一段可选的准备阶段：先不建正式场次（不落库、主播静默），在倒计时里
    预热组件、同步 MaiGO、让副屏去群里喊人，到点再切正式场景开播。直播中遇到
    LLM 卡住、游戏崩溃等临时故障时，可随时切到维护场景处理，处理完再回来。
    """

    enabled: bool = Field(
        default=True,
        title="启用候场倒计时",
        description="开播前是否允许先进入候场倒计时；关闭后只能直接开播",
    )
    default_duration_ms: int = Field(
        default=300_000,
        ge=30_000,
        le=3_600_000,
        title="默认倒计时",
        description="开播引导里默认的候场倒计时时长（毫秒）",
    )
    stream_url: str = Field(
        default="",
        title="直播间地址",
        description="随候场同步给 MaiGO 与其他端的观众直播间地址；留空时若配置了 B 站采集器的房间号则自动拼接",
    )
    switch_countdown_scene: bool = Field(
        default=True,
        title="候场切场景",
        description="进入候场时是否自动切到 tools.toml 标注的候场倒计时场景",
    )
    switch_live_scene: bool = Field(
        default=True,
        title="开播切场景",
        description="倒计时结束或维护结束、正式恢复直播时是否自动切到正式直播场景",
    )
    switch_maintenance_scene: bool = Field(
        default=True,
        title="维护切场景",
        description="进入维护时是否自动切到 tools.toml 标注的维护场景",
    )


class InfraRootConfig(BaseConfig):
    """基础设施配置根（对应 ``config/infra.toml`` 文件）

    段树：
    - ``[meta]``        — 文件元数据（结构版本，只读）
    - ``[tts]``         — TTS 基础设施（开关/目标引擎/队列/超时 + 引擎子段）
    - ``[subtitle]``    — 字幕基础设施
    - ``[events]``      — EventBus 事件历史
    - ``[interceptors]`` — 事件拦截器配置（动态键）
    - ``[dashboard]``   — Web Dashboard
    - ``[agent_supervisor]`` — Agent 心跳与自动重建（守护）
    - ``[logging]``     — 日志
    - ``[diagnostics]`` — 本地诊断记录落盘（LLM 正文/事件流/TTS 记录）
    - ``[simulator]``   — 模拟直播间
    - ``[maibot_sync]`` — 直播近况同步给 MaiBot 适配器插件
    - ``[maigo_sync]`` — 跨端记忆与生活流交换中心（MaiGO）
    - ``[prelive]``    — 开播前候场倒计时与直播中临时维护
    - ``[clipping]``    — 直播自动切片（录播目录/ffmpeg 路径/输出目录）
    """

    __file_name__ = "infra.toml"
    __section_label__ = "基础设施"

    meta: FileMetaConfig = Field(default_factory=FileMetaConfig, title="文件元数据", description="文件元数据")
    tts: TTSConfig = Field(
        default_factory=TTSConfig,
        title="TTS 配置",
        description="TTS 基础设施配置（开关/目标引擎/队列/超时 + 引擎子段）",
    )
    subtitle: SubtitleInfraConfig = Field(
        default_factory=SubtitleInfraConfig,
        title="字幕配置",
        description="字幕基础设施配置（开关/后端列表 + tk_gui 子段）",
    )
    events: EventHistoryConfig = Field(
        default_factory=EventHistoryConfig, title="事件历史", description="事件历史记录配置"
    )
    interceptors: dict[str, Any] = Field(
        default_factory=lambda: {
            "rate_limit": {
                "enabled": True,
                "global_rate_limit": 100,
                "user_rate_limit": 10,
                "window_size": 60,
            },
            "similar_filter": {
                "enabled": True,
                "similarity_threshold": 0.85,
                "time_window": 5.0,
                "min_text_length": 3,
                "cross_user_filter": True,
            },
        },
        title="事件拦截器",
        description="事件拦截器配置（动态键，如 rate_limit / similar_filter）",
    )
    agent_supervisor: AgentSupervisorConfig = Field(
        default_factory=AgentSupervisorConfig,
        title="Agent 守护",
        description="Agent 心跳与自动重建（守护）配置（间隔/判死阈值/重建风暴保护）",
    )
    dashboard: DashboardConfig = Field(
        default_factory=DashboardConfig, title="Dashboard 配置", description="Dashboard 配置"
    )
    logging: LoggingConfig = Field(default_factory=LoggingConfig, title="日志配置", description="日志配置")
    diagnostics: DiagnosticsConfig = Field(
        default_factory=DiagnosticsConfig,
        title="诊断记录",
        description="本地诊断记录落盘（LLM 请求正文/事件流/TTS 合成记录，logs/ 平铺子目录）",
    )
    simulator: SimulatorConfigSchema = Field(
        default_factory=SimulatorConfigSchema,
        title="模拟直播间配置",
        description="模拟直播间配置（人设/礼物数据位于 SQLite 的 sim_personas/sim_gifts 表）",
    )
    # clipping 与 maigo_sync 段均插在 maibot_sync 之前：生成文件里 [maibot_sync] 保持最后一个段
    # （tests/config/test_memory_retire_migration.py 的种子按"文件尾=该段"追加键）
    clipping: ClippingConfigSchema = Field(
        default_factory=ClippingConfigSchema,
        title="直播切片",
        description="下播后 AI 基于场次时间线提议切片时段，运营在 WebUI 微调后调用本机 ffmpeg 切出片段",
    )
    maigo_sync: MaiGOSyncConfigSchema = Field(
        default_factory=MaiGOSyncConfigSchema,
        title="MaiGO 跨端同步",
        description="连接 MaiGO（跨端记忆与消息中转服务），开播签出简报/话头/熟人映射，下播回推整理成品",
    )
    prelive: PreliveConfigSchema = Field(
        default_factory=PreliveConfigSchema,
        title="候场倒计时",
        description="开播前候场倒计时与直播中临时维护（组件预热、MaiGO 预同步、OBS 场景切换）",
    )
    maibot_sync: MaiBotSyncConfigSchema = Field(
        default_factory=MaiBotSyncConfigSchema,
        title="MaiBot 近况同步",
        description="把开播、换环节、收播与场次档案推给 MaiBot 适配器插件（MaiBot-Amaidesu-Adapter）",
    )


__all__ = ["AgentSupervisorConfig", "InfraRootConfig"]
