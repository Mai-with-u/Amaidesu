"""游戏社交事实只读审计：找出空引文的自动 open_question 与已有证据可结清的问题。

只读打开数据库，不修改任何行；输出 JSON 审计报告与可交给
``memory_maintenance_cli.py --apply-plan`` 复核执行的建议操作（可先用 --dry-run）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from src.agents.streamer.memory.settle_proof import shares_subject


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="只读审计历史游戏社交事实（空引文 open_question 与可结清问题）")
    parser.add_argument("--db", default="data/amaidesu.db", help="SQLite 数据库文件路径")
    parser.add_argument("--out", default="", help="可选：把 JSON 报告写入这个文件（只写报告文件，不写数据库）")
    return parser.parse_args(argv)


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def audit_social_facts(db_path: Path) -> Dict[str, Any]:
    """对活跃 open_question 做只读审计；返回发现、证据与建议操作，不产生任何数据库写入。"""
    findings: List[Dict[str, Any]] = []
    conn = _open_readonly(db_path)
    try:
        tables = {
            str(row["name"]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "game_social_facts" not in tables:
            return {"read_only": True, "database": str(db_path), "findings": [], "summary": {"scanned": 0}}
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT id, game, save_id, save_name, kind, text, quote, evidence_chat_id,"
                " evidence_game_chat_id, status, human_locked, created_session_id, updated_session_id,"
                " created_at_ms, updated_at_ms FROM game_social_facts WHERE status='active' ORDER BY id"
            ).fetchall()
        ]
        scanned = 0
        for row in rows:
            if row["kind"] != "open_question":
                continue
            scanned += 1
            fact_id = int(row["id"])
            quote = str(row["quote"] or "").strip()
            issues: List[str] = []
            suggestions: List[Dict[str, Any]] = []
            if not quote and row["evidence_chat_id"] is None and row["evidence_game_chat_id"] is None:
                issues.append("empty_quote_and_no_evidence")
            elif not quote:
                issues.append("empty_quote")
            if int(row["human_locked"] or 0) != 0:
                issues.append("human_locked")

            candidates: List[Dict[str, Any]] = []
            for other in rows:
                if int(other["id"]) == fact_id or other["kind"] == "open_question":
                    continue
                if str(other["game"] or "").casefold() != str(row["game"] or "").casefold():
                    continue
                if row["save_id"] and other["save_id"] and row["save_id"] != other["save_id"]:
                    continue
                if int(other["id"]) <= fact_id and int(other["updated_at_ms"]) < int(row["updated_at_ms"]):
                    continue
                if shares_subject(str(row["text"]), str(other["text"])) or (
                    quote and shares_subject(str(row["text"]), str(other["quote"] or ""))
                ):
                    candidates.append(other)

            locked = int(row["human_locked"] or 0) != 0
            if candidates and not locked:
                replacement = candidates[-1]
                issues.append("resolved_by_newer_fact")
                suggestions.append(
                    {
                        "op": "supersede_social_fact",
                        "fact_id": fact_id,
                        "superseded_by": int(replacement["id"]),
                        "reason": f"同主题后续事实 #{replacement['id']} 已有来源：{str(replacement['quote'] or '')[:60]}",
                    }
                )
            elif issues:
                suggestions.append(
                    {
                        "op": "manual_review",
                        "fact_id": fact_id,
                        "reason": "待弄清缺少来源证据，确认无保留价值后再由运营者决定是否撤下"
                        if not locked
                        else "人工锁定的待弄清，需运营者确认后手工处理",
                    }
                )
            if issues:
                findings.append(
                    {
                        "id": fact_id,
                        "game": row["game"],
                        "save_id": row["save_id"],
                        "save_name": row["save_name"],
                        "text": row["text"],
                        "quote": row["quote"],
                        "evidence_chat_id": row["evidence_chat_id"],
                        "evidence_game_chat_id": row["evidence_game_chat_id"],
                        "created_session_id": row["created_session_id"],
                        "updated_session_id": row["updated_session_id"],
                        "human_locked": bool(locked),
                        "issues": issues,
                        "suggestions": suggestions,
                    }
                )
        return {
            "read_only": True,
            "database": str(db_path),
            "summary": {
                "scanned": scanned,
                "findings": len(findings),
                "auto_suggested": sum(
                    1 for item in findings if any(op["op"] == "supersede_social_fact" for op in item["suggestions"])
                ),
            },
            "findings": findings,
        }
    finally:
        conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    db_path = Path(args.db)
    if not db_path.exists():
        print(json.dumps({"error": f"数据库文件不存在: {db_path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    report = audit_social_facts(db_path)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
