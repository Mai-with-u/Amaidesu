"""
OpenAPI 契约产物一致性测试

dashboard/openapi.json 是入库的接口契约产物（scripts/export_openapi.py 生成，
前端 openapi-typescript 从它生成 TypeScript 类型）。本测试断言产物与当前
create_app() 生成的契约一致：后端改了 schema/路由但没重跑导出脚本时转红。
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path

from src.modules.dashboard.api.router import create_app

CONTRACT_PATH = Path(__file__).resolve().parents[3] / "dashboard" / "openapi.json"

# 失败输出里 diff 最多展示的行数：足够定位漂移段，又不淹没测试输出
_MAX_DIFF_LINES = 60


def test_contract_artifact_matches_current_app() -> None:
    assert CONTRACT_PATH.is_file(), (
        f"契约产物缺失：{CONTRACT_PATH}。在仓库根执行 uv run python scripts/export_openapi.py 生成"
    )
    current = create_app().openapi()
    committed = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    if committed != current:
        committed_text = json.dumps(committed, ensure_ascii=False, indent=2, sort_keys=True)
        current_text = json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True)
        diff = list(difflib.unified_diff(committed_text.splitlines(), current_text.splitlines(), lineterm=""))
        preview = "\n".join(diff[:_MAX_DIFF_LINES]) + ("\n…（diff 截断）" if len(diff) > _MAX_DIFF_LINES else "")
        raise AssertionError(
            "dashboard/openapi.json 与当前 app 生成的契约不一致：后端改了 schema 或路由但没重新导出。\n"
            "在仓库根执行 uv run python scripts/export_openapi.py，"
            "前端再执行 pnpm gen:api 更新生成类型。\n" + preview
        )


def test_contract_artifact_covers_api_routes() -> None:
    """产物必须覆盖 create_app 注册的全部 REST 路径（防产物被清空或半截提交）。"""
    spec = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    current = create_app().openapi()
    assert spec.get("paths") == current.get("paths")
    assert len(spec.get("paths", {})) > 0
