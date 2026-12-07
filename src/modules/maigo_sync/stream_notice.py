"""开播/下播时经 MaiGO 向粉丝群发一条固定模板通知。

两个时序约束决定了它的挂载位置：
- 开播通知必须在该场的 MaiGO 签出成功之后发——发群信令要携带 checkout_id，
  因此由桥在 live.started 处理流程内、签出完成后调用；
- 下播通知必须在该场签入之前发——MaiGO 服务端对已结束签出的 from_live 发群信令
  软拒不投递（HTTP 200、ok=True 但 live=False）。正常签入在下播整理（settle）
  流程才提交，桥的 live.ended 处理内发送天然先于签入。
"""

from __future__ import annotations

from typing import Dict, Optional

from src.modules.logging import get_logger
from src.modules.maigo_sync.client import MaiGOClient

__all__ = ["StreamNoticeSender", "build_end_notice", "build_start_notice"]

logger = get_logger("StreamNotice")


def build_start_notice(*, title: str, room_id: str) -> str:
    """拼装开播通知文案；标题与房间号缺失时省略对应段落。"""
    segments = []
    if title:
        segments.append(f"本场：{title}")
    if room_id:
        segments.append(f"房间号：{room_id}")
    if not segments:
        return "开播啦！"
    return "开播啦！" + "，".join(segments)


def build_end_notice(*, duration_ms: Optional[int]) -> str:
    """拼装下播通知文案；时长缺失时省略时长段。"""
    if duration_ms is None:
        return "下播啦。感谢陪伴，下次直播见~"
    total_minutes = max(0, int(duration_ms)) // 60_000
    if total_minutes < 1:
        duration_text = "不到1分钟"
    else:
        hours, minutes = divmod(total_minutes, 60)
        if hours == 0:
            duration_text = f"{minutes}分钟"
        elif minutes == 0:
            duration_text = f"{hours}小时"
        else:
            duration_text = f"{hours}小时{minutes}分"
    return f"下播啦，本场时长约 {duration_text}。感谢陪伴，下次直播见~"


class StreamNoticeSender:
    """把一条开播/下播通知经 MaiGO 发往指定群的纯出口；不订阅事件、不做场次语义判断。"""

    def __init__(
        self,
        *,
        client: MaiGOClient,
        branch_id: str,
        group_target: str,
    ) -> None:
        self._client = client
        self._branch_id = (branch_id or "amaidesu").strip().lower() or "amaidesu"
        self._group_target = group_target

    async def send_start_notice(self, *, checkout_id: str, title: str, room_id: str) -> bool:
        """发开播通知；内容纯本地拼装，成败以布尔返回，不向上抛异常。"""
        return await self._post(checkout_id, build_start_notice(title=title, room_id=room_id))

    async def send_end_notice(self, *, checkout_id: str, duration_ms: Optional[int]) -> bool:
        """发下播通知；内容纯本地拼装，成败以布尔返回，不向上抛异常。"""
        return await self._post(checkout_id, build_end_notice(duration_ms=duration_ms))

    async def _post(self, checkout_id: str, content: str) -> bool:
        """按 MaiGO 发群信令形状投递；服务端对无效签出软拒不抛错，用 live 字段区分成败。"""
        payload: Dict[str, object] = {
            "direction": "from_live",
            "kind": "post",
            "source_branch": self._branch_id,
            "target_branch": "maibot",
            "target_scope": self._group_target,
            "visibility": "group",
            "content": content,
            "reply_back": False,
        }
        try:
            res = await self._client.post_signal(checkout_id, payload)
        except Exception:
            logger.exception(f"开播/下播群通知发送失败（目标群 {self._group_target}）")
            return False
        if not res.get("live"):
            # 服务端对已结束/无效签出的 from_live 信令软拒不投递（HTTP 200、live=False）
            reason = str(res.get("message") or res.get("reason") or "服务端未说明原因")
            logger.warning(f"开播/下播群通知未投递（目标群 {self._group_target}）：{reason}")
            return False
        logger.info(f"已向群 {self._group_target} 发出通知：{content[:60]}")
        return True
