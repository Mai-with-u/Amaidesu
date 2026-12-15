"""下播签入失败后的 JSONL 持久化待补推队列。"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Sequence

from src.modules.logging import get_logger
from src.modules.maigo_sync.sync_log import JsonlLog

__all__ = ["PendingCheckinLog"]

logger = get_logger("MaigoPendingLog")


class PendingCheckinLog(JsonlLog):
    """下播签入失败后的 JSONL 持久化待补推队列（无条数上限）。

    与带上限的留档文件族共用 JsonlLog 的追加/读取/坏行容错；补推队列不能裁
    旧条目（每条都是未兑现的签入），追加失败也不吞 OSError——补推不是直播
    链路，失败要向上传播让签入流程感知。
    """

    log_label = "MaiGO 待补推队列"

    def append(
        self,
        checkout_id: str,
        payload: Dict[str, Any],
        *,
        live_session_id: int = 0,
        title: str = "",
        failed_at_ms: int = 0,
        error_text: str = "",
    ) -> None:
        """向队尾追加一条待补推签入记录（处理半行结尾并创建父目录）。

        失败上下文（场次号、标题、失败时刻与原因摘要）随行落盘供观测面展示；
        旧版本写入的行没有这些键，读取方按键缺省容忍。
        """
        record: Dict[str, Any] = {
            "checkout_id": checkout_id,
            "payload": payload,
            "live_session_id": int(live_session_id),
            "title": title,
            "failed_at_ms": int(failed_at_ms),
            "error_text": " ".join(str(error_text or "").split())[:300],
        }
        self._append_raw(record)

    def rewrite(self, records: Sequence[Dict[str, Any]]) -> None:
        """原子回写剩余未送达记录，队列为空时删除文件。"""
        if self._path is None:
            return
        try:
            if not records:
                if self._path.exists():
                    self._path.unlink()
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            text = "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n"
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning(f"更新 {self.log_label} 失败: {exc}", exc=exc)
