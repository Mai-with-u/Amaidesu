"""面捕合成器调参（TOML 段位：avatar.toml 顶层 ``[tracking]``）

面捕合成器是形象模块的共享部件（和口型分析器同级），调参与具体平台无关；
平台自己的换算校准（某个输入值在模型上算"正常睁眼"）写在各平台段里。
"""

from __future__ import annotations

from typing import Dict

from pydantic import Field, field_validator

from src.modules.config.schemas.base import BaseConfig

from .body import DEFAULT_STANCES, STANCES, check_stance_map
from .expression import check_recipe_overrides


class TrackingConfig(BaseConfig):
    """面捕合成器调参"""

    enabled: bool = Field(
        title="是否启用面捕合成器",
        default=True,
        description="关闭后形象不再被逐帧驱动：不眨眼、不动、发言也不带表情",
    )
    tick_hz: int = Field(
        title="每秒帧数",
        default=30,
        ge=5,
        le=60,
        description="每秒算几帧并发给平台；超过平台自身的渲染帧率没有意义（VTS 每渲染一帧才处理一次注入，常见约 30 帧/秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    rest_smile: float = Field(
        title="静止时的嘴角",
        default=0.1,
        ge=-1.0,
        le=1.0,
        description="人设基线：不说话、没有表情时嘴角的位置（0 = 中性，正数微笑，负数下垂）",
    )
    head_wander_enabled: bool = Field(
        title="是否启用头部微动",
        default=True,
        description="没有动作时头部按不规则节奏轻微晃动，形象不僵硬",
    )
    head_wander_deg: float = Field(
        title="头部微动幅度",
        default=2.5,
        ge=0.0,
        le=15.0,
        description="头部微动的最大角度（度）",
        json_schema_extra={"x-ui-advanced": True},
    )
    blink_enabled: bool = Field(title="是否自动眨眼", default=True, description="按状态变化的频率自动眨眼")
    blink_per_min_idle: float = Field(
        title="空闲时每分钟眨眼次数",
        default=15.0,
        ge=1.0,
        le=60.0,
        description="不说话时的平均眨眼频率（真人安静时约 17 次/分）",
        json_schema_extra={"x-ui-advanced": True},
    )
    blink_per_min_speaking: float = Field(
        title="说话时每分钟眨眼次数",
        default=24.0,
        ge=1.0,
        le=60.0,
        description="说话时的平均眨眼频率（真人交谈时约 26 次/分）",
        json_schema_extra={"x-ui-advanced": True},
    )
    gaze_enabled: bool = Field(
        title="是否启用眼神微动",
        default=True,
        description="盯着镜头时眼球有细小跳动，偶尔瞥向别处再看回来",
    )
    blink_per_min_reading: float = Field(
        title="读弹幕时每分钟眨眼次数",
        default=6.0,
        ge=1.0,
        le=60.0,
        description="读弹幕时的平均眨眼频率（真人阅读时约 4.5 次/分，明显少于平时）",
        json_schema_extra={"x-ui-advanced": True},
    )
    camera_gaze_x: float = Field(
        title="镜头方向（左右）",
        default=0.0,
        ge=-1.0,
        le=1.0,
        description="看镜头时视线的左右位置（-1~1，正方向与头部左右转同号）；镜头或观众视线不在形象正前方时调",
    )
    camera_gaze_y: float = Field(
        title="镜头方向（上下）",
        default=0.0,
        ge=-1.0,
        le=1.0,
        description="看镜头时视线的上下位置（-1~1，正数向上）",
    )
    chat_gaze_x: float = Field(
        title="弹幕区方向（左右）",
        default=0.45,
        ge=-1.0,
        le=1.0,
        description="看弹幕时视线的左右位置（-1~1，正方向与头部左右转同号）；按直播画面里弹幕区相对形象的位置调",
    )
    chat_gaze_y: float = Field(
        title="弹幕区方向（上下）",
        default=-0.35,
        ge=-1.0,
        le=1.0,
        description="看弹幕时视线的上下位置（-1~1，正数向上）",
    )
    thinking_gaze_enabled: bool = Field(
        title="思考时是否移开视线",
        default=True,
        description="主播在想下一句时视线移开、眉心微紧（真人思考时会避开视觉刺激）；刚来过弹幕就先读弹幕再想",
    )
    thinking_gaze_x: float = Field(
        title="思考时望向（左右）",
        default=0.4,
        ge=-1.0,
        le=1.0,
        description="思考时视线落点的左右位置（-1~1）；落点在它附近 ±0.1 内隔几秒挪一挪",
    )
    thinking_gaze_y: float = Field(
        title="思考时望向（上下）",
        default=0.25,
        ge=-1.0,
        le=1.0,
        description="思考时视线落点的上下位置（-1~1，正数向上；真人思考时多望向侧上方）",
    )
    thinking_gaze_mirror: bool = Field(
        title="思考时两侧都会看",
        default=True,
        description="开着时左右两侧随机换着看（大多留在同一侧）；关掉就只看上面设的那一侧，比如另一侧是游戏画面",
    )
    head_follow_deg: float = Field(
        title="头跟着视线转多少",
        default=8.0,
        ge=0.0,
        le=20.0,
        description="视线偏到边上（±1）时头部跟着转的角度（度）；头比眼睛慢半拍跟过去",
        json_schema_extra={"x-ui-advanced": True},
    )
    reading_ms: int = Field(
        title="回应前读弹幕多久",
        default=2000,
        ge=0,
        le=10_000,
        description="开始思考前几秒内来过弹幕时，先看着弹幕区读这么久再移开视线（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    room_reactions_enabled: bool = Field(
        title="是否对直播间消息做反应",
        default=True,
        description="弹幕到达时瞥一眼弹幕区；礼物、SC、上舰时再眼睛一亮",
    )
    game_reactions_enabled: bool = Field(
        title="是否对游戏事件做反应",
        default=True,
        description='游戏里有重大进展时眼睛一亮，需要关注时"诶？"一下，出错时皱眉一缩（比开口说话先到）',
    )
    speech_nods_enabled: bool = Field(
        title="说话时是否随韵律点头",
        default=True,
        description="说话时在音节起点轻点头、短语开头偶尔挑眉，说完有时点一下头",
    )
    expression_linger_ms: int = Field(
        title="表情句末停留",
        default=1500,
        ge=0,
        le=10_000,
        description="一句话播完后表情再停留多久才开始回落（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    expression_min_dwell_ms: int = Field(
        title="表情最短停留",
        default=1500,
        ge=0,
        le=10_000,
        description="换上一个表情后至少停留多久才换下一个（毫秒；惊、怕这类强情绪不受限）",
        json_schema_extra={"x-ui-advanced": True},
    )
    expression_tool_hold_ms: int = Field(
        title="工具设表情的保持时长",
        default=6000,
        ge=500,
        le=60_000,
        description="主播调工具设置的表情保持多久后回落（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    intensity_floor: float = Field(
        title="表情强度下限",
        default=0.15,
        ge=0.0,
        le=1.0,
        description="表情强度压缩：实际幅度 = 下限 + 系数 × 给定强度（说话时的表情多数是淡的）",
        json_schema_extra={"x-ui-advanced": True},
    )
    intensity_gain: float = Field(
        title="表情强度系数",
        default=0.65,
        ge=0.0,
        le=1.0,
        description="表情强度压缩的系数（下限 + 系数 = 满强度时的实际幅度）",
        json_schema_extra={"x-ui-advanced": True},
    )
    tone_modulation: float = Field(
        title="语气调制深度",
        default=0.5,
        ge=0.0,
        le=1.0,
        description="说话时表情幅度随语气能量（从播放音频算的响度起伏位置）浮动：语气扬起处放足、"
        "平淡处收敛，该值是平淡处压低幅度的最大比例（0.5 = 平淡处最低压到一半）；0 = 不调制，"
        "系数平滑跟手，口型信号停了就放足",
    )
    speech_base_face: float = Field(
        title="投入说话底脸幅度",
        default=0.5,
        ge=0.0,
        le=1.0,
        description="说话期间叠加的非情绪底脸（眉微抬、眼略睁、嘴角略上）的幅度：0 = 关掉，1 = 全量"
        "（眉约 0.15、眼约 0.12、嘴角约 0.15）",
    )
    mood_enabled: bool = Field(
        title="是否启用心情",
        default=True,
        description="连着几句开心的话后静止时也带着笑、打累了动作会慢下来：表情会慢慢累积成心情，心情给身体一个底色",
    )
    mood_half_life_ms: int = Field(
        title="心情回落半衰期",
        default=90_000,
        ge=5_000,
        le=1_800_000,
        description="没有新刺激时心情回到人设基线的快慢：过这么久回落一半（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    mood_gain: float = Field(
        title="心情累积系数",
        default=0.35,
        ge=0.0,
        le=1.0,
        description="每个表情推动心情的幅度（越大越容易被一两句话带动）",
        json_schema_extra={"x-ui-advanced": True},
    )
    speech_ms_per_char: int = Field(
        title="无语音时每字时长",
        default=220,
        ge=50,
        le=1000,
        description="没开 TTS 时按字数估算一句话说多久（毫秒/字），表情据此保持",
        json_schema_extra={"x-ui-advanced": True},
    )
    recipes: Dict[str, Dict[str, float]] = Field(
        title="表情配方覆盖",
        default_factory=dict,
        description=(
            "按人设改某个情绪的表演配方：写了哪个情绪，就整份替换它满强度时各通道的偏移"
            "（浮现快慢不变），motion 是头部微动幅度倍数；没写的情绪用默认配方。"
            "一般在形象调校页里看着效果调好再保存，不用手写"
        ),
        json_schema_extra={"x-ui-type": "object", "x-ui-advanced": True},
    )

    body_enabled: bool = Field(
        title="是否启用身体动作",
        default=True,
        description="站姿跟着情绪换、说话时偶尔摇身体或仰头笑、收到礼物挥手；平台没有对应动作的自动跳过",
    )
    body_stance_settle_ms: int = Field(
        title="换站姿前情绪要持续多久",
        default=2500,
        ge=0,
        le=30_000,
        description="主表情保持这么久才换对应站姿，一句话里一闪而过的情绪不换（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_stance_hold_ms: int = Field(
        title="站姿最短停留",
        default=8000,
        ge=0,
        le=60_000,
        description="换上一个站姿后至少保持多久才换下一个（毫秒；想完开口放下思考站姿不受限）",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_stance_return_ms: int = Field(
        title="回普通站姿前等多久",
        default=6000,
        ge=0,
        le=60_000,
        description="情绪回到平静后再过这么久回普通站姿（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_think_after_ms: int = Field(
        title="想多久摆思考站姿",
        default=3000,
        ge=0,
        le=60_000,
        description="Planner 想下一步超过这么久才摆思考站姿（毫秒）；想得快时身体不动",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_sway_gap_ms: int = Field(
        title="说话时摇身体的间隔",
        default=8000,
        ge=1000,
        le=120_000,
        description="说话时在短语开头左右摇一下身体，两次至少隔这么久（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_laugh_gap_ms: int = Field(
        title="开心时仰头笑的间隔",
        default=12000,
        ge=1000,
        le=120_000,
        description="开心、兴奋地说话时在短语开头仰头笑一下，两次至少隔这么久（毫秒）",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_gesture_gap_ms: int = Field(
        title="同一手势的最短间隔",
        default=10_000,
        ge=0,
        le=120_000,
        description="礼物挥手这类由事件触发的手势，同一种至少隔这么久（毫秒；主播点名的不受限）",
        json_schema_extra={"x-ui-advanced": True},
    )
    body_stances: Dict[str, str] = Field(
        title="情绪对应的站姿",
        default_factory=lambda: dict(DEFAULT_STANCES),
        description=(
            "每个情绪换成哪个站姿；thinking 是 Planner 想得久时的站姿。站姿名："
            + "、".join(f"{name}（{desc}）" for name, desc in STANCES.items())
            + "。删掉某个情绪就是这个情绪不换站姿"
        ),
        json_schema_extra={"x-ui-type": "object", "x-ui-advanced": True},
    )

    @field_validator("recipes")
    @classmethod
    def _check_recipes(cls, value: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
        check_recipe_overrides(value)
        return value

    @field_validator("body_stances")
    @classmethod
    def _check_body_stances(cls, value: Dict[str, str]) -> Dict[str, str]:
        check_stance_map(value)
        return value


__all__ = ["TrackingConfig"]
