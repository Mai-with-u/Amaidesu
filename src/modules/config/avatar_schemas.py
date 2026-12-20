"""Avatar 配置 Schema 定义

定义 ``config/avatar.toml`` 的 Pydantic 聚合模型——avatar 相关配置统一放在这一个文件。

段树结构（avatar.toml 顶层，本文件根类 ``AvatarRootConfig`` 的字段即
文件顶层段）::

    [platform]
    enabled = ["vts"]

    [platform.vts]
    vts_host = "localhost"
    vts_port = 8001
    # ...（VTSProvider.ConfigSchema 字段直接铺键）

    [lipsync]
    enabled = true
    # ...（口型分析共享件调参）

    [tracking]
    enabled = true
    # ...（面捕合成器调参：帧率、眨眼、头部微动、表情起落）

项目文档为避免与其他文件的段名混淆，提到 avatar.toml 的段时带文件名
作前缀记作 ``[avatar.platform]`` / ``[avatar.lipsync]`` 等——前缀只是
文档写法，TOML 文件里与上面的结构一致，没有 ``[avatar]`` 这一层。

结构规则：
- ``platform`` 组段放 ``enabled`` 启用名单（对齐 agents/collectors 域根
  名单约定）；成员段直接铺参数键——没有 tools.toml 动态键机制的
  ``.config`` 中间层，段位即归属；
- 成员段 typed 引用各平台包内 ConfigSchema（静态命名段，平台名封闭
  四值：vts / warudo / vrchat / expression_sheet，与代码目录
  ``src/modules/avatar/platform/`` 镜像）；包内 Schema 是字段与默认值的唯一权威；
- ``lipsync``、``tracking`` 与 ``platform`` 平级（口型分析、面捕合成器两个共享件，
  非平台成员）；将来 avatar 新部件 = 新的同级段，以部件本名命名。
"""

from __future__ import annotations

from typing import List

from pydantic import ConfigDict, Field

from src.modules.avatar.lipsync import LipSyncConfig
from src.modules.avatar.platform.expression_sheet.expression_sheet_provider import ExpressionSheetProvider
from src.modules.avatar.platform.vrchat.vrchat_provider import VRChatProvider
from src.modules.avatar.platform.vts.vts_provider import VTSProvider
from src.modules.avatar.platform.warudo.warudo_provider import WarudoProvider
from src.modules.avatar.tracking import TrackingConfig
from src.modules.config.file_meta import FileMetaConfig
from src.modules.config.schemas.base import BaseConfig

# 平台成员名合法清单（与注册表键 ("avatar", <名>) 的提供者位、bootstrap
# 成员表、代码目录三方同源；名单出现表外名字属拼写错误，加载期硬错）
PLATFORM_NAMES: tuple[str, ...] = ("vts", "warudo", "vrchat", "expression_sheet")


class AvatarPlatformConfig(BaseConfig):
    """虚拟形象平台组段（``[avatar.platform]``）

    ``enabled`` 名单管哪些平台参与装配；成员段缺省 = 该平台以全默认
    配置待命（写回补出），段存在但不在名单 = 声明但不装配。
    ``extra="allow"``：注册表外名字的残留段原样保留（加载分支 warning
    提示人工复核），不静默丢弃用户数据。
    """

    model_config = ConfigDict(extra="allow")

    enabled: List[str] = Field(
        default_factory=lambda: ["vts"],
        title="启用平台名单",
        description="启用的虚拟形象平台名单（合法名：vts / warudo / vrchat / expression_sheet）",
        json_schema_extra={"x-options": list(PLATFORM_NAMES)},
    )
    vts: VTSProvider.ConfigSchema = Field(
        default_factory=VTSProvider.ConfigSchema,
        title="VTS 配置",
        description="VTubeStudio 平台配置（连接 / 面捕驱动的模型校准）",
    )
    warudo: WarudoProvider.ConfigSchema = Field(
        default_factory=WarudoProvider.ConfigSchema,
        title="Warudo 配置",
        description="Warudo 平台配置（WebSocket 连接 / TalkingHead / 动作目录）",
    )
    vrchat: VRChatProvider.ConfigSchema = Field(
        default_factory=VRChatProvider.ConfigSchema,
        title="VRChat 配置",
        description="VRChat 平台配置（OSC 主机与输出端口）",
    )
    expression_sheet: ExpressionSheetProvider.ConfigSchema = Field(
        default_factory=ExpressionSheetProvider.ConfigSchema,
        title="表情差分配置",
        description="表情差分图平台配置（差分图片目录）",
    )


class AvatarRootConfig(BaseConfig):
    """Avatar 配置根类（对应 ``config/avatar.toml`` 文件）"""

    __file_name__ = "avatar.toml"
    __section_label__ = "虚拟形象"

    meta: FileMetaConfig = Field(default_factory=FileMetaConfig, title="文件元数据", description="文件元数据")
    platform: AvatarPlatformConfig = Field(
        default_factory=AvatarPlatformConfig,
        title="虚拟形象平台",
        description="虚拟形象平台（启用名单 + 各平台成员段）",
    )
    lipsync: LipSyncConfig = Field(
        default_factory=LipSyncConfig,
        title="口型同步配置",
        description="口型分析共享件调参（平台无关，分接 TTS 播放音频）",
    )
    tracking: TrackingConfig = Field(
        default_factory=TrackingConfig,
        title="面捕合成器",
        description="逐帧驱动形象的共享件调参（帧率 / 眨眼 / 头部微动 / 表情起落；平台无关）",
    )


__all__ = [
    "PLATFORM_NAMES",
    "AvatarPlatformConfig",
    "AvatarRootConfig",
]
