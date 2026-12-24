"""跨 Agent 请求的轻量生命周期：请求来源、接收方、受理、进展、终态与有效期。

委派走既有任务记录；游戏主控态下的建议通道不建委派单，但也需要能查"受理后到底
有没有做成"。本记录表只保存近期请求，受理不等同完成。工具结果只有在回执自身
携带与请求号一致的关联标记（请求参数或结果里的 ``request_id``）时才推进状态；
没有关联号的同类工具成功可能是目标 Agent 自主行为或别的请求，不能拿来结清本请求。
超时自动标 expired；同一来源对同一目标仍在处理中的同一件事复用既有请求，避免重复执行。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


DEFAULT_CROSS_REQUEST_TTL_MS = 10 * 60 * 1000
_MAX_REQUESTS = 64
_PUNCT_RE = re.compile(r"[\s,，。；;：:、!?！？()（）\[\]【】\"'「」]+")
_ACTIVE_STATUSES = ("accepted", "running")


@dataclass
class CrossAgentRequest:
    """一条跨 Agent 请求的当前状态。"""

    request_id: str
    source: str
    target: str
    intent: str
    status: str
    created_at_ms: int
    updated_at_ms: int
    expires_at_ms: int
    matched_tools: Tuple[str, ...] = ()
    requires_photo: bool = False
    result_summary: str = ""
    progress_note: str = ""
    fingerprint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "source": self.source,
            "target": self.target,
            "intent": self.intent,
            "status": self.status,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "matched_tools": list(self.matched_tools),
            "requires_photo": self.requires_photo,
            "result_summary": self.result_summary,
            "progress_note": self.progress_note,
        }


def _fingerprint(source: str, target: str, intent: str) -> str:
    normalized = _PUNCT_RE.sub("", (intent or "").strip().lower())
    return f"{source}|{target}|{normalized}"


def _request_id_of(arguments: Dict[str, Any], result: Dict[str, Any]) -> str:
    """只从目标回执自身取请求关联号；目标未回传时返回空串，不做按工具名的猜测匹配。"""
    for source in (arguments, result):
        if isinstance(source, dict):
            value = source.get("request_id")
            if isinstance(value, str) and value.strip():
                return value.strip()
    nested = result.get("result") if isinstance(result, dict) else None
    if isinstance(nested, dict):
        value = nested.get("request_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _photo_id_valid(arguments: Dict[str, Any], result: Dict[str, Any]) -> bool:
    """截图分享类请求需要有效的 photo_id，不能只凭工具成功回执当作已经带图发群。"""
    for source in (arguments, result):
        value = source.get("photo_id") if isinstance(source, dict) else None
        if isinstance(value, str) and value.strip():
            return True
    return False


def _result_completed(result: Dict[str, Any]) -> bool:
    """成功回执里如果是异步受理（带 task_id/goal_id 且仍未终态），只算进展不算完成。"""
    data = result.get("result") if isinstance(result.get("result"), dict) else result
    if not isinstance(data, dict):
        return True
    if data.get("success") is False:
        return False
    if data.get("accepted") is True and data.get("task_id"):
        return False
    state = str(data.get("state") or data.get("status") or "").strip().lower()
    if data.get("goal_id") and state not in ("done", "succeeded", "failed"):
        return False
    return True


class CrossAgentRequestTracker:
    """有界的跨 Agent 请求记录表（内存态，按场次边界清空）。"""

    def __init__(
        self,
        *,
        clock: Callable[[], int],
        ttl_ms: int = DEFAULT_CROSS_REQUEST_TTL_MS,
        max_requests: int = _MAX_REQUESTS,
    ) -> None:
        self._clock = clock
        self._ttl_ms = max(1_000, int(ttl_ms))
        self._max_requests = max(1, int(max_requests))
        self._requests: Dict[str, CrossAgentRequest] = {}
        self._seq = 0

    def _now(self) -> int:
        return int(self._clock())

    def _expire(self, now: Optional[int] = None) -> None:
        current = self._now() if now is None else int(now)
        for request in self._requests.values():
            if request.status in _ACTIVE_STATUSES and current >= request.expires_at_ms:
                request.status = "expired"
                request.updated_at_ms = current
                request.progress_note = request.progress_note or "超过有效期未收到完成结果"

    def _trim(self) -> None:
        if len(self._requests) <= self._max_requests:
            return
        ordered = sorted(self._requests.values(), key=lambda item: item.updated_at_ms)
        for stale in ordered[: len(self._requests) - self._max_requests]:
            if stale.status in _ACTIVE_STATUSES:
                continue
            self._requests.pop(stale.request_id, None)

    def _find_duplicate(self, source: str, target: str, intent: str) -> Optional[CrossAgentRequest]:
        fp = _fingerprint(source, target, intent)
        now = self._now()
        for request in self._requests.values():
            if request.fingerprint == fp and request.status in _ACTIVE_STATUSES and now < request.expires_at_ms:
                return request
        return None

    def find_duplicate(self, *, source: str, target: str, intent: str) -> Optional[CrossAgentRequest]:
        """按来源、目标与意图找仍在处理中且未过期的同请求，供派发前去重。"""
        self._expire()
        return self._find_duplicate(source, target, intent)

    def create(
        self,
        *,
        source: str,
        target: str,
        intent: str,
        matched_tools: Sequence[str] = (),
        requires_photo: bool = False,
    ) -> Tuple[CrossAgentRequest, bool]:
        """登记或复用请求；返回 (请求, 是否新建)。重复的同源同目标同意图请求不再次派发。"""
        now = self._now()
        self._expire(now)
        existing = self._find_duplicate(source, target, intent)
        if existing is not None:
            return existing, False
        self._seq += 1
        request = CrossAgentRequest(
            request_id=f"req_{now}_{self._seq}",
            source=source,
            target=target,
            intent=intent,
            status="accepted",
            created_at_ms=now,
            updated_at_ms=now,
            expires_at_ms=now + self._ttl_ms,
            matched_tools=tuple(dict.fromkeys(matched_tools)),
            requires_photo=requires_photo,
            fingerprint=_fingerprint(source, target, intent),
        )
        self._requests[request.request_id] = request
        self._trim()
        return request, True

    def reject(self, request_id: str, reason: str) -> Optional[CrossAgentRequest]:
        request = self._get_raw(request_id)
        if request is None:
            return None
        self._expire()
        if request.status not in _ACTIVE_STATUSES:
            return request
        request.status = "failed"
        request.updated_at_ms = self._now()
        request.progress_note = reason
        return request

    def _get_raw(self, request_id: str) -> Optional[CrossAgentRequest]:
        return self._requests.get(str(request_id or "").strip())

    def get(self, request_id: str) -> Optional[CrossAgentRequest]:
        self._expire()
        return self._get_raw(request_id)

    def clear(self) -> None:
        """场次/主控切换时清空，旧场次请求与迟到工具结果不会串进新场次。"""
        self._requests.clear()

    def retain_target(self, target: str) -> None:
        """只保留当前主控目标的请求；切换游戏主控时清掉旧目标，不误删切换后新建的当前目标请求。"""
        keep = (target or "").strip()
        for request_id, request in list(self._requests.items()):
            if request.target != keep:
                self._requests.pop(request_id, None)

    def on_tool_result(
        self,
        *,
        target: str,
        tool_name: str,
        success: bool,
        arguments: Dict[str, Any],
        result: Dict[str, Any],
        request_id: str = "",
    ) -> List[CrossAgentRequest]:
        """推进带显式请求关联号的请求；返回状态变化的请求列表。"""
        self._expire()
        linked_id = (request_id or _request_id_of(arguments, result)).strip()
        if not linked_id:
            # 工具结果里没有请求关联号：可能是目标自主行为或别的请求，不能据此结清
            return []
        request = self._requests.get(linked_id)
        if request is None or request.target != target or request.status not in _ACTIVE_STATUSES:
            return []
        if request.matched_tools and tool_name not in request.matched_tools:
            return []
        if not success:
            request.updated_at_ms = self._now()
            request.progress_note = f"{tool_name} 本次执行失败，等待目标调整"
            return [request]
        if not _result_completed(result):
            request.status = "running"
            request.updated_at_ms = self._now()
            request.progress_note = f"{tool_name} 已受理执行中"
            return [request]
        if request.requires_photo and not _photo_id_valid(arguments, result):
            request.status = "running"
            request.updated_at_ms = self._now()
            request.progress_note = f"{tool_name} 已完成但未带有效 photo_id，截图结果尚未确认"
            return [request]
        request.status = "succeeded"
        request.updated_at_ms = self._now()
        summary = json.dumps(result, ensure_ascii=False, default=str) if result else tool_name
        request.result_summary = f"{tool_name} 成功：{summary[:240]}"
        return [request]

    def summary_lines(self, limit: int = 4) -> List[str]:
        """给系统提示词参考的近期请求状态行（有界；空表返回空列表）。"""
        self._expire()
        now = self._now()
        ordered = sorted(
            (item for item in self._requests.values() if item.status in _ACTIVE_STATUSES or now < item.expires_at_ms),
            key=lambda item: item.created_at_ms,
            reverse=True,
        )[:limit]
        lines: List[str] = []
        for item in ordered:
            detail = item.result_summary or item.progress_note
            tail = f"：{detail}" if detail else ""
            lines.append(f"{item.request_id} 对 {item.target}「{item.intent[:40]}」当前 {item.status}{tail}")
        return lines


__all__ = [
    "CrossAgentRequest",
    "CrossAgentRequestTracker",
    "DEFAULT_CROSS_REQUEST_TTL_MS",
]
