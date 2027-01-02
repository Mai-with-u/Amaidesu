"""运营者用的发言标注小工具：对某场直播的"解说要点 → 实际发言"逐条人工标注。

每条发言列出当次驱动它的解说要点与实际说出口的台词，运营者在本地网页上逐条
判合格、勾选违反的发言形态判据、亲笔改写并写备注；标注结果按条目 upsert 到
``.local/annotation/<场次id>.jsonl``（JSON Lines，一行一条，目录不入版本库）。

用法示例::

    uv run python scripts/annotation_ui.py              # 取最新一场已结束的场次，127.0.0.1:18765
    uv run python scripts/annotation_ui.py 114          # 指定场次 id
    uv run python scripts/annotation_ui.py 114 --port 9000
    uv run python scripts/annotation_ui.py --check 114  # 只打印提取统计与前 5 对样例，不启服务

数据来源：

- ``data/amaidesu.db``（SQLite，URI 只读方式打开，不对运行中的实例加写锁）：
  ``live_sessions`` 取场次（只列 ``ended_at_ms`` 非空的已结束场次）；
  ``llm_requests`` 取 ``profile_name='replier'`` 的行，``response_content`` 是
  实际说出口的台词，行按 ``timestamp_ms`` 升序。
- ``llm_requests.preview_text`` 只是 50 字截断预览，不含要点段；发给回复器的
  完整提示词写在诊断落盘 ``logs/llm_requests/<YYYY-MM-DD>/<HH>.jsonl``（本地
  时间分目录，一行一条 JSON，行键 ``request_id``）。提示词正文中写侧渲染的
  ``topic_summary:`` 行即当次解说要点，``reply_guidance:`` / ``target`` 行为
  辅助信息；提取不到要点段的行照常列出、标"无要点（规划器/回复通道）"。
- 判据勾选项来自 ``.agents/skills/livestream-review/references/speech-style-criteria.md``
  表格首列；表格解析不出时页面上退化为手填文本框。

只读数据库与诊断文件；磁盘写入仅限 ``.local/annotation/``。控制台提示输出纯
ASCII（Windows GBK 控制台兼容），页面内容 UTF-8。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = REPO_ROOT / "data" / "amaidesu.db"
LOGS_ROOT = REPO_ROOT / "logs"
OUTPUT_DIR = REPO_ROOT / ".local" / "annotation"
CRITERIA_PATH = REPO_ROOT / ".agents" / "skills" / "livestream-review" / "references" / "speech-style-criteria.md"

REPLIER_PROFILE = "replier"
DEFAULT_PORT = 18765
SAMPLE_PAIR_COUNT = 5
SAMPLE_TEXT_LIMIT = 80

#: 要点占位写法：提示词里 topic_summary 为空时写侧渲染的就是这串字面量
POINT_PLACEHOLDER = "（无特定话题）"
#: 提示词里没有要点段（纯弹幕 / 游戏事件短提示等规划器与回复通道直通轮）
NO_POINT_LABEL = "无要点（规划器/回复通道）"
#: 该行对应的诊断正文文件缺失或行未落盘
MISSING_PAYLOAD_LABEL = "无要点（提示词正文未落盘）"

#: 标注文件的读改写串行锁（ThreadingHTTPServer 下并发请求共用一份落盘文件）
ANNOTATION_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# 数据读取
# --------------------------------------------------------------------------


@dataclass
class SessionInfo:
    """一场已结束的直播场次（live_sessions 单行）。"""

    session_id: int
    started_at_ms: int
    ended_at_ms: int
    title: str


@dataclass
class ReplierRow:
    """llm_requests 表里一行回复器请求（当次实际发言取 response_content）。"""

    request_id: str
    timestamp_ms: int
    response_content: str


@dataclass
class PlanFields:
    """从完整提示词正文里提取出的本次发言要点与辅助信息。"""

    point: str = ""
    target: str = ""
    guidance: str = ""
    payload_found: bool = True

    @property
    def has_point(self) -> bool:
        """要点段真实存在（非空且不是写侧的空话题占位写法）。"""
        return bool(self.point) and self.point != POINT_PLACEHOLDER

    @property
    def point_label(self) -> str:
        """要点缺失时的展示文案。"""
        if self.has_point:
            return ""
        if not self.payload_found:
            return MISSING_PAYLOAD_LABEL
        return NO_POINT_LABEL


def open_db_readonly(db_path: Path) -> sqlite3.Connection:
    """以 URI 只读方式打开数据库，避免对运行中的实例加锁。"""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def pick_session(conn: sqlite3.Connection, session_id: Optional[int]) -> Optional[SessionInfo]:
    """取目标场次：指定 id 时要求该场已结束；未指定时取最新一场已结束的场次。"""
    cursor = conn.cursor()
    if session_id is not None:
        cursor.execute(
            "SELECT id, started_at_ms, ended_at_ms, title FROM live_sessions WHERE id = ? AND ended_at_ms IS NOT NULL",
            (session_id,),
        )
    else:
        cursor.execute(
            "SELECT id, started_at_ms, ended_at_ms, title FROM live_sessions"
            " WHERE ended_at_ms IS NOT NULL ORDER BY started_at_ms DESC LIMIT 1"
        )
    row = cursor.fetchone()
    if row is None:
        return None
    return SessionInfo(
        session_id=int(row[0]),
        started_at_ms=int(row[1]),
        ended_at_ms=int(row[2]),
        title=str(row[3] or ""),
    )


def fetch_replier_rows(conn: sqlite3.Connection, session_id: int) -> List[ReplierRow]:
    """取该场次全部回复器请求行，按 timestamp_ms 升序。"""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT request_id, timestamp_ms, response_content FROM llm_requests"
        " WHERE profile_name = ? AND live_session_id = ? ORDER BY timestamp_ms ASC",
        (REPLIER_PROFILE, session_id),
    )
    rows: List[ReplierRow] = []
    for request_id, timestamp_ms, response_content in cursor.fetchall():
        rows.append(
            ReplierRow(
                request_id=str(request_id or ""),
                timestamp_ms=int(timestamp_ms),
                response_content="" if response_content is None else str(response_content),
            )
        )
    return rows


def payload_file_path(logs_root: Path, timestamp_ms: int) -> Path:
    """诊断流文件路径：<logs_root>/llm_requests/<YYYY-MM-DD>/<HH>.jsonl（本地时间）。

    与写侧 DiagnosticsWriter.stream_path 的目录版式一致，这里只按读侧需要重算。
    """
    moment = datetime.fromtimestamp(timestamp_ms / 1000)
    return logs_root / "llm_requests" / moment.strftime("%Y-%m-%d") / (moment.strftime("%H") + ".jsonl")


def prompt_text_of(record: dict) -> str:
    """从单条诊断记录里取发给回复器的提示词正文（首个消息的首个文本分段）。"""
    params = record.get("request_params")
    if not isinstance(params, dict):
        return ""
    messages = params.get("messages")
    if not isinstance(messages, list) or not messages:
        return ""
    first = messages[0]
    if not isinstance(first, dict):
        return ""
    parts = first.get("parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], str):
        return parts[0]
    content = first.get("content")
    return content if isinstance(content, str) else ""


def load_prompt_texts(logs_root: Path, rows: List[ReplierRow]) -> Dict[str, str]:
    """按行时刻分组回查诊断正文文件，返回 request_id → 提示词正文。

    文件缺失、单行 JSON 损坏或 request_id 未命中都不报错：正文缺失的行不在
    返回字典里，由调用方按"未落盘"标注。每份文件只读一遍，只保留本场次需要
    的行，其余记录解析后即丢弃。
    """
    wanted_by_file: Dict[Path, set] = {}
    for row in rows:
        wanted_by_file.setdefault(payload_file_path(logs_root, row.timestamp_ms), set()).add(row.request_id)

    texts: Dict[str, str] = {}
    for path, wanted_ids in wanted_by_file.items():
        if not path.is_file():
            continue
        remaining = set(wanted_ids)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    if not remaining:
                        break
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    request_id = record.get("request_id")
                    if request_id in remaining:
                        remaining.discard(request_id)
                        texts[str(request_id)] = prompt_text_of(record)
        except OSError:
            continue
    return texts


#: 要点行与辅助行在提示词正文里的行首标记（写侧发言要点渲染函数的输出格式）
POINT_PREFIX = "topic_summary:"
GUIDANCE_PREFIX = "reply_guidance:"
TARGET_ORIGINAL_PREFIX = "target 原文:"
TARGET_PREFIX = "target:"


def extract_plan_fields(prompt_text: str, *, payload_found: bool = True) -> PlanFields:
    """从提示词正文提取（解说要点, 回应对象, 回复指引）。

    逐行做行首锚定匹配，各取最后一次出现的值；标记找不到、字段为空都不抛错，
    调用方据 ``has_point`` 归类展示。
    """
    point = ""
    guidance = ""
    target_original = ""
    target_plain = ""
    for line in prompt_text.splitlines():
        if line.startswith(POINT_PREFIX):
            point = line[len(POINT_PREFIX) :].strip()
        elif line.startswith(GUIDANCE_PREFIX):
            guidance = line[len(GUIDANCE_PREFIX) :].strip()
        elif line.startswith(TARGET_ORIGINAL_PREFIX):
            target_original = line[len(TARGET_ORIGINAL_PREFIX) :].strip()
        elif line.startswith(TARGET_PREFIX):
            target_plain = line[len(TARGET_PREFIX) :].strip()
    return PlanFields(
        point=point,
        target=target_original or target_plain,
        guidance=guidance,
        payload_found=payload_found,
    )


# --------------------------------------------------------------------------
# 判据选项与标注落盘
# --------------------------------------------------------------------------


def load_criteria(criteria_path: Path) -> List[str]:
    """读判据清单文件，取各表格行首列的判据名（保持文档出现顺序、去重）。

    解析容错：文件缺失或表格解析不出时返回空列表，页面上退化为手填文本框。
    """
    if not criteria_path.is_file():
        return []
    try:
        text = criteria_path.read_text(encoding="utf-8")
    except OSError:
        return []
    names: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells or not cells[0]:
            continue
        first = cells[0]
        if first == "判据" or set(first) <= set("-: "):
            continue
        if first not in names:
            names.append(first)
    return names


def annotation_file_path(output_dir: Path, session_id: int) -> Path:
    """单场标注结果文件路径：<output_dir>/<场次id>.jsonl。"""
    return output_dir / f"{session_id}.jsonl"


def load_annotations(path: Path) -> Dict[str, dict]:
    """读已有标注（request_id → 记录 dict）；文件缺失或坏行跳过，不崩。"""
    if not path.is_file():
        return {}
    entries: Dict[str, dict] = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("request_id"):
                    entries[str(record["request_id"])] = record
    except OSError:
        return {}
    return entries


def count_annotated(entries: Dict[str, dict]) -> int:
    """已标注条数：判了合格或不合格的才算（只写备注/改写不算标完）。"""
    return sum(1 for record in entries.values() if record.get("verdict") in ("pass", "fail"))


def write_annotations(path: Path, entries: Dict[str, dict]) -> None:
    """全量写回标注文件（临时文件 + 原子替换），按条目时刻排序保持文件稳定。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".jsonl.tmp")
    ordered = sorted(entries.values(), key=lambda record: int(record.get("timestamp_ms") or 0))
    with open(tmp_path, "w", encoding="utf-8") as handle:
        for record in ordered:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    tmp_path.replace(path)


def save_annotation(path: Path, record: dict) -> int:
    """按 request_id upsert 一条标注，返回现存已标条数。

    须在 ANNOTATION_LOCK 保护下调用；整条清除（删除）由调用方走 load/pop/write。
    """
    entries = load_annotations(path)
    entries[str(record["request_id"])] = record
    write_annotations(path, entries)
    return count_annotated(entries)


def build_item(row: ReplierRow, prompt_text: Optional[str], annotation: Optional[dict]) -> dict:
    """一行数据库记录 + 正文提取结果 + 已存标注 → 页面条目 JSON。"""
    if prompt_text is None:
        fields = extract_plan_fields("", payload_found=False)
    else:
        fields = extract_plan_fields(prompt_text)
    moment = datetime.fromtimestamp(row.timestamp_ms / 1000)
    return {
        "request_id": row.request_id,
        "timestamp_ms": row.timestamp_ms,
        "time": moment.strftime("%H:%M:%S"),
        "point": fields.point if fields.has_point else "",
        "point_label": fields.point_label,
        "target": fields.target,
        "guidance": fields.guidance,
        "reply": row.response_content,
        "annotation": annotation,
    }


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------


class AnnotationHandler(BaseHTTPRequestHandler):
    """本地标注页的请求处理：单页 HTML + 两个 JSON 接口。

    会话数据（场次、行、正文、判据、落盘路径）由 main() 在装配时注入类属性，
    服务进程内只服务这一个场次。
    """

    session: SessionInfo
    rows: List[ReplierRow]
    prompt_texts: Dict[str, str]
    criteria: List[str]
    annotation_path: Path

    def log_message(self, format_string: str, *args: object) -> None:
        """静默逐请求访问日志：控制台只保留工具自身的关键提示（纯 ASCII）。"""

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self) -> None:
        body = HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send_html()
            return
        if path == "/api/data":
            with ANNOTATION_LOCK:
                entries = load_annotations(self.annotation_path)
            items = [
                build_item(row, self.prompt_texts.get(row.request_id), entries.get(row.request_id)) for row in self.rows
            ]
            session_payload = {
                "id": self.session.session_id,
                "title": self.session.title,
                "started_at_ms": self.session.started_at_ms,
                "ended_at_ms": self.session.ended_at_ms,
            }
            self._send_json(
                {
                    "session": session_payload,
                    "items": items,
                    "criteria": self.criteria,
                    "annotated": count_annotated(entries),
                }
            )
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/api/annotate":
            self._send_json({"error": "not found"}, status=404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 65536:
            self._send_json({"error": "bad body"}, status=400)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json({"error": "bad json"}, status=400)
            return
        if not isinstance(body, dict):
            self._send_json({"error": "bad json"}, status=400)
            return
        request_id = str(body.get("request_id") or "")
        row_by_id = {row.request_id: row for row in self.rows}
        if request_id not in row_by_id:
            self._send_json({"error": "unknown request_id"}, status=400)
            return

        verdict = str(body.get("verdict") or "")
        violations = [str(item) for item in (body.get("violations") or []) if str(item).strip()]
        rewrite = str(body.get("rewrite") or "").strip()
        note = str(body.get("note") or "").strip()

        if verdict in ("pass", "fail") or violations or rewrite or note:
            # 合格时 violations 不落盘（判合格即没有违反判据）；判了合格/不合格、
            # 或只写了判据/改写/备注的半成品，都按条目 upsert 落盘
            record = {
                "request_id": request_id,
                "timestamp_ms": row_by_id[request_id].timestamp_ms,
                "verdict": verdict if verdict in ("pass", "fail") else "",
                "violations": violations if verdict == "fail" else [],
                "rewrite": rewrite,
                "note": note,
                "updated_at_ms": int(time.time() * 1000),
            }
            with ANNOTATION_LOCK:
                annotated = save_annotation(self.annotation_path, record)
        else:
            # 清除标注：整条为空时从文件里去掉
            with ANNOTATION_LOCK:
                entries = load_annotations(self.annotation_path)
                entries.pop(request_id, None)
                write_annotations(self.annotation_path, entries)
                annotated = count_annotated(entries)
        self._send_json({"ok": True, "annotated": annotated})


# --------------------------------------------------------------------------
# 页面
# --------------------------------------------------------------------------


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>发言标注</title>
<style>
  :root { --line: #d8d8d8; --muted: #777; --ok: #2e7d32; --bad: #b3402a; --bg: #fafafa; }
  body { font-family: system-ui, "Microsoft YaHei", sans-serif; margin: 0; background: var(--bg); color: #222; }
  header { position: sticky; top: 0; background: #fff; border-bottom: 1px solid var(--line); padding: 10px 16px; z-index: 5; }
  header h1 { font-size: 16px; margin: 0 0 4px; }
  #progress { font-size: 14px; color: #333; }
  #filter { margin-left: 16px; font-size: 14px; }
  main { max-width: 900px; margin: 0 auto; padding: 12px 16px 60px; }
  .card { background: #fff; border: 1px solid var(--line); border-radius: 6px; padding: 10px 14px; margin: 10px 0; }
  .card.pass { border-left: 4px solid var(--ok); }
  .card.fail { border-left: 4px solid var(--bad); }
  .meta { font-size: 13px; color: var(--muted); margin-bottom: 4px; display: flex; gap: 10px; align-items: baseline; }
  .idx { font-weight: bold; color: #333; }
  .badge { font-size: 12px; padding: 1px 8px; border-radius: 8px; border: 1px solid var(--line); }
  .badge.pass { color: var(--ok); border-color: var(--ok); }
  .badge.fail { color: var(--bad); border-color: var(--bad); }
  .point { white-space: pre-wrap; margin: 2px 0 6px; }
  .point.nopoint { color: var(--muted); font-style: italic; }
  .aux { font-size: 12px; color: var(--muted); white-space: pre-wrap; margin: 0 0 6px; }
  .reply { white-space: pre-wrap; background: #f2f6ff; border-radius: 4px; padding: 6px 10px; margin: 4px 0 8px; }
  .reply.empty { color: var(--muted); font-style: italic; background: transparent; padding: 0; }
  .ops { border-top: 1px dashed var(--line); padding-top: 8px; }
  .ops button { margin-right: 6px; padding: 3px 12px; cursor: pointer; }
  .ops button.active-pass { background: var(--ok); color: #fff; border: none; }
  .ops button.active-fail { background: var(--bad); color: #fff; border: none; }
  .crit { margin: 8px 0; display: flex; flex-wrap: wrap; gap: 4px 14px; }
  .crit label { font-size: 13px; white-space: nowrap; }
  .crit.disabled { opacity: 0.45; pointer-events: none; }
  textarea { width: 100%; box-sizing: border-box; font: inherit; margin: 4px 0; padding: 4px 8px; }
  .savestate { font-size: 12px; color: var(--muted); margin-left: 8px; }
  .critfree { width: 100%; }
</style>
</head>
<body>
<header>
  <h1 id="session-title">载入中…</h1>
  <div>
    <span id="progress"></span>
    <label id="filter"><input type="checkbox" id="only-unannotated"> 只看未标</label>
  </div>
</header>
<main id="list"></main>
<script>
"use strict";
var CRITERIA = [];
var ITEMS = [];
var SAVED = {};   // request_id -> {verdict, violations, rewrite, note}
var ONLY_UNANNOTATED = false;

function fmtDate(ms) {
  var d = new Date(ms);
  function p(n) { return (n < 10 ? "0" : "") + n; }
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
}

function updateProgress(annotated, total) {
  document.getElementById("progress").textContent = "已标 " + annotated + " / 总数 " + total;
}

function badgeFor(a) {
  if (!a || !a.verdict) return null;
  if (a.verdict === "pass") return ["pass", "合格"];
  var n = (a.violations || []).length;
  return ["fail", "不合格" + (n ? " · " + n + " 项" : "")];
}

function make(tag, cls, text) {
  var el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined && text !== null) el.textContent = text;
  return el;
}

function buildCard(it, index) {
  var a = SAVED[it.request_id] || null;
  var card = make("div", "card");
  if (a && a.verdict === "pass") card.classList.add("pass");
  if (a && a.verdict === "fail") card.classList.add("fail");

  var meta = make("div", "meta");
  meta.appendChild(make("span", "idx", "#" + (index + 1)));
  meta.appendChild(make("span", null, it.time));
  var badge = badgeFor(a);
  if (badge) meta.appendChild(make("span", "badge " + badge[0], badge[1]));
  card.appendChild(meta);

  if (it.point) {
    card.appendChild(make("div", "point", it.point));
  } else {
    card.appendChild(make("div", "point nopoint", it.point_label || "无要点"));
  }
  var auxParts = [];
  if (it.target) auxParts.push("回应对象: " + it.target);
  if (it.guidance) auxParts.push("回复指引: " + it.guidance);
  if (auxParts.length) card.appendChild(make("div", "aux", auxParts.join("\\n")));

  if (it.reply) {
    card.appendChild(make("div", "reply", it.reply));
  } else {
    card.appendChild(make("div", "reply empty", "（无响应）"));
  }

  // ---- 操作区 ----
  var ops = make("div", "ops");
  var btnPass = make("button", null, "合格");
  var btnFail = make("button", null, "不合格");
  var btnClear = make("button", null, "清除标注");
  var saveState = make("span", "savestate", "");
  ops.appendChild(btnPass);
  ops.appendChild(btnFail);
  ops.appendChild(btnClear);
  ops.appendChild(saveState);

  var critBox = make("div", "crit");
  var checks = [];
  var isFreeInput = CRITERIA.length === 0;
  if (!isFreeInput) {
    CRITERIA.forEach(function (name) {
      var lab = document.createElement("label");
      var box = document.createElement("input");
      box.type = "checkbox";
      box.value = name;
      box.checked = !!(a && a.verdict === "fail" && (a.violations || []).indexOf(name) >= 0);
      lab.appendChild(box);
      lab.appendChild(document.createTextNode(" " + name));
      critBox.appendChild(lab);
      checks.push(box);
    });
  } else {
    var freeInput = document.createElement("input");
    freeInput.type = "text";
    freeInput.className = "critfree";
    freeInput.placeholder = "违反的判据（逗号分隔；判据清单未解析出，改为手填）";
    freeInput.value = a && a.verdict === "fail" ? (a.violations || []).join("，") : "";
    critBox.appendChild(freeInput);
    checks.push(freeInput);
  }
  critBox.classList.toggle("disabled", !isFreeInput && !(a && a.verdict === "fail"));

  var rewrite = document.createElement("textarea");
  rewrite.rows = 2;
  rewrite.placeholder = "亲笔改写（可选）";
  rewrite.value = a && a.rewrite ? a.rewrite : "";
  var note = document.createElement("textarea");
  note.rows = 2;
  note.placeholder = "备注（可选）";
  note.value = a && a.note ? a.note : "";

  ops.appendChild(critBox);
  ops.appendChild(rewrite);
  ops.appendChild(note);
  card.appendChild(ops);

  function markSaved() {
    saveState.textContent = "已保存 " + new Date().toLocaleTimeString();
  }

  function collectViolations() {
    if (isFreeInput) {
      var raw = checks[0].value;
      return raw ? raw.split(/[，,、]/).map(function (s) { return s.trim(); }).filter(Boolean) : [];
    }
    return checks.filter(function (b) { return b.checked; }).map(function (b) { return b.value; });
  }

  function applyLocal(a2) {
    card.classList.remove("pass", "fail");
    if (a2 && a2.verdict === "pass") card.classList.add("pass");
    if (a2 && a2.verdict === "fail") card.classList.add("fail");
    var b = badgeFor(a2);
    var old = meta.querySelector(".badge");
    if (old) old.remove();
    if (b) meta.appendChild(make("span", "badge " + b[0], b[1]));
    if (ONLY_UNANNOTATED) card.style.display = (a2 && a2.verdict) ? "none" : "";
  }

  function push(a2) {
    fetch("/api/annotate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        request_id: it.request_id,
        verdict: a2 ? a2.verdict : "",
        violations: a2 ? a2.violations : [],
        rewrite: a2 ? a2.rewrite : "",
        note: a2 ? a2.note : ""
      })
    }).then(function (res) { return res.json(); }).then(function (data) {
      if (data && typeof data.annotated === "number") {
        updateProgress(data.annotated, ITEMS.length);
      }
      markSaved();
    }).catch(function () {
      saveState.textContent = "保存失败，请重试";
    });
  }

  function setVerdict(verdict) {
    var a2 = Object.assign({}, SAVED[it.request_id] || { violations: [], rewrite: "", note: "" });
    a2.verdict = verdict;
    a2.violations = verdict === "pass" ? [] : collectViolations();
    SAVED[it.request_id] = a2;
    btnPass.className = verdict === "pass" ? "active-pass" : "";
    btnFail.className = verdict === "fail" ? "active-fail" : "";
    if (!isFreeInput) checks.forEach(function (b) { b.checked = a2.violations.indexOf(b.value) >= 0; });
    critBox.classList.toggle("disabled", !isFreeInput && verdict !== "fail");
    applyLocal(a2);
    push(a2);
  }

  btnPass.addEventListener("click", function () { setVerdict("pass"); });
  btnFail.addEventListener("click", function () { setVerdict("fail"); });
  btnClear.addEventListener("click", function () {
    delete SAVED[it.request_id];
    btnPass.className = ""; btnFail.className = "";
    if (!isFreeInput) checks.forEach(function (b) { b.checked = false; });
    else checks[0].value = "";
    rewrite.value = ""; note.value = "";
    critBox.classList.toggle("disabled", !isFreeInput);
    applyLocal(null);
    push(null);
  });

  checks.forEach(function (b) {
    b.addEventListener("change", function () {
      var a2 = Object.assign({}, SAVED[it.request_id] || { rewrite: "", note: "" });
      a2.verdict = "fail";
      a2.violations = collectViolations();
      SAVED[it.request_id] = a2;
      btnPass.className = ""; btnFail.className = "active-fail";
      critBox.classList.remove("disabled");
      applyLocal(a2);
      push(a2);
    });
  });
  rewrite.addEventListener("change", function () {
    var a2 = Object.assign({}, SAVED[it.request_id] || { verdict: "", violations: [] });
    a2.rewrite = rewrite.value.trim();
    SAVED[it.request_id] = a2;
    applyLocal(a2);
    push(a2);
  });
  note.addEventListener("change", function () {
    var a2 = Object.assign({}, SAVED[it.request_id] || { verdict: "", violations: [] });
    a2.note = note.value.trim();
    SAVED[it.request_id] = a2;
    applyLocal(a2);
    push(a2);
  });

  return card;
}

function render() {
  var list = document.getElementById("list");
  list.textContent = "";
  ITEMS.forEach(function (it, index) {
    var a = SAVED[it.request_id];
    if (ONLY_UNANNOTATED && a && a.verdict) return;
    list.appendChild(buildCard(it, index));
  });
}

function load() {
  fetch("/api/data").then(function (res) { return res.json(); }).then(function (data) {
    CRITERIA = data.criteria || [];
    ITEMS = data.items || [];
    ITEMS.forEach(function (it) {
      if (it.annotation) SAVED[it.request_id] = it.annotation;
    });
    var s = data.session || {};
    document.getElementById("session-title").textContent =
      "场次 #" + s.id + "  " + fmtDate(s.started_at_ms) + " - " + fmtDate(s.ended_at_ms) + "  " + (s.title || "");
    updateProgress(data.annotated || 0, ITEMS.length);
    render();
  });
}

document.getElementById("only-unannotated").addEventListener("change", function (ev) {
  ONLY_UNANNOTATED = ev.target.checked;
  render();
});

load();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def truncate_text(text: str, limit: int) -> str:
    """样例展示用截断：超长加省略号，换行折成空格。"""
    flat = text.replace("\n", " ")
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "..."


def run_check(session: SessionInfo, rows: List[ReplierRow], prompt_texts: Dict[str, str]) -> None:
    """自验输出：有要点/无要点统计与前 5 对样例（要点截到 80 字防刷屏）。

    控制台自身的提示文案是纯 ASCII；样例数据本身是中文，按 GBK 控制台兜底
    （不可编码字符替换显示，不崩溃）。
    """
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, OSError):
        pass
    with_point = without_point = payload_missing = 0
    for row in rows:
        text = prompt_texts.get(row.request_id)
        if text is None:
            payload_missing += 1
        elif extract_plan_fields(text).has_point:
            with_point += 1
        else:
            without_point += 1
    print(
        f"session {session.session_id} rows={len(rows)}"
        f" with_point={with_point} no_point={without_point} payload_missing={payload_missing}"
    )
    print(f"first {SAMPLE_PAIR_COUNT} pairs (point truncated to {SAMPLE_TEXT_LIMIT} chars):")
    shown = 0
    for index, row in enumerate(rows, start=1):
        if shown >= SAMPLE_PAIR_COUNT:
            break
        text = prompt_texts.get(row.request_id)
        if text is None:
            continue
        fields = extract_plan_fields(text)
        if not fields.has_point:
            continue
        shown += 1
        moment = datetime.fromtimestamp(row.timestamp_ms / 1000).strftime("%H:%M:%S")
        print(f"[{index}] {moment}")
        print(f"    point: {truncate_text(fields.point, SAMPLE_TEXT_LIMIT)}")
        print(f"    reply: {truncate_text(row.response_content, SAMPLE_TEXT_LIMIT)}")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """命令行参数：场次 id（缺省取最新一场已结束的场次）与端口。"""
    parser = argparse.ArgumentParser(
        prog="annotation_ui",
        description="解说要点 -> 实际发言 的人工标注小工具（数据只读，标注写 .local/annotation/）",
    )
    parser.add_argument("session_id", nargs="?", type=int, help="live_sessions 的场次 id，缺省取最新一场已结束的场次")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"本地服务端口，默认 {DEFAULT_PORT}")
    parser.add_argument("--check", action="store_true", help="只打印提取统计与样例，不启动网页服务")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """装配数据并启动服务；返回进程退出码。"""
    args = parse_args(argv)
    conn = open_db_readonly(DB_PATH)
    try:
        session = pick_session(conn, args.session_id)
        if session is None:
            print(
                "error: no ended session found" + (f" for id {args.session_id}" if args.session_id is not None else "")
            )
            return 1
        rows = fetch_replier_rows(conn, session.session_id)
    finally:
        conn.close()
    if not rows:
        print(f"error: session {session.session_id} has no '{REPLIER_PROFILE}' rows in llm_requests")
        return 1

    prompt_texts = load_prompt_texts(LOGS_ROOT, rows)
    criteria = load_criteria(CRITERIA_PATH)

    if args.check:
        run_check(session, rows, prompt_texts)
        return 0

    AnnotationHandler.session = session
    AnnotationHandler.rows = rows
    AnnotationHandler.prompt_texts = prompt_texts
    AnnotationHandler.criteria = criteria
    AnnotationHandler.annotation_path = annotation_file_path(OUTPUT_DIR, session.session_id)

    # 端口被占用（含输入法等常驻进程恰好监听同端口）时自动顺延，逐个说明，避免静默起不来
    server = None
    port = args.port
    for candidate in range(args.port, args.port + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), AnnotationHandler)
            port = candidate
            break
        except OSError:
            print(f"[annotation_ui] port {candidate} in use, trying next", flush=True)
    if server is None:
        print(f"[annotation_ui] error: no free port in {args.port}-{args.port + 9}", flush=True)
        return 1
    point_count = sum(1 for text in prompt_texts.values() if extract_plan_fields(text).has_point)
    print(f"[annotation_ui] session {session.session_id}: {len(rows)} replier rows, {point_count} with point", flush=True)
    if not criteria:
        print("[annotation_ui] criteria table not parsed, page falls back to free-text input", flush=True)
    print(f"[annotation_ui] serving at http://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[annotation_ui] stopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
