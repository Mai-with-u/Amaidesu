"""下播签入失败后的 JSONL 持久化待补推队列。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.modules.logging import get_logger

__all__ = ["PendingCheckinLog"]

logger = get_logger("MaigoPendingLog")


class PendingCheckinLog:
    """下播签入失败后的 JSONL 持久化待补推队列。"""

    def __init__(self, path: Optional[Path]) -> None:
        self._path = Path(path) if path is not None else None
        # 读缓存：文件 (mtime_ns, size) 键 → 解析行列表；追加/重写必改 size，键自然失效
        self._read_cache_key: Optional[Tuple[int, int]] = None
        self._read_cache: List[Dict[str, Any]] = []

    def stamp(self) -> Optional[Tuple[int, int]]:
        """落盘文件的 ``(mtime_ns, size)`` 缓存键；未配置路径或文件缺席时为 None。

        供观测面以同键缓存派生摘要——统计须与 ``read_all`` 针对同一文件、同一时刻
        取键，放在本类内而不是让调用方摸私有路径属性。
        """
        if self._path is None:
            return None
        try:
            stat = self._path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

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
        """读取当前所有待补推记录（自动跳过损坏 JSON 行并记录警告）。

        解析结果按 ``(mtime_ns, size)`` 缓存，键不变时不再重读文件；返回列表浅拷贝，
        调用方（补推重放的过滤分桶、观测面摘要派生）只改列表结构不就地改条目字典，
        条目可安全共享。
        """
        if self._path is None:
            return []
        stamp = self.stamp()
        if stamp is None:
            return []
        if stamp != self._read_cache_key:
            self._read_cache = self._parse_file()
            self._read_cache_key = stamp
        return list(self._read_cache)

    def _parse_file(self) -> List[Dict[str, Any]]:
        try:
            raw = self._path.read_text(encoding="utf-8")  # type: ignore[union-attr]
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
