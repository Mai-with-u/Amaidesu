"""下播签入成品提取：从本场结构化仓储读取各段签入内容与签出缓存条目类型。"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.modules.logging import get_logger
from src.modules.maigo_sync.selection import (
    MAX_SPEECH_PER_SESSION,
    NOISY_GAME_EVENT_TYPES,
    SPEECH_MASK_LABEL,
    SPEECH_MIN_CHARS,
    assemble_work_doc_body,
)
from src.modules.storage.privacy import mask_names_in_text

__all__ = [
    "CachedPersonEntry",
    "SessionArtifacts",
    "CachedPromiseEntry",
    "CachedTopicCard",
    "extract_archive_lines",
    "extract_game_events",
    "extract_interactions",
    "extract_key_speeches",
    "extract_promises",
    "extract_session_meta",
    "extract_social_facts",
    "extract_work_docs",
    "format_interaction_fact",
]

logger = get_logger("MaigoCheckinPayload")


def _clean_compact(raw: Any, *, max_len: int = 360) -> str:
    compact = " ".join(str(raw or "").split()).strip()
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def format_interaction_fact(name: str, kind: str, raw_fact: Any) -> str:
    """把玩家互动的结构化 fact（字典、JSON 串或纯文本）转成人类可读的具体事实。"""
    parsed: Any = raw_fact
    if isinstance(raw_fact, str):
        stripped = raw_fact.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = stripped
        else:
            parsed = stripped
    if isinstance(parsed, dict):
        desc = str(
            parsed.get("summary") or parsed.get("text") or parsed.get("note") or parsed.get("what") or ""
        ).strip()
        if desc:
            return _clean_compact(f"{name}：{desc}", max_len=400)
        item = str(parsed.get("item") or "").strip()
        if item:
            cnt = parsed.get("count")
            cnt_part = f"×{cnt}" if isinstance(cnt, (int, float)) and int(cnt) > 1 else ""
            return _clean_compact(f"与 {name} 互动（{kind}：{item}{cnt_part}）", max_len=400)
        count_val = parsed.get("count")
        if isinstance(count_val, (int, float)) and int(count_val) > 1:
            return _clean_compact(f"与 {name} 发生游戏互动（{kind}，共 {int(count_val)} 次）", max_len=400)
    elif isinstance(parsed, str) and parsed:
        return _clean_compact(f"{name}：{parsed}", max_len=400)
    return _clean_compact(f"与 {name} 发生游戏互动（{kind}）", max_len=400)


@dataclass(frozen=True)
class CachedPromiseEntry:
    """开播签出缓存的跨端公开约定。"""

    anchor_id: int
    content: str
    status: str
    source_branch: str
    save_id: Optional[str] = None
    # 来源群：服务端记录的约定来源群名；服务端未升级或非群聊来源时为空串
    source_group: str = ""


@dataclass
class CachedTopicCard:
    """开播签出缓存的鲜活话头条目。"""

    seed_id: int
    title: str
    summary: str
    reaction: str
    source_branch: str
    transition_hint: str
    consumed: bool = False
    # 运营内部话题标记：主播侧注入时跳过；旧服务端载荷无此键时按 False 处理
    internal: bool = False


@dataclass(frozen=True)
class CachedPersonEntry:
    """开播签出缓存的跨端熟人本地索引项。"""

    person_id: int
    platform: str
    external_id: str
    display_name: str
    prompt_hint: str


@dataclass
class SessionArtifacts:
    """签入时本场结构化成品的来源仓储集合：调用方装配一次，各提取函数按段各取所需。

    字段与仓储一一对应，未装配的来源为 ``None``，对应签入段为空（行为与逐参数传递时一致）。
    """

    archive_repo: Any = None
    commitments_repo: Any = None
    sessions_repo: Any = None
    game_player_repo: Any = None
    event_repo: Any = None
    social_fact_repo: Any = None
    chat_repo: Any = None
    viewer_repo: Any = None
    work_docs_repo: Any = None


def _repo_reader(repo: Any, method_name: str, section_label: str) -> Callable[..., Any]:
    """取仓储读方法；仓储对象在而读口缺失时当场报错，防止方法改名后该段内容静默消失。"""
    reader = getattr(repo, method_name, None)
    if not callable(reader):
        raise AttributeError(f"签入取数失败：{section_label}段缺 {method_name} 读口")
    return reader


async def extract_session_meta(artifacts: SessionArtifacts, sid: int) -> Tuple[str, Optional[int]]:
    """读取本场概览与结束时刻（失败仅记日志并降级空值）。"""
    sessions_repo = artifacts.sessions_repo
    if sessions_repo is None:
        return "", None
    get_fn = _repo_reader(sessions_repo, "get_live_session", "场次元数据")
    try:
        session = await get_fn(live_session_id=sid)
    except Exception as exc:  # noqa: BLE001 - 场次元数据读取失败不影响其余签入内容
        logger.warning(f"读取场次 {sid} 概览失败（忽略概览）: {exc}", exc=exc)
        return "", None
    if session is None:
        return "", None
    overview = str(getattr(session, "overview", None) or "").strip()
    ended_at = getattr(session, "ended_at_ms", None)
    return overview, int(ended_at) if ended_at is not None else None


async def extract_archive_lines(
    artifacts: SessionArtifacts,
    sid: int,
    *,
    fallback_save: Optional[str],
) -> List[Dict[str, Any]]:
    """从本地档案仓储提取本场整理的精炼档案行列表。"""
    archive_repo = artifacts.archive_repo
    if archive_repo is None:
        return []
    list_fn = _repo_reader(archive_repo, "list_lines", "档案行")
    try:
        rows = await list_fn(live_session_id=sid)
    except Exception as exc:  # noqa: BLE001 - 档案行读取失败跳过该段
        logger.warning(f"读取场次 {sid} 档案行失败（签入不含档案行）: {exc}", exc=exc)
        return []
    items: List[Dict[str, Any]] = []
    for row in rows or ():
        title = str(getattr(row, "text", "") or "").strip()[:200]
        if not title:
            continue
        items.append(
            {
                "title": title,
                "verbatim": str(getattr(row, "quote", "") or "").strip()[:2000],
                "highlight": bool(getattr(row, "highlight", False)),
                "save_id": (str(getattr(row, "save_id", "") or "").strip() or fallback_save),
            }
        )
    return items


def _match_checked_out_anchor(content: str, open_promises: Sequence[CachedPromiseEntry]) -> Optional[int]:
    norm = "".join(content.split())
    if not norm:
        return None
    for prom in open_promises:
        target = "".join(prom.content.split())
        if target and (target == norm or target in norm or norm in target):
            return int(prom.anchor_id)
    return None


async def extract_promises(
    artifacts: SessionArtifacts,
    *,
    sid: int,
    started_at_ms: int,
    open_promises: Sequence[CachedPromiseEntry],
    resolved_promises: Dict[int, str],
    fallback_save: Optional[str],
) -> List[Dict[str, Any]]:
    """提取本场新立或结案的公开承诺（自动跳过对特定个人承诺保护隐私）。"""
    entries: List[Dict[str, Any]] = []
    matched_anchor_ids: set[int] = set()
    commitments_repo = artifacts.commitments_repo
    if commitments_repo is not None:
        list_fn = _repo_reader(commitments_repo, "list_commitments", "公开约定")
        try:
            rows = await list_fn(limit=200)
        except Exception as exc:  # noqa: BLE001 - 承诺表读取失败仅保留显式回调
            logger.warning(f"读取场次 {sid} 承诺变更失败（跳过仓储承诺）: {exc}", exc=exc)
            rows = []
        for row in rows or ():
            if getattr(row, "has_target", False):
                continue
            created_sid = getattr(row, "created_session_id", None)
            updated_ms = int(getattr(row, "updated_at_ms", 0) or 0)
            status = str(getattr(row, "status", "open") or "open")
            is_created_here = created_sid == sid
            is_closed_here = status in ("closed", "void") and updated_ms >= started_at_ms
            if not is_created_here and not is_closed_here:
                continue
            content = str(getattr(row, "what", "") or "").strip()[:400]
            if not content:
                continue
            anchor_id = _match_checked_out_anchor(content, open_promises)
            if anchor_id is not None:
                matched_anchor_ids.add(anchor_id)
            verbatim = str(getattr(row, "close_quote", None) or getattr(row, "quote", "") or "").strip()[:2000]
            entries.append(
                {
                    "anchor_id": anchor_id,
                    "content": content,
                    "verbatim": verbatim,
                    "status": status if status in ("open", "closed", "void") else "open",
                    "save_id": (str(getattr(row, "save_id", "") or "").strip() or fallback_save),
                    "note": "",
                }
            )

    for anchor_id, status in resolved_promises.items():
        if anchor_id in matched_anchor_ids:
            continue
        ref = next((p for p in open_promises if p.anchor_id == anchor_id), None)
        entries.append(
            {
                "anchor_id": int(anchor_id),
                "content": ref.content if ref is not None else f"跨端约定#{anchor_id}",
                "verbatim": "",
                "status": status,
                "save_id": ref.save_id if ref is not None else fallback_save,
                "note": "直播间已兑现",
            }
        )
    return entries


async def extract_interactions(artifacts: SessionArtifacts, sid: int) -> List[Dict[str, Any]]:
    """提取本场游戏内玩家互动并严格剔除任何处于宽限删除状态的玩家。"""
    game_player_repo = artifacts.game_player_repo
    if game_player_repo is None:
        return []
    list_fn = _repo_reader(game_player_repo, "list_session_interactions", "玩家互动")
    get_player_fn = _repo_reader(game_player_repo, "get_player", "玩家互动")
    try:
        interactions = await list_fn(live_session_id=sid)
    except Exception as exc:  # noqa: BLE001 - 互动记录读取失败跳过该段
        logger.warning(f"读取场次 {sid} 玩家互动失败（跳过玩家互动）: {exc}", exc=exc)
        return []

    players_cache: Dict[int, Any] = {}
    results: List[Dict[str, Any]] = []
    for inter in interactions or ():
        pid = int(getattr(inter, "player_id", 0) or 0)
        if pid <= 0:
            continue
        if pid not in players_cache:
            try:
                players_cache[pid] = await get_player_fn(player_id=pid)
            except Exception as exc:  # noqa: BLE001 - 单人读取失败视为不可用
                logger.warning(f"读取玩家 {pid} 失败（跳过互动）: {exc}", exc=exc)
                players_cache[pid] = None
        player = players_cache[pid]
        if player is None or getattr(player, "forget_requested_at_ms", None) is not None:
            continue
        kind = str(getattr(inter, "kind", "") or "interaction")
        name = str(getattr(player, "name", "") or "玩家")
        fact_text = format_interaction_fact(name, kind, getattr(inter, "fact", None))
        results.append(
            {
                "platform": str(getattr(player, "game", "") or "minecraft"),
                "external_id": str(getattr(player, "uuid", "") or ""),
                "display_name": name,
                "summary": fact_text[:1000],
                "kind": kind[:64],
                "fact": fact_text[:1000],
                "visibility": "public",
            }
        )
    return results


async def extract_game_events(
    artifacts: SessionArtifacts,
    sid: int,
    *,
    fallback_save: Optional[str] = None,
    limit: int = 120,
) -> List[Dict[str, Any]]:
    """提取本场游戏进展与里程碑事件写入 L0 原件书库。"""
    event_repo = artifacts.event_repo
    if event_repo is None:
        return []
    list_fn = _repo_reader(event_repo, "list_session_game_events", "游戏事件")
    try:
        rows = await list_fn(live_session_id=sid, limit=limit)
    except Exception as exc:  # noqa: BLE001 - 单源失败不阻断签入
        logger.warning(f"读取场次 {sid} 游戏事件失败（签入跳过游戏原件）: {exc}", exc=exc)
        return []
    items: List[Dict[str, Any]] = []
    for idx, row in enumerate(rows or ()):
        etype = str(getattr(row, "event_type", "") or "").strip().lower()
        if etype in NOISY_GAME_EVENT_TYPES:
            continue
        msg = _clean_compact(getattr(row, "message", ""), max_len=800)
        if not msg:
            continue
        game = str(getattr(row, "game", "") or "game").strip()
        ts = int(getattr(row, "timestamp_ms", 0) or 0)
        save_id = str(getattr(row, "save_id", "") or "").strip() or fallback_save
        items.append(
            {
                "idempotency_key": f"checkin-ge-{sid}-{ts}-{idx}",
                "record_type": "game_event",
                "actor_role": "self",
                "visibility": "public",
                "occurred_at_ms": ts,
                "save_id": save_id,
                "title": f"{game}:{etype or 'event'}"[:120],
                "content": msg,
                "verbatim": "",
                "metadata": {"game": game, "event_type": etype},
            }
        )
    return items


async def extract_key_speeches(
    artifacts: SessionArtifacts,
    sid: int,
    *,
    fallback_save: Optional[str] = None,
    min_chars: int = SPEECH_MIN_CHARS,
    max_items: int = MAX_SPEECH_PER_SESSION,
) -> List[Dict[str, Any]]:
    """提取本场已播出的主播高信噪比台词（剔除未播出 dropped 行并遮去观众昵称）写入 L0。

    选材阈值与遮名标签复用 ``selection.py`` 的同一套常量，与回填路径保持一致。
    """
    chat_repo = artifacts.chat_repo
    viewer_repo = artifacts.viewer_repo
    if chat_repo is None:
        return []
    list_fn = _repo_reader(chat_repo, "list_session_speech_for_settle", "主播台词")
    try:
        rows = await list_fn(live_session_id=sid)
    except Exception as exc:  # noqa: BLE001 - 单源失败不阻断签入
        logger.warning(f"读取场次 {sid} 主播台词失败（签入跳过台词原件）: {exc}", exc=exc)
        return []

    known_names: List[str] = []
    names_fn = getattr(viewer_repo, "list_known_names", None) if viewer_repo is not None else None
    if callable(names_fn):
        try:
            known_names = [str(n) for n in (await names_fn() or ()) if n]
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"读取已知观众昵称失败（继续按原台词脱敏）: {exc}", exc=exc)

    items: List[Dict[str, Any]] = []
    for row in rows or ():
        if len(items) >= max_items:
            break
        if getattr(row, "dropped_at_ms", None) is not None:
            continue
        raw_text = _clean_compact(getattr(row, "content", ""), max_len=600)
        if len(raw_text) < min_chars:
            continue
        masked = mask_names_in_text(raw_text, known_names, SPEECH_MASK_LABEL)
        chat_id = int(getattr(row, "id", 0) or 0)
        ts = int(getattr(row, "timestamp_ms", 0) or 0)
        items.append(
            {
                "idempotency_key": f"checkin-speech-{sid}-{chat_id or len(items)}",
                "record_type": "speech",
                "actor_role": "self",
                "visibility": "public",
                "occurred_at_ms": ts,
                "save_id": fallback_save,
                "title": "主播原话",
                "content": masked,
                "verbatim": masked,
                "metadata": {},
            }
        )
    return items


async def extract_work_docs(
    artifacts: SessionArtifacts,
    sid: int,
    *,
    save_id: Optional[str],
    game: str = "minecraft",
    occurred_at_ms: int = 0,
) -> List[Dict[str, Any]]:
    """提取当前游戏存档的工作笔记、未完待办与钉住规矩作为 L0 存档原件。"""
    work_docs_repo = artifacts.work_docs_repo
    if work_docs_repo is None or not save_id:
        return []
    get_fn = _repo_reader(work_docs_repo, "get_work_docs", "存档工作笔记")
    try:
        doc = await get_fn(game=game, save_id=save_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"读取存档 {save_id} 工作笔记失败（跳过）: {exc}", exc=exc)
        return []
    if doc is None:
        return []
    # 截断与拼装规则复用 selection 的共享实现，与回填路径逐字一致
    notebook = str(getattr(doc, "notebook", "") or "")
    open_todos = [
        str(t.get("content") or "").strip()
        for t in (getattr(doc, "todos", None) or ())
        if isinstance(t, dict)
        and str(t.get("status") or "pending").lower() not in ("completed", "done", "cancelled", "canceled")
        and str(t.get("content") or "").strip()
    ]
    rules = [str(r).strip() for r in (getattr(doc, "pinned_rules", None) or ()) if isinstance(r, str) and r.strip()]
    body = assemble_work_doc_body(notebook, open_todos, rules)
    if not body:
        return []
    save_name = _clean_compact(getattr(doc, "save_name", ""), max_len=80) or save_id
    ts = int(getattr(doc, "updated_at_ms", 0) or occurred_at_ms)
    return [
        {
            "idempotency_key": f"checkin-workdoc-{sid}-{save_id}-{ts}",
            "record_type": "work_doc",
            "actor_role": "self",
            "visibility": "public",
            "occurred_at_ms": ts,
            "save_id": save_id,
            "title": f"存档工作笔记（{save_name}）"[:200],
            "content": body,
            "verbatim": "",
            "metadata": {"game": game},
        }
    ]


async def extract_social_facts(
    artifacts: SessionArtifacts,
    *,
    sid: int,
    save_id: Optional[str] = None,
    limit: int = 80,
) -> List[Dict[str, Any]]:
    """提取当前游戏环境现行社交事实，映射为 MaiGO L2 实体关系事实边。"""
    social_fact_repo = artifacts.social_fact_repo
    if social_fact_repo is None:
        return []
    list_fn = _repo_reader(social_fact_repo, "list_active_facts", "游戏社交事实")
    try:
        rows = await list_fn(save_id=save_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"读取场次 {sid} 游戏社交事实失败（跳过）: {exc}", exc=exc)
        return []
    items: List[Dict[str, Any]] = []
    for fact in rows or ():
        text = _clean_compact(getattr(fact, "text", ""), max_len=800)
        if not text:
            continue
        fid = int(getattr(fact, "id", 0) or 0)
        game = str(getattr(fact, "game", "") or "minecraft").strip()
        f_save = str(getattr(fact, "save_id", "") or "").strip() or save_id
        save_name = _clean_compact(getattr(fact, "save_name", ""), max_len=80) or f_save or game
        fkind = str(getattr(fact, "kind", "") or "social_fact").strip()
        quote = _clean_compact(getattr(fact, "quote", ""), max_len=600)
        upd_ms = int(getattr(fact, "updated_at_ms", 0) or getattr(fact, "created_at_ms", 0) or 0)
        items.append(
            {
                "idempotency_key": f"amaidesu-sf-{fid}-{upd_ms}",
                "subject": {
                    "entity_type": "project" if f_save else "concept",
                    "canonical_key": f"{game}:{f_save or 'global'}",
                    "name": save_name,
                    "save_id": f_save,
                    "visibility": "public",
                    "seen_at_ms": upd_ms,
                },
                "predicate": fkind,
                "object_text": fkind,
                "fact_text": text,
                "quote": quote,
                "visibility": "public",
                "save_id": f_save,
                "external_episode_id": str(sid),
                "occurred_at_ms": upd_ms,
            }
        )
    return items
