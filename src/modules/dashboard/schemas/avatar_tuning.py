"""形象调校 API 响应 Schema

形象调校页（``/api/v1/avatar/tuning``）各端点的响应模型。字段与前端
``dashboard/src/types/avatar.ts`` 的手抄类型一一对应；可调字段的标题、说明、
取值范围在后端取自配置 Schema，这里的模型只描述传输形状。
"""

from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel


class AvatarTuningField(BaseModel):
    """调校页上一个可调字段（标题、说明、范围取自后端配置 Schema）。"""

    key: str
    value: Any
    title: str
    description: str = ""
    type: str = "number"
    # int|float 联合避免把配置 Schema 里的整型边界同化成浮点（前端两者都按 number 消费）
    min: Optional[Union[int, float]] = None
    max: Optional[Union[int, float]] = None
    advanced: bool = False


class AvatarTuningRecipeView(BaseModel):
    """一个情绪的表情配方：默认值、生效值（含人设覆盖）与是否改过。"""

    family: str
    offsets: Dict[str, float]
    motion: float
    default_offsets: Dict[str, float]
    default_motion: float
    overridden: bool


class RecipeKeySpan(BaseModel):
    """配方里能写的一个键与允许的最大偏移量。"""

    key: str
    span: float


class TuningChannel(BaseModel):
    """一个可手动摆姿的通道及其取值范围。"""

    name: str
    min: float
    max: float


class CalibrationDriverView(BaseModel):
    """一个驱动的换算校准项列表。"""

    driver: str
    items: List[AvatarTuningField]


class ActionCatalogEntry(BaseModel):
    """主播可主动发起的一个动作（有意的动作、保持表情、平台片段）。"""

    name: str
    kind: str
    description: str


class AvatarTuningProfileResponse(BaseModel):
    """``GET /avatar/tuning``：调校页需要的全部静态信息。"""

    fields: List[AvatarTuningField]
    recipes: Dict[str, AvatarTuningRecipeView]
    recipe_keys: List[RecipeKeySpan]
    motion_range: List[float]
    channels: List[TuningChannel]
    calibrations: List[CalibrationDriverView]
    actions: List[ActionCatalogEntry]
    unsaved: bool


class LoopStats(BaseModel):
    """最近约 10 秒的帧循环状态：实际帧率、最长帧间隔与卡顿次数。"""

    fps: float
    max_gap_ms: float
    stalls: int


class MoodView(BaseModel):
    """此刻的心情（愉快度、兴奋度）。"""

    valence: float
    arousal: float


class AvatarTuningStateResponse(BaseModel):
    """``GET /avatar/tuning/state``：此刻的身体状态（最近一帧、主表情、心情等）。"""

    frame: Dict[str, float]
    emotion: str
    stance: str
    mood: MoodView
    thinking: bool
    speaking: bool
    manual: bool
    drivers: List[str]
    running: bool
    loop: LoopStats


class TuningConfigPatchResponse(BaseModel):
    """``PATCH /avatar/tuning/config``：本次实际改上的字段值。"""

    config: Dict[str, Any]


class TuningPreviewResponse(BaseModel):
    """``POST /avatar/tuning/preview``：表情调度的结果。"""

    outcome: str


class TuningSuccessResponse(BaseModel):
    """只回报成功与否的端点（看一眼、做动作、摆姿、收姿）共用响应。"""

    success: bool


class CalibrationPatchResponse(BaseModel):
    """``PATCH /avatar/tuning/calibration/{driver}``：该驱动校准项的最新值。"""

    values: Dict[str, float]


class TuningSaveResponse(BaseModel):
    """``POST /avatar/tuning/save``：写回结果（写了几项、写到哪个文件）。"""

    success: bool
    saved: int
    target_file: Optional[str] = None


__all__ = [
    "ActionCatalogEntry",
    "AvatarTuningField",
    "AvatarTuningProfileResponse",
    "AvatarTuningRecipeView",
    "AvatarTuningStateResponse",
    "CalibrationDriverView",
    "CalibrationPatchResponse",
    "LoopStats",
    "MoodView",
    "RecipeKeySpan",
    "TuningChannel",
    "TuningConfigPatchResponse",
    "TuningPreviewResponse",
    "TuningSaveResponse",
    "TuningSuccessResponse",
]
