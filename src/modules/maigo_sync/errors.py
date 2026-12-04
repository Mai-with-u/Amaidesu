"""MaiGO 同步域共用的异常格式化与告警去重小工具。"""

from __future__ import annotations

from src.modules.logging import get_logger

__all__ = ["ThrottledWarningLogger", "format_exc"]

logger = get_logger("MaiGOBridge")


def format_exc(exc: BaseException) -> str:
    """格式化异常摘要为带类名的可读文本；异常消息为空时仅返回类名，避免日志留悬空冒号。"""
    name = type(exc).__name__
    detail = str(exc).strip()
    return f"{name}: {detail}" if detail else name


class ThrottledWarningLogger:
    """按最新错误文案去重的告警记录器：同因重复失败只告警一次，其余降为 debug。

    桥与各协作者共享同一实例；``last_error_text`` 同时供观测快照读取最近一次失败原因。
    """

    def __init__(self) -> None:
        self.last_error_text: str = ""

    def log(self, prefix: str, exc: Exception) -> None:
        msg = format_exc(exc)
        if msg != self.last_error_text:
            self.last_error_text = msg
            logger.warning(f"{prefix}（后续同因降为 debug）: {msg}")
        else:
            logger.debug(f"{prefix}（同因）: {msg}")
