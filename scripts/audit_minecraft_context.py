"""读取 LLM 请求诊断 JSON/JSONL，按 Minecraft 上下文分类汇总 token 估算与重复项。

用法：uv run python scripts/audit_minecraft_context.py <json 或 jsonl 路径>... [--profile minecraft]
只读文件，不写库。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List

from src.agents.minecraft.context_audit import audit_minecraft_request


def _iter_records(paths: List[str]) -> Iterable[Dict[str, Any]]:
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files = sorted(path.glob("**/*.jsonl"))
        else:
            files = [path]
        for file in files:
            if file.suffix.lower() == ".json":
                data = json.loads(file.read_text(encoding="utf-8"))
                records = data if isinstance(data, list) else [data]
                for record in records:
                    if isinstance(record, dict):
                        yield record
                continue
            for line in file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record


def main() -> None:
    parser = argparse.ArgumentParser(description="Minecraft Agent 请求上下文构成审计（只读）")
    parser.add_argument("paths", nargs="+", help="请求诊断 JSON/JSONL 文件或目录")
    parser.add_argument("--profile", default="", help="只统计某个 profile_name（空=全部非空记录）")
    args = parser.parse_args()

    aggregate: Dict[str, Dict[str, int]] = {}
    request_count = 0
    findings = 0
    for record in _iter_records(args.paths):
        if args.profile and str(record.get("profile_name") or "") != args.profile:
            continue
        params = record.get("request_params")
        if not isinstance(params, dict):
            continue
        messages = params.get("messages") or []
        if not isinstance(messages, list):
            continue
        tools = params.get("tools") or []
        if not isinstance(tools, list):
            tools = []
        audit = audit_minecraft_request(
            messages=messages,
            tools=tools,
            system_text=str(params.get("system") or ""),
        )
        request_count += 1
        findings += len(audit["findings"])
        for key, bucket in audit["sections"].items():
            target = aggregate.setdefault(key, {"tokens": 0, "count": 0})
            target["tokens"] += int(bucket.get("tokens") or 0)
            target["count"] += int(bucket.get("count") or 0)
    total = sum(bucket["tokens"] for bucket in aggregate.values())
    print(
        json.dumps(
            {
                "requests": request_count,
                "total_tokens": total,
                "sections": aggregate,
                "requests_with_findings": findings,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
