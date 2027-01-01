"""跨端干净截图缓存池的消费端口（``PhotoSink``）。

MinecraftAgent 拍到干净无标注画面时经此端口把截图存入缓存池，换取简短易记的
短编号（``photo_N``），供 MaiGO 跨端工具按编号取图发往副屏 QQ 群。
唯一实现是 maigo_sync 的 ``SharedPhotoBuffer``（结构化满足本协议）；未启用
跨端同步时 MinecraftAgent 侧自然为 None，即"不接入缓存池"这一空实现。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol

__all__ = ["DEFAULT_TTL_MS", "PHOTO_ID_PREFIX", "PhotoSink", "StashedPhotoView", "format_photo_id"]

#: 截图在池内的有效期（毫秒），过期自动失效防发错旧图
DEFAULT_TTL_MS = 300_000

#: 短编号的固定前缀，完整编号形如 ``photo_1``
PHOTO_ID_PREFIX = "photo_"


def format_photo_id(seq: int) -> str:
    """由递增序号生成缓存池短编号（``photo_1``、``photo_2`` ……）。"""
    return f"{PHOTO_ID_PREFIX}{seq}"


class StashedPhotoView(Protocol):
    """缓存池里一张截图的只读视图（ MinecraftAgent 预览挂图用到的字段）。"""

    photo_id: str
    image_bytes: bytes
    mime_type: str
    summary: str


class PhotoSink(Protocol):
    """干净截图缓存池的最小消费契约：只声明 MinecraftAgent 实际调用的方法。"""

    def purpose_of(self, photo_id: str) -> Optional[int]: ...

    def get(self, photo_id: str) -> Optional[StashedPhotoView]:
        """按短编号取出尚未过期的干净截图；不存在或已过期返回 None。"""
        ...

    def list_recent(self) -> List[Dict[str, Any]]:
        """返回当前仍有效的可分享截图摘要清单（从新到旧）。"""
        ...

    def stash(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = ...,
        summary: str = ...,
        source: str = ...,
        saved_path: str = ...,
        note_id: Optional[int] = ...,
    ) -> Optional[str]:
        """缓存一张干净截图并返回短编号 ``photo_N``；格式不合法或超限时返回 None。"""
        ...
