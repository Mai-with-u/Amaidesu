"""下播签入失败后的 JSONL 持久化待补推队列。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from src.modules.logging import get_logger

__all__ = ["PendingCheckinLog"]

logger = get_logger("MaigoPendingLog")


class PendingCheckinLog:
    """下播签入失败后的 JSONL 持久化待补推队列。"""

    def __init__(self, path: Optional[Path]) -> None:
        self._path = Path(path) if path is not None else None

    @property
    def enabled(self) -> bool:
        """是否已配置磁盘落盘路径。"""
        return self._path is not None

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
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        record: Dict[str, Any] = {
            "checkout_id": checkout_id,
            "payload": payload,
            "live_session_id": int(live_session_id),
            "title": title,
            "failed_at_ms": int(failed_at_ms),
            "error_text": " ".join(str(error_text or "").split())[:300],
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    line = "\n" + line
            handle.write(line.encode("utf-8"))

    def read_all(self) -> List[Dict[str, Any]]:
        """读取当前所有待补推记录（自动跳过损坏 JSON 行并记录警告）。"""
        if self._path is None:
            return []
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning(f"读取 MaiGO 待补推队列失败: {exc}", exc=exc)
            return []
        records: List[Dict[str, Any]] = []
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                logger.warning(f"跳过损坏的 MaiGO 待补推记录行: {stripped[:80]}")
                continue
            if isinstance(item, dict):
                records.append(item)
        return records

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
            logger.warning(f"更新 MaiGO 待补推队列失败: {exc}", exc=exc)
