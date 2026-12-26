"""请求首图缩略图的派生缓存：data URL 解码 → 等比缩放 → JPEG 字节，按 request_id 落盘。

时间线上大量请求卡要展示同一形态的图片胶囊，缩略图派生自不可变的诊断正文
（append-only，请求落库后不再改写），因此生成一次即可一直复用：磁盘缓存命中
直接回图，不再回查诊断文件；正文过了保留期也照常回缓存图（派生数据允许比
正文活得久）。缓存只增不清，单图几十 KB，量级可接受。
"""

from __future__ import annotations

import base64
import binascii
import io
import os
import re
from pathlib import Path
from typing import Optional

from PIL import Image

from src.modules.logging import get_logger

logger = get_logger("RequestThumbnails")

THUMBNAIL_CACHE_DIR = Path("data") / "request_thumbnails"
"""缩略图落盘目录（相对项目根，惯例同 data/clipping/preview）。"""

THUMBNAIL_MAX_EDGE_PX = 256
"""缩略图最长边目标值（胶囊内联展示只需几十像素，留出弹层打开前的清晰余量）。"""

THUMBNAIL_JPEG_QUALITY = 80

_CACHE_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
"""允许直接当缓存文件名的 request_id 形态（请求行按 id 查库在前，本护栏防
异常形态的 id 拼出越界文件名）。"""


def read_thumbnail_cache(request_id: str) -> Optional[bytes]:
    """读该请求的缩略缓存；未命中或 id 形态不可做文件名时返回 None。"""
    path = _cache_path(request_id)
    if path is None or not path.is_file():
        return None
    try:
        content = path.read_bytes()
    except OSError as exc:
        logger.warning(f"请求 {request_id} 的缩略缓存读取失败：{exc}")
        return None
    return content or None


def generate_and_cache_thumbnail(request_id: str, image_data_url: str) -> Optional[bytes]:
    """生成首图缩略并落盘缓存，返回 JPEG 字节；解码失败返回 None（脏数据）。

    解码失败与缓存写失败都只记日志：本次请求按无图降级，缓存缺失只是下次
    重新生成一遍。
    """
    content = _thumbnail_bytes(image_data_url, request_id)
    if content is None:
        return None
    _write_cache(request_id, content)
    return content


def _cache_path(request_id: str) -> Optional[Path]:
    if not _CACHE_SAFE_REQUEST_ID.match(request_id):
        return None
    return THUMBNAIL_CACHE_DIR / f"{request_id}.jpg"


def _write_cache(request_id: str, content: bytes) -> None:
    path = _cache_path(request_id)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 原子覆写（tmp + replace）：并发的读侧不会看到半写文件（诊断快照同款写法）
        tmp = path.with_suffix(".jpg.tmp")
        tmp.write_bytes(content)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning(f"请求 {request_id} 的缩略缓存写入失败：{exc}")


def _thumbnail_bytes(data_url: str, request_id: str) -> Optional[bytes]:
    """单张 data URL → JPEG 缩略字节；前缀不是 base64 图或解码失败返回 None。"""
    header, sep, encoded = data_url.partition(",")
    if not sep or "base64" not in header:
        logger.warning(f"请求 {request_id} 的首图不是 base64 data URL，无法生成缩略")
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        logger.warning(f"请求 {request_id} 的首图 base64 解码失败：{exc}")
        return None
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.mode in ("P", "1"):
                # 调色板/单色图按像素索引插值会得到错色，先转真彩色再缩
                image = image.convert("RGBA")
            image.thumbnail((THUMBNAIL_MAX_EDGE_PX, THUMBNAIL_MAX_EDGE_PX), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, format="JPEG", quality=THUMBNAIL_JPEG_QUALITY)
            return buffer.getvalue()
    except Exception as exc:  # noqa: BLE001 图片库对脏数据的抛错形态不定，统一按无图降级
        logger.warning(f"请求 {request_id} 的首图解码/缩放失败：{exc}", exc=exc)
        return None


__all__ = [
    "THUMBNAIL_CACHE_DIR",
    "generate_and_cache_thumbnail",
    "read_thumbnail_cache",
]
