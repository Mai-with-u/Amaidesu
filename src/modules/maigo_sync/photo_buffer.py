"""跨端分享用的干净游戏截图短期内存缓存池（``SharedPhotoBuffer``）。

触发条件：游戏侧完成 ``maicraft:photograph`` 落盘或 ``observe(what="picture", unlabeled=true)``
取得无标注画面时，调用 ``stash`` 换取简短易记的 ``photo_id``（如 ``photo_1``）；
执行顺序：校验图片体积与魔数 -> 淘汰过期与超容旧条目 -> 同路径去重后入池 ->
当主播或主控游戏 Agent 决定把这张图分享给副屏 QQ 群时，按 ``photo_id`` 取出原始字节上传至 MaiGO 临时媒体接口。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional

from src.modules.agents.photo_sink import DEFAULT_TTL_MS, format_photo_id
from src.modules.utils.time_utils import now_ms

__all__ = ["DEFAULT_TTL_MS", "SharedPhotoBuffer", "StashedPhoto", "format_photo_id", "sniff_image_mime"]

_DEFAULT_MAX_ITEMS = 5
_DEFAULT_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB 安全上限


def sniff_image_mime(raw: bytes) -> Optional[str]:
    """根据文件头魔数识别 JPEG / PNG；不支持的字节返回 None。"""
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


@dataclass(frozen=True)
class StashedPhoto:
    """缓存池里的一张待分享干净截图。"""

    photo_id: str
    image_bytes: bytes
    mime_type: str
    summary: str
    source: str
    saved_path: str
    created_at_ms: int
    # 留空待选，零为主动分享，正数为原始委托编号。
    note_id: Optional[int] = None


class SharedPhotoBuffer:
    """纯内存的近期干净截图短期缓存池（单场直播有效，不落库、不跨重启）。"""

    def __init__(
        self,
        *,
        max_items: int = _DEFAULT_MAX_ITEMS,
        ttl_ms: int = DEFAULT_TTL_MS,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        clock_ms: Callable[[], int] = now_ms,
    ) -> None:
        self._max_items = max(1, int(max_items))
        self._ttl_ms = max(1_000, int(ttl_ms))
        self._max_bytes = max(1024, int(max_bytes))
        self._clock_ms = clock_ms
        self._seq = 0
        self._items: "OrderedDict[str, StashedPhoto]" = OrderedDict()

    def _prune(self, now: int) -> None:
        """清理所有已超过 TTL 的旧截图，避免过期截图被误发给群友。"""
        expired = [pid for pid, item in self._items.items() if now - item.created_at_ms > self._ttl_ms]
        for pid in expired:
            self._items.pop(pid, None)

    def stash(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "",
        summary: str = "",
        source: str = "photograph",
        saved_path: str = "",
        note_id: Optional[int] = None,
    ) -> Optional[str]:
        """缓存一张干净游戏截图并返回短编号 ``photo_N``；格式不合法或超限时返回 None。"""
        if not image_bytes or len(image_bytes) > self._max_bytes:
            return None
        detected = sniff_image_mime(image_bytes)
        if detected is None:
            return None
        now = int(self._clock_ms())
        self._prune(now)

        # 同一本地落盘路径可能同时经过 goal(get) 与 events(finished) 两条回调，复用原 photo_id 避免重复占槽
        clean_path = (saved_path or "").strip()
        if clean_path:
            for existing in self._items.values():
                if existing.saved_path == clean_path:
                    if existing.image_bytes != image_bytes:
                        continue
                    if note_id is not None and not self.bind(existing.photo_id, note_id):
                        return None
                    return existing.photo_id

        self._seq += 1
        photo_id = format_photo_id(self._seq)
        entry = StashedPhoto(
            photo_id=photo_id,
            image_bytes=bytes(image_bytes),
            mime_type=detected or (mime_type or "image/jpeg"),
            summary=" ".join((summary or "").split()).strip()[:200],
            source=(source or "photograph").strip()[:40],
            saved_path=clean_path,
            created_at_ms=now,
            note_id=note_id,
        )
        self._items[photo_id] = entry
        while len(self._items) > self._max_items:
            self._items.popitem(last=False)
        return photo_id

    def get(self, photo_id: str) -> Optional[StashedPhoto]:
        """按短编号取出尚未过期的干净截图；不存在或已过期返回 None。"""
        key = (photo_id or "").strip()
        if not key:
            return None
        now = int(self._clock_ms())
        self._prune(now)
        return self._items.get(key)

    def purpose_of(self, photo_id: str) -> Optional[int]:
        photo = self.get(photo_id)
        return photo.note_id if photo else None

    def bind(self, photo_id: str, note_id: int) -> bool:
        """首次选定分享用途后保持归属，重复回调和并发外发都不能换单。"""
        photo = self.get(photo_id)
        if not photo or photo.note_id not in (None, note_id):
            return False
        if photo.note_id is None:
            self._items[photo.photo_id] = replace(photo, note_id=note_id)
        return True

    def list_recent(self) -> List[Dict[str, Any]]:
        """返回当前仍有效的可分享截图摘要清单（从新到旧）。"""
        now = int(self._clock_ms())
        self._prune(now)
        return [
            {
                "photo_id": item.photo_id,
                "summary": item.summary,
                "source": item.source,
                "note_id": item.note_id,
                "size_bytes": len(item.image_bytes),
            }
            for item in reversed(self._items.values())
        ]

    def clear(self) -> None:
        """清空池内全部截图（开播新签出或停机清理时调用）。"""
        self._items.clear()
