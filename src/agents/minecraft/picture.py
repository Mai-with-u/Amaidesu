"""游戏 Agent 看画面（``observe(what="picture")``）的宿主侧处理：限次限间隔、取出图片、给视觉模型的问题。

MaiCraft 的画面视图回两个内容块：先是 JSON 文字（镜头朝哪、转没转过去、图上标了哪些观察编号），
再是一张 JPEG。文字那一块照旧当观察进历史；图怎么给模型由 Agent 定——能看图的模型把图挂在下一次请求
尾部看一眼就丢，不能看图的经视觉模型转成文字接在观察后面。

画面贵：一张图一两百 KB，能看图的模型按图计费，转文字还要多调一次视觉模型。Mod 只管不拖慢游戏
（同时只拍一张、至少隔 1 秒），一个任务里看几次、多久看一次是宿主的成本，归这里管：
超了不调 Mod，直接回一句改用结构化数据。
"""

from __future__ import annotations

import base64
import binascii
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image

from src.modules.tools.models import ToolExecutionResult

from .maicraft import OBSERVE

__all__ = [
    "PICTURE_VIEW",
    "PictureBudget",
    "StepPictureBudget",
    "is_picture_busy_error",
    "is_picture_call",
    "picture_images",
    "picture_question",
    "read_clean_photo_file",
    "shrink_picture",
]

# 允许宿主从本地安全读取的干净截图后缀与体积上限（防止任意非图片路径被误读进内存）
_PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})
_MAX_PHOTO_FILE_BYTES = 4 * 1024 * 1024

#: observe 的画面视图名
PICTURE_VIEW = "picture"

#: 模型不能看图、视觉模型也没转出文字时接在观察后面的说法
PICTURE_NOT_DESCRIBED = "画面没能转成文字"


def is_picture_call(name: str, arguments: Dict[str, Any]) -> bool:
    """这次工具调用是不是看画面：``maicraft_observe`` 且 ``what=picture``。"""
    return name == OBSERVE and arguments.get("what") == PICTURE_VIEW


class PictureBudget:
    """一个任务里看画面的次数与间隔：超了就不调 Mod，回一句改用结构化数据。

    次数按真拿到画面的算（Mod 回 busy、编号不认识这些没拍成的不算）；间隔从上一张拍成的时刻算。
    开新任务时清零。时间经注入的单调时钟（秒）走，测试推进假时钟验证间隔。
    """

    def __init__(self, clock: Callable[[], float], *, max_per_task: int, min_interval_ms: int) -> None:
        self._clock = clock
        self._max_per_task = max_per_task
        self._min_interval_ms = min_interval_ms
        # 这个任务里已经拍成了几张、上一张是什么时候拍成的（没拍过为 None）
        self._taken = 0
        self._last_at: Optional[float] = None

    def refusal(self) -> str:
        """这一次该不该拦下：该拦就返回给模型的一句话，放行返回空串。"""
        if self._max_per_task <= 0:
            return "看画面已经关掉了（配置里每个任务最多看 0 次），用 observe 的结构化数据"
        if self._taken >= self._max_per_task:
            return f"这个任务已经看了 {self._taken} 次画面，接下来用 observe 的结构化数据"
        if self._last_at is not None:
            elapsed_ms = int((self._clock() - self._last_at) * 1000)
            if elapsed_ms < self._min_interval_ms:
                wait_s = (self._min_interval_ms - elapsed_ms + 999) // 1000
                return (
                    f"离上次看画面还不到 {self._min_interval_ms // 1000} 秒，{wait_s} 秒后才能再看；"
                    "这会儿先用 observe 的结构化数据，或者先做别的"
                )
        return ""

    def taken(self) -> None:
        """拍成了一张：计数加一，间隔从此刻起算。"""
        self._taken += 1
        self._last_at = self._clock()

    def reset(self) -> None:
        """开新任务：次数与间隔都重新算。"""
        self._taken = 0
        self._last_at = None


class StepPictureBudget:
    """行动步自动拍图的连续失败闸、节流与 busy 退避（与模型主动看画面的额度分开）。

    自动拍图仍走宿主统一拍图通道与并发锁，不占模型主动看画面额度，拍成不占任何额度：
    只有连续失败计数，连败达到上限后本任务内不再尝试（成功一次即清零计数，偶发失败
    不断供；上限配置为 0 视为连败也不停，等价关掉这道闸）。两次尝试至少间隔
    min_interval_ms；Mod 回相机忙/限频后进入 busy_backoff_ms 的退避窗，期间不再每一步
    都去撞 Mod。所有计数与时刻只做内存记录，供测试和现场观测读取。
    """

    def __init__(
        self,
        clock: Callable[[], float],
        *,
        max_consecutive_failures: int,
        min_interval_ms: int,
        busy_backoff_ms: int,
    ) -> None:
        self._clock = clock
        self._max_consecutive_failures = max(0, int(max_consecutive_failures))
        self._min_interval_s = max(0.0, float(min_interval_ms) / 1000.0)
        self._busy_backoff_s = max(0.0, float(busy_backoff_ms) / 1000.0)
        self._consecutive_failures = 0
        self._taken = 0
        self._last_attempt_at: Optional[float] = None
        self._last_success_at: Optional[float] = None
        self._busy_until: Optional[float] = None
        self._metrics = {
            "attempted": 0,
            "captured": 0,
            "failed": 0,
            "busy": 0,
            "failures_skipped": 0,
            "interval_skipped": 0,
            "busy_skipped": 0,
            "concurrent_skipped": 0,
            "stale_skipped": 0,
        }

    def skip_reason(self) -> str:
        """当前是否应跳过这次自动拍图；返回空串表示可以尝试。"""
        if self._max_consecutive_failures > 0 and self._consecutive_failures >= self._max_consecutive_failures:
            return "failures"
        now = self._clock()
        if self._busy_until is not None and now < self._busy_until:
            return "busy"
        if self._last_attempt_at is not None and (now - self._last_attempt_at) < self._min_interval_s:
            return "interval"
        return ""

    def note_skip(self, reason: str) -> None:
        key = f"{reason}_skipped"
        if key in self._metrics:
            self._metrics[key] += 1

    def note_attempt(self) -> None:
        self._last_attempt_at = self._clock()
        self._metrics["attempted"] += 1

    def note_success(self) -> None:
        now = self._clock()
        self._taken += 1
        self._consecutive_failures = 0
        self._last_success_at = now
        self._busy_until = None
        self._metrics["captured"] += 1

    def note_failure(self, *, busy: bool = False) -> None:
        now = self._clock()
        self._consecutive_failures += 1
        self._metrics["failed"] += 1
        if busy:
            self._metrics["busy"] += 1
            self._busy_until = now + self._busy_backoff_s

    @property
    def min_interval_s(self) -> float:
        return self._min_interval_s

    def reset(self) -> None:
        """开新任务/换场：连败计数、节流和退避重新计算。"""
        self._consecutive_failures = 0
        self._taken = 0
        self._last_attempt_at = None
        self._last_success_at = None
        self._busy_until = None

    def snapshot(self) -> Dict[str, Any]:
        return {
            "consecutive_failures": self._consecutive_failures,
            "taken": self._taken,
            "max_consecutive_failures": self._max_consecutive_failures,
            "busy_until": self._busy_until,
            "last_success_at": self._last_success_at,
            **dict(self._metrics),
        }


def is_picture_busy_error(reply: Any) -> bool:
    """Mod 的拍图回执是不是相机忙/限频/同时只允许一张这类暂时不可用。"""
    if reply is None:
        return False
    text = " ".join(str(getattr(reply, name, "") or "") for name in ("error_code", "error_message")).lower()
    if not text:
        raw = getattr(reply, "raw", None)
        if isinstance(raw, dict):
            error = raw.get("error")
            text = str(error or "").lower()
    return any(word in text for word in ("busy", "忙", "限频", "冷却", "同时只能", "too_soon", "picture_limit"))


def picture_images(result: ToolExecutionResult) -> List[Tuple[bytes, str]]:
    """工具结果里的图：每张解成 ``(字节, MIME 类型)``；base64 解不开的那张跳过。"""
    images: List[Tuple[bytes, str]] = []
    for block in result.blocks:
        if block.kind != "image" or not block.data:
            continue
        try:
            images.append((base64.b64decode(block.data, validate=True), block.mime_type or "image/jpeg"))
        except (binascii.Error, ValueError):
            # 解不开就当这张没有：转文字那一步照"画面没能转成文字"如实说，不让坏数据打断这一步
            continue
    return images


def _thing_label(item: Dict[str, Any]) -> str:
    """图上一个编号 → "b5（minecraft:chest）""e4（minecraft:player，Alex）"：编号加种类，有名字带名字。"""
    kind = next((str(item[key]) for key in ("type", "block", "kind", "category") if item.get(key)), "")
    facts = [fact for fact in (kind, str(item.get("name") or "")) if fact]
    return f"{item['id']}（{'，'.join(facts)}）" if facts else str(item["id"])


def picture_question(arguments: Dict[str, Any], data: Dict[str, Any]) -> str:
    """模型不能看图时问视觉模型的话：按这次调用拼——看的是哪个编号、图上标了哪些编号。

    请它说清画面里有什么、要看的那样东西与各编号的东西看起来怎样、有没有不对劲的地方；
    数量、血量、小字以结构化数据为准，所以让它看不清就说看不清，不要猜。
    """
    target = str(arguments.get("id") or "").strip()
    picture = data.get("picture") if isinstance(data.get("picture"), dict) else {}
    labeled = [
        _thing_label(item)
        for item in data.get("in_picture") or []
        if isinstance(item, dict) and item.get("id") and item.get("labeled") is True
    ]
    parts = ["这是 Minecraft 游戏里角色眼前的一张画面，只拍了游戏世界，没有物品栏和聊天栏。"]
    if picture.get("menu_included") is True:
        parts.append("这张连同开着的界面一起拍了。")
    if target:
        parts.append(f"这次是转过去看「{target}」拍的。")
    if labeled:
        parts.append("图上用编号标出了这些东西：" + "、".join(labeled) + "。")
    asks = ["画面里有什么"]
    if target:
        asks.append(f"「{target}」看起来怎样")
    if labeled:
        asks.append("各个编号的东西看起来怎样（按编号说）")
    if picture.get("menu_included") is True:
        asks.append("界面上写着什么")
    asks.append("有没有不对劲的地方（缺了一块、歪了、颜色不搭、东西不在该在的地方）")
    parts.append("请说清：" + "；".join(asks) + "。")
    parts.append("只说看得见的；数量、血量、小字看不清就说看不清，不要猜。")
    return "".join(parts)


def read_clean_photo_file(saved_path: str) -> Optional[Tuple[bytes, str]]:
    """安全读取 ``maicraft:photograph`` 落盘的本地干净截图文件，返回 ``(raw_bytes, mime_type)``。

    触发条件：目标结果携带 ``details.saved_path`` 时调用；
    校验顺序：非空路径 -> 扩展名白名单（jpg/jpeg/png）-> 普通文件且体积 ≤ 4 MiB -> 魔数校验。
    """
    text = (saved_path or "").strip()
    if not text:
        return None
    path = Path(text)
    if path.suffix.lower() not in _PHOTO_EXTENSIONS:
        return None
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        if size <= 0 or size > _MAX_PHOTO_FILE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return raw, "image/jpeg"
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, "image/png"
    return None


# shrink_picture 认识的两类画面 data URL 前缀 → 重新编码用的 Pillow 图像格式名
_SHRINK_FORMATS: Dict[str, str] = {
    "data:image/jpeg;base64,": "JPEG",
    "data:image/png;base64,": "PNG",
}


def shrink_picture(data_url: str, max_width: int) -> str:
    """画面宽超过 ``max_width`` 时等比缩小后重新编码成 data URL；没超过时原样返回。

    项目里发给模型的画面都是 JPEG 或 PNG 的 data URL，其他前缀原样返回。
    宽没超过上限时不解码重编——重新编码 JPEG 有质量损失，也白花编解码耗时；
    数据坏了（base64 解不开或不是图）让异常抛出，由调用方按"失败方向是少做一步"兜住。
    """
    for prefix, image_format in _SHRINK_FORMATS.items():
        if not data_url.startswith(prefix):
            continue
        raw = base64.b64decode(data_url[len(prefix) :], validate=True)
        with Image.open(BytesIO(raw)) as picture:
            width, height = picture.size
            if width <= max_width:
                return data_url
            if picture.mode in ("P", "1"):
                # 调色板图直接按像素索引插值会得到错色，先转成真彩色再缩
                picture = picture.convert("RGBA")
            resized = picture.resize((max_width, round(height * max_width / width)), Image.LANCZOS)
            buffer = BytesIO()
            if image_format == "JPEG":
                resized.save(buffer, format="JPEG", quality=90)
            else:
                resized.save(buffer, format="PNG")
        return f"{prefix}{base64.b64encode(buffer.getvalue()).decode('ascii')}"
    return data_url
