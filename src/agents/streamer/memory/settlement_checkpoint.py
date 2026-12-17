"""下播整理各步模型调用的断点读写：同一步模型输入指纹对应的续跑缓存。

每步模型调用前算"模板名 + 用户提示词"的 SHA-256 指纹，命中同指纹的已存输出就跳过
这次调用直接续跑；指纹不同（提示词或代码改了）旧断点自动失效重跑。读失败一律当没有
断点正常调模型，写失败只记日志不中断后续步骤。产出的代码校验在 settlement_validation。
运行时不反向 import settle（依赖方向单向，settle → 本模块）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, Callable, Optional

from src.modules.logging import get_logger
from src.modules.storage.repos._base import BaseRepo

# 日志沿用调用方的名字：命令行 --filter 按类名过滤，断点日志跟着整理日志走
logger = get_logger("SessionSettler")


def _checkpoint_fingerprint(template: str, prompt: str) -> str:
    """计算某一步模型输入（模板名 + 用户提示词）的 SHA-256 指纹：输入变化时自动使旧断点失效重跑。"""
    payload = f"{template}\n{prompt}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


async def _load_checkpoint_json(
    *,
    sessions: Any,
    live_session_id: int,
    step: str,
    fingerprint: str,
) -> Optional[Any]:
    """读取并校验某一步的整理断点；桩仓储未实现或指纹不一致时返回 None 正常调模型。"""
    if not isinstance(sessions, BaseRepo):
        return None
    try:
        saved = await sessions.get_settle_checkpoint(live_session_id=int(live_session_id), step=step)
    except Exception as exc:  # noqa: BLE001 - 断点读失败不挡正常调模型
        logger.debug(f"场次 {live_session_id} 读取断点 {step} 失败（改为重新调用模型）: {exc}", exc=exc)
        return None
    if saved is None:
        return None
    saved_fp, output_json = saved
    if saved_fp != fingerprint:
        return None
    try:
        loaded = json.loads(output_json)
    except json.JSONDecodeError:
        return None
    logger.info(f"场次 {live_session_id} 下播整理命中 {step} 步断点，跳过重复模型调用")
    return loaded


async def _save_checkpoint_json(
    *,
    sessions: Any,
    checkpoint_lock: asyncio.Lock,
    clock: Callable[[], int],
    live_session_id: int,
    step: str,
    fingerprint: str,
    payload: Any,
) -> None:
    """完成单步模型调用与结构校验后立即带锁落库断点，避免并发写库冲突，异常只记日志不中断后续步骤。"""
    if not isinstance(sessions, BaseRepo):
        return
    try:
        # 4 笔提取并发返回时经实例锁串行落断点，防止 SQLite 写事务互锁
        async with checkpoint_lock:
            await sessions.save_settle_checkpoint(
                live_session_id=int(live_session_id),
                step=step,
                fingerprint=fingerprint,
                output_json=json.dumps(payload, ensure_ascii=False),
                saved_at_ms=int(clock()),
            )
    except Exception as exc:  # noqa: BLE001 - 断点保存失败不影响当次继续跑完
        logger.warning(f"场次 {live_session_id} 保存断点 {step} 失败: {exc}", exc=exc)
