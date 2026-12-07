"""跨端记忆与生活流交换（MaiGO）配置契约（infra.toml ``[maigo_sync]``）。"""

from __future__ import annotations

from typing import Dict, List

from pydantic import Field, field_validator, model_validator

from src.modules.config.schemas.base import BaseConfig


class GroupChannelConfig(BaseConfig):
    """播中主动发群的目标频道名录条目（infra.toml ``[[maigo_sync.channels]]``）。

    直播端只认自己好记的别名，真实群标识只出现在用户自己的配置文件里，
    代码、工具说明与提示词都不必知道任何具体群，别名与用途都由这里给出。
    """

    id: str = Field(
        title="频道别名",
        description="给直播端用的稳定别名（如 dev / fans），调用主动发群工具时填这个",
    )
    target: str = Field(
        title="群标识",
        description=(
            "副屏适配器白名单里的群标识，必须与白名单里的写法完全一致；"
            "建议填群标识而不是群名，因为适配器对群名走子串匹配，容易撞到名字相近的别的群"
        ),
    )
    purpose: str = Field(
        default="",
        title="用途说明",
        description="这个频道用来发什么（如「开发反馈」「日常分享」），会原样写进工具说明供直播端判断该发哪个",
    )

    @field_validator("id", "target")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        """别名与群标识去首尾空白后不能为空：空条目既查不到也发不出去。"""
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("id 与 target 不能为空")
        return cleaned


class MaiGOSyncConfigSchema(BaseConfig):
    """连接 MaiGO 跨端记忆交换服务的配置。

    默认关闭；空串表示未配置服务端地址。启用后在正式场开播签出今日跨端简报、
    鲜活话头与熟人映射，下播完成本地整理后将本场档案与承诺变更签入回推。
    """

    enabled: bool = Field(
        default=False,
        title="是否启用",
        description="是否启用 MaiGO 跨端记忆与生活流同步",
    )
    url: str = Field(
        default="",
        title="服务端地址",
        description="MaiGO HTTP 服务根地址（如 http://127.0.0.1:8768）；空串表示未设置",
    )
    token: str = Field(
        default="",
        title="访问令牌",
        description="与 MaiGO server.auth_token 一致的 Bearer 令牌；本机未开启鉴权时可留空",
    )
    branch_id: str = Field(
        default="amaidesu",
        title="分支标识",
        description="向 MaiGO 自报的稳定分支标识（默认 amaidesu）",
    )
    heartbeat_interval_ms: int = Field(
        default=20_000,
        ge=5_000,
        title="心跳间隔",
        description="直播期间向 MaiGO 上报在播状态、实时近况、已选话头与补拉跨端信令的间隔（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    sse_enabled: bool = Field(
        default=True,
        title="启用 SSE 实时推送",
        description="开播期间是否挂接 MaiGO SSE 通知流以秒级接收副屏托付事项（断线自动重连并由心跳兜底）",
        json_schema_extra={"x-ui-advanced": True},
    )
    expose_tools: bool = Field(
        default=True,
        title="暴露跨端实时工具",
        description="是否向主播与当前主控游戏暴露跨端结单、主动发群与查看副屏动态工具",
    )
    request_timeout_ms: int = Field(
        default=5_000,
        ge=500,
        title="请求超时",
        description="单次签出、心跳与签入请求的超时上限（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    inject_topic_cards: bool = Field(
        default=True,
        title="注入跨端话头卡",
        description="开播签出时是否将 MaiGO 鲜活话头合并进本地杂谈话题匣",
    )
    inject_person_cues: bool = Field(
        default=True,
        title="注入跨端熟人线索",
        description="直播间或游戏里命中显式绑定的跨端熟人时，是否在本地线索块补充脱敏近况",
    )
    backfill_on_startup: bool = Field(
        default=True,
        title="首次连通自动回填旧史",
        description="启用且接入服务端后，首次启动是否在后台低速导入近期未同步过的正式场高信噪比记忆",
    )
    backfill_days: int = Field(
        default=30,
        ge=0,
        le=365,
        title="回填历史天数",
        description="首次连通自动回填覆盖最近几天的正式场记忆（0 表示不限天数）",
        json_schema_extra={"x-ui-advanced": True},
    )
    channels: List[GroupChannelConfig] = Field(
        default_factory=list,
        title="主动发群频道名录",
        description=(
            "播中主动发群可选的目标频道清单，每项写别名、群标识与用途；"
            "留空表示不登记任何频道，此时主动发群工具不接受群参数、只能发往副屏默认主互通群"
        ),
    )
    stream_notice_channel: str = Field(
        default="",
        title="开播/下播群通知频道别名",
        description=(
            "填频道名录（channels）里的别名（如 fans），开播与下播时经该群发一条固定模板通知；"
            "留空表示不发。目标群必须已在副屏适配器白名单里"
        ),
    )

    @model_validator(mode="after")
    def _check_unique_channel_ids(self) -> "MaiGOSyncConfigSchema":
        """别名必须互不相同：直播端按别名挑频道，重名时它无从判断该发哪一个。"""
        seen: Dict[str, int] = {}
        for idx, channel in enumerate(self.channels):
            if channel.id in seen:
                raise ValueError(f"channels[{idx}].id 与 channels[{seen[channel.id]}].id 重复：{channel.id}")
            seen[channel.id] = idx
        return self

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        """校验地址前缀并去除尾部多余斜杠，空串表示未设置直接放行。"""
        cleaned = (value or "").strip().rstrip("/")
        if cleaned and not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("url 必须以 http:// 或 https:// 开头")
        return cleaned

    @field_validator("branch_id")
    @classmethod
    def _check_branch_id(cls, value: str) -> str:
        """规范化分支标识，缺省回落为 amaidesu。"""
        cleaned = (value or "").strip().lower()
        return cleaned or "amaidesu"
