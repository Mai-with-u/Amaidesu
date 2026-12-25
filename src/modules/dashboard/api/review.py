"""场次复盘 API（``/api/v1/review``）

只读聚合面（``GET /review``）、逐句台词查看与删除（``GET/DELETE /review/speech``）、
数据包导出（``GET /review/export``）。
聚合口径见 ``services.session_review``；本层只做参数解析、装配取数与
响应/文件流编排，不含指标语义。
"""

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, Annotated, Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from src.modules.dashboard.dependencies import get_dashboard_server
from src.modules.dashboard.schemas.review import (
    ReviewExportManifest,
    ReviewSessionBrief,
    ReviewSpeechItem,
    ReviewCueItem,
    ReviewCueItems,
    ReviewSpeechItems,
    SessionReviewResponse,
    SpeechDeleteResponse,
)
from src.modules.dashboard.services.event_query import events_dir_of
from src.modules.dashboard.services.session_events import SessionEventReader
from src.modules.dashboard.services.session_review import SessionReviewAggregator
from src.modules.logging import get_logger
from src.modules.storage.repos.game_problem_feedback import feedback_snapshot_paths
from src.modules.types.session_kind import SESSION_KIND_LIVE

if TYPE_CHECKING:
    from src.modules.dashboard.server import DashboardServer

router = APIRouter()
logger = get_logger("ReviewAPI")

ServerDep = Annotated["DashboardServer", Depends(get_dashboard_server)]

# 数据包内 manifest 文件名
_MANIFEST_NAME = "manifest.json"

# 对照样本的先前场次上限（聚合器侧同样设有上限，此处只约束列表读取量）
_COMPARE_ROW_LIMIT = 10

# 复盘可视化页文件名白名单（ASCII 字母数字开头，仅字母数字点横线下划线）
_REPORT_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# 可视化页本体与其相对引用（report.css / report.js）
_REPORT_FILE_EXTS = {".html", ".css", ".js"}


def _reviews_dir_of(server: "DashboardServer") -> Optional[Path]:
    """复盘可视化页目录（logs/reviews）；诊断装配缺失时 None。"""
    writer = server.diagnostics_writer
    if writer is None:
        return None
    return Path(writer.base_dir) / "reviews"


def _parse_session_id(raw: str) -> int:
    """场次参数解析：空串返回 0（=缺省最新场）；逗号串与非整数一律 400。"""
    text = raw.strip()
    if not text:
        return 0
    if "," in text:
        raise HTTPException(status_code=400, detail="复盘只支持单场，session_id 不接受逗号分隔的多场 id")
    try:
        value = int(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"非法场次 id: {text}") from exc
    if value <= 0:
        raise HTTPException(status_code=400, detail=f"非法场次 id: {text}")
    return value


async def _resolve_session(server: "DashboardServer", sid: int) -> Dict[str, Any]:
    """按 id 取单场行；sid=0 时回退最新已结束场次（现行默认逻辑）。"""
    manager = server.session_manager
    if manager is None:
        raise HTTPException(status_code=503, detail="LiveSessionManager 未装配")
    session_repo = server.repo("sessions")
    if session_repo is None:
        raise HTTPException(status_code=503, detail="SessionRepo 未装配")

    if sid:
        row = await session_repo.get_live_session(live_session_id=sid)
        if row is None:
            raise HTTPException(status_code=404, detail=f"场次不存在: {sid}")
        return row.model_dump()

    listed = await manager.list_sessions(limit=200)
    rows = [row.model_dump() for row in listed]
    ended = [row for row in rows if row["ended_at_ms"] is not None]
    chosen = ended[0] if ended else (rows[0] if rows else None)
    if chosen is None:
        raise HTTPException(status_code=404, detail="暂无场次记录")
    return chosen


async def _compare_rows(server: "DashboardServer", current: Dict[str, Any]) -> List[Dict[str, Any]]:
    """对照样本行：当前场之前最近的正式已结束场（开始时间倒序，至多 10 场）。"""
    manager = server.session_manager
    if manager is None:
        return []
    listed = await manager.list_sessions(limit=200, kind=SESSION_KIND_LIVE)
    started = int(current["started_at_ms"])
    rows: List[Dict[str, Any]] = []
    for row in listed:
        if row.started_at_ms >= started or row.ended_at_ms is None:
            continue
        rows.append({"id": row.id, "started_at_ms": row.started_at_ms, "ended_at_ms": row.ended_at_ms})
        if len(rows) >= _COMPARE_ROW_LIMIT:
            break
    return rows


def _slow_thresholds(server: "DashboardServer") -> Dict[str, int]:
    """从 model.toml 配置取每 profile 慢调用阈值（与运行期告警同源）。"""
    thresholds: Dict[str, int] = {}
    config_service = server.config_service
    if config_service is None:
        return thresholds
    profiles = config_service.get_file_section("model", {}).get("llm_profiles", {})
    if isinstance(profiles, dict):
        for name, section in profiles.items():
            if isinstance(section, dict) and isinstance(section.get("slow_threshold_ms"), int):
                thresholds[str(name)] = int(section["slow_threshold_ms"])
    return thresholds


def _build_aggregator(server: "DashboardServer") -> SessionReviewAggregator:
    """从装配取齐聚合依赖；缺件按 None 传入由聚合器逐节降级。"""
    reader = SessionEventReader(
        event_history=server.event_history,
        events_dir=events_dir_of(server),
    )
    return SessionReviewAggregator(
        chat_repo=server.repo("chat"),
        llm_repo=server.repo("llm"),
        event_repo=server.repo("events"),
        event_reader=reader,
        tool_repo=server.repo("tool_calls"),
        viewer_repo=server.repo("viewers"),
        slow_thresholds=_slow_thresholds(server),
        reviews_dir=_reviews_dir_of(server),
    )


@router.get("", response_model=SessionReviewResponse)
async def session_review(
    server: ServerDep,
    session_id: Annotated[str, Query(description="场次 id；缺省=最新已结束场次")] = "",
) -> SessionReviewResponse:
    """单场复盘聚合。"""
    sid = _parse_session_id(session_id)
    session_row = await _resolve_session(server, sid)
    aggregator = _build_aggregator(server)
    compare_rows = await _compare_rows(server, session_row)
    return await aggregator.build(session_row, compare_rows=compare_rows)


# 台词点名用上的记忆：约#N 是承诺，档#N 是档案行（主播写进 memory_refs 列的写法）
_MEMORY_REF = re.compile(r"^\s*([约档])\s*#\s*(\d+)\s*$")


def _parse_memory_refs(text: Optional[str]) -> List[str]:
    """memory_refs 列（JSON 数组文本）→ ``约#7``、``档#41`` 这样的引用；空值、坏数据与认不出的条目按没有处理。"""
    if not text:
        return []
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    refs: List[str] = []
    for item in raw:
        matched = _MEMORY_REF.match(item) if isinstance(item, str) else None
        if matched is not None:
            refs.append(f"{matched.group(1)}#{int(matched.group(2))}")
    return refs


@router.get("/speech", response_model=ReviewSpeechItems)
async def session_speech(
    server: ServerDep,
    session_id: Annotated[int, Query(gt=0, description="场次 id（live_sessions 主键）")],
) -> ReviewSpeechItems:
    """单场逐句台词（时间正序），供运营者按句删除。"""
    chat_repo = server.repo("chat")
    if chat_repo is None:
        raise HTTPException(status_code=503, detail="对话历史仓储未装配")
    rows = await chat_repo.list_session_speech_for_settle(live_session_id=session_id)
    return ReviewSpeechItems(
        items=[
            ReviewSpeechItem(
                chat_id=row.id,
                timestamp_ms=row.timestamp_ms,
                content=row.content,
                dropped=row.dropped_at_ms is not None,
                memory_refs=_parse_memory_refs(row.memory_refs),
                emotion=row.emotion,
                emotion_intensity=row.emotion_intensity,
            )
            for row in rows
        ]
    )


@router.get("/cues", response_model=ReviewCueItems)
async def session_cues(
    server: ServerDep,
    session_id: Annotated[int, Query(gt=0, description="场次 id（live_sessions 主键）")],
) -> ReviewCueItems:
    """单场推过的记忆线索（按推送先后）：被动想起与承诺线索推了什么、谁触发的、她用上没有。"""
    repo = server.repo("memory_cue_log")
    if repo is None:
        raise HTTPException(status_code=503, detail="记忆线索记录仓储未装配")
    entries = [
        entry
        for entry in await repo.list_session_entries(live_session_id=session_id)
        if entry.card_kind != "vector_probe"
    ]
    archive_lines = await _archive_lines(server, [entry.archive_line_id for entry in entries])
    commitment_titles = await _commitment_titles(server, [entry.commitment_id for entry in entries])
    items: List[ReviewCueItem] = []
    for entry in entries:
        line = archive_lines.get(entry.archive_line_id) if entry.archive_line_id is not None else None
        if entry.archive_line_id is not None:
            label, title = f"档#{entry.archive_line_id}", line.text if line is not None else ""
        elif entry.commitment_id is not None:
            label, title = f"约#{entry.commitment_id}", commitment_titles.get(entry.commitment_id, "")
        elif entry.card_kind == "viewer_familiar":
            viewer_id = entry.detail.get("viewer_id")
            label = f"老观众#{int(viewer_id)}" if isinstance(viewer_id, int) else "老观众线索"
            title = ""
        elif entry.card_kind == "social_fact":
            fact_id = entry.detail.get("social_fact_id")
            label = f"社交事实#{int(fact_id)}" if isinstance(fact_id, int) else "社交事实"
            title = ""
        else:
            label, title = _joke_label(entry.detail), ""
        items.append(
            ReviewCueItem(
                id=entry.id,
                pushed_at_ms=entry.pushed_at_ms,
                card_kind=entry.card_kind,
                label=label,
                title=title,
                archive_line_id=entry.archive_line_id,
                commitment_id=entry.commitment_id,
                sources=list(entry.sources),
                detail=_cue_detail(entry.card_kind, entry.detail, line),
                self_triggered=entry.self_triggered,
                used_at_ms=entry.used_at_ms,
            )
        )
    return ReviewCueItems(items=items)


# 记忆线索记录里不该有的原词键：早先的记录存过触发词、地点名与老梗原词，复盘时一律不往外给
_RAW_WORD_KEYS = ("keywords", "place", "joke")


def _joke_label(detail: Dict[str, Any]) -> str:
    """老梗线索的条目写法：记录只存它在老梗栏里排第几条，不存梗的原词。"""
    index = detail.get("joke_index")
    return f"老梗第 {int(index) + 1} 条" if isinstance(index, int) else "老梗"


def _cue_detail(card_kind: str, stored: Dict[str, Any], line: Optional[Any]) -> Dict[str, Any]:
    """复盘给出的分数明细：触发词与地点名从档案行眼下的字段现查，行删了就不给。

    记录本身只存编号和分数（第几个触发词、距离、余弦），删观众、删行之后复盘里看不到原词。
    """
    # fused 是检索融合分（调参内部口径），不给运营者面
    detail = {key: value for key, value in stored.items() if key not in _RAW_WORD_KEYS and key != "fused"}
    if line is None:
        return detail
    indexes = stored.get("keyword_index")
    if isinstance(indexes, list):
        words = [
            line.keywords[index] for index in indexes if isinstance(index, int) and 0 <= index < len(line.keywords)
        ]
        if words:
            detail["keywords"] = words
    if card_kind == "place" and line.place:
        detail["place"] = line.place
    return detail


async def _archive_lines(server: Any, ids: List[Optional[int]]) -> Dict[int, Any]:
    """记忆线索指向的档案行（标题、触发词、地点现查用）；没装配档案仓储时为空（面板只显示编号）。"""
    wanted = [int(item) for item in ids if item is not None]
    archive_repo = server.repo("archive")
    if not wanted or archive_repo is None:
        return {}
    lines = await archive_repo.list_lines_by_ids(line_ids=wanted)
    return {int(line.id): line for line in lines}


async def _commitment_titles(server: Any, ids: List[Optional[int]]) -> Dict[int, str]:
    """记忆线索指向的承诺动作标题；没装配承诺仓储时为空（面板只显示编号）。"""
    titles: Dict[int, str] = {}
    commitments_repo = server.repo("commitments")
    if commitments_repo is None:
        return titles
    for commitment_id in dict.fromkeys(int(item) for item in ids if item is not None):
        commitment = await commitments_repo.get_commitment(commitment_id=commitment_id)
        if commitment is not None:
            titles[commitment_id] = commitment.what
    return titles


@router.delete("/speech/{chat_id}", response_model=SpeechDeleteResponse)
async def delete_session_speech(server: ServerDep, chat_id: int) -> SpeechDeleteResponse:
    """删一句台词：引用它的档案行一并删除，对它的承诺保留并清空原话。"""
    chat_repo = server.repo("chat")
    if chat_repo is None:
        raise HTTPException(status_code=503, detail="对话历史仓储未装配")
    result = await chat_repo.delete_speech_and_references(chat_id=chat_id)
    if result is None:
        raise HTTPException(status_code=404, detail="台词不存在（或不是主播台词）")
    return SpeechDeleteResponse(
        deleted=result.deleted,
        archive_lines_removed=result.archive_lines_removed,
        commitments_cleared=result.commitments_cleared,
    )


# ---------------------------------------------------------------------- #
# S3 数据包导出                                                          #
# ---------------------------------------------------------------------- #


# 单场时间窗覆盖的自然日序列（本地日，含首尾）
def _covered_days(start_ms: int, end_ms: int) -> List[str]:
    first = datetime.fromtimestamp(start_ms / 1000).date()
    last = datetime.fromtimestamp(end_ms / 1000).date()
    days: List[str] = []
    day = first
    while day <= last:
        days.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return days


def _git_head() -> Optional[str]:
    """当前 HEAD 完整 hash；非 git 环境（打包发行）返回 None。"""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        head = out.stdout.strip()
        return head or None
    except Exception as exc:  # noqa: BLE001 - 导出兜底路径，不阻断打包
        logger.warning(f"git rev-parse HEAD 失败，manifest 不含 git_head: {exc}")
        return None


def _collect_log_files(logs_root: Path, days: List[str]) -> List[Tuple[Path, str]]:
    """收集场次涉及自然日的日志文件 → (磁盘路径, 包内路径) 列表。

    布局：logs/app/*<日期>.jsonl、logs/events/<日期>/、logs/llm_requests/<日期>/。
    整日打包（设计定案分叉①）：日志按天轮转，零过滤零遗漏；缺失的目录/文件
    静默跳过（旁路数据允许缺失）。
    """
    pairs: List[Tuple[Path, str]] = []
    for day in days:
        app_dir = logs_root / "app"
        if app_dir.is_dir():
            for f in sorted(app_dir.glob(f"*{day}.jsonl")):
                pairs.append((f, f"logs/app/{f.name}"))
        for kind in ("events", "llm_requests"):
            day_dir = logs_root / kind / day
            if not day_dir.is_dir():
                continue
            for f in sorted(day_dir.rglob("*")):
                if f.is_file():
                    pairs.append((f, f"logs/{kind}/{day}/{f.relative_to(day_dir).as_posix()}"))
    return pairs


def _build_export_zip(
    zip_path: Path,
    brief: ReviewSessionBrief,
    window: List[int],
    logs_root: Path,
    db_path: Optional[Path],
) -> ReviewExportManifest:
    """同步构建 zip（线程池内执行）：db 副本 + 日志原样打包 + manifest。"""
    files: List[Dict[str, object]] = []
    snapshots: List[Path] = []
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if db_path is not None and db_path.exists():
            # SQLite backup API 出一致性快照副本（运行中库的逐字节拷贝可能撕裂）
            backup_path = zip_path.with_suffix(".db.tmp")
            try:
                with (
                    closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as src,
                    closing(sqlite3.connect(backup_path)) as dst,
                ):
                    src.backup(dst)
                    snapshots = feedback_snapshot_paths(dst, [brief.live_session_id])
                zf.write(backup_path, f"db/{db_path.name}")
                files.append({"path": f"db/{db_path.name}", "size_bytes": backup_path.stat().st_size})
            finally:
                backup_path.unlink(missing_ok=True)

        days = sorted(set(_covered_days(window[0], window[1])))
        # 截图可能比数据库记录先过期，缺图时仍保留记录与其余诊断材料。
        for relative in snapshots:
            photo = logs_root / "problem_feedback" / relative
            arcname = f"logs/problem_feedback/{relative.as_posix()}"
            try:
                zf.write(photo, arcname)
            except FileNotFoundError:
                logger.warning(f"复盘导出时问题反馈截图已缺失：{relative}", exc=True)
                continue
            files.append({"path": arcname, "size_bytes": zf.getinfo(arcname).file_size})
        for disk_path, arcname in _collect_log_files(logs_root, days):
            zf.write(disk_path, arcname)
            files.append({"path": arcname, "size_bytes": disk_path.stat().st_size})

        manifest = ReviewExportManifest(
            session=brief,
            window_start_ms=window[0],
            window_end_ms=window[1],
            git_head=_git_head(),
            files=files,
        )
        manifest_bytes = json.dumps(manifest.model_dump(), ensure_ascii=False, indent=2).encode("utf-8")
        zf.writestr(_MANIFEST_NAME, manifest_bytes)
    return manifest


@router.get("/export")
async def export_session_data(
    server: ServerDep,
    session_id: Annotated[str, Query(description="场次 id；缺省=最新已结束场次")] = "",
) -> FileResponse:
    """导出数据包（zip，流式下发）：db 副本 + 场次涉及自然日的日志目录原样打包。

    含观众数据（llm_requests 全文 / live_chat），manifest 注明"仅限开发组"；
    脱敏开关为后续独立需求。
    """
    sid = _parse_session_id(session_id)
    session_row = await _resolve_session(server, sid)
    brief = ReviewSessionBrief.model_validate(
        {
            "live_session_id": int(session_row["id"]),
            "title": session_row.get("title"),
            "source": str(session_row.get("source") or "manual"),
            "started_at_ms": int(session_row["started_at_ms"]),
            "ended_at_ms": session_row.get("ended_at_ms"),
        }
    )
    # 进行中场次的窗口右端取当前时刻（与聚合口径一致，日志覆盖到导出时刻）
    ended = brief.ended_at_ms if brief.ended_at_ms is not None else int(time.time() * 1000)
    window = [brief.started_at_ms, ended]

    writer = server.diagnostics_writer
    logs_root = writer.base_dir if writer is not None else Path("logs")
    db_path = server.storage_db_path

    fd, tmp_name = tempfile.mkstemp(prefix="amaidesu-review-", suffix=".zip")
    os.close(fd)
    zip_path = Path(tmp_name)

    try:
        manifest = await asyncio.to_thread(_build_export_zip, zip_path, brief, window, logs_root, db_path)
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"review-session-{brief.live_session_id}-{stamp}.zip"
    logger.info(
        f"数据包已生成: {filename}（{len(manifest.files)} 个文件，{zip_path.stat().st_size} 字节，"
        f"场次 {brief.live_session_id}）"
    )
    return FileResponse(
        path=zip_path,
        filename=filename,
        media_type="application/zip",
        background=BackgroundTask(zip_path.unlink),
    )


@router.get("/files/{filename}", summary="获取复盘可视化页及其样式脚本")
async def get_review_report_file(
    filename: str,
    server: ServerDep,
) -> FileResponse:
    """按文件名服务 logs/reviews 下的复盘页（.html）与其相对引用（.css/.js）。

    页面以相对路径引用同目录 report.css / report.js，因此 HTML 与资产
    统一从本端点出（URL 目录一致，相对引用自然解析）。
    文件名白名单 + 扩展名限制；目录未装配 / 文件不存在 → 404。
    """
    if not _REPORT_FILENAME_RE.match(filename) or Path(filename).suffix.lower() not in _REPORT_FILE_EXTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="非法文件名")
    reviews_dir = _reviews_dir_of(server)
    if reviews_dir is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="复盘页目录未装配")
    file_path = reviews_dir / filename
    if not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="复盘页不存在")
    return FileResponse(file_path)


__all__ = ["router"]
