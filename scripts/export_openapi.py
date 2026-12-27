"""导出 Dashboard REST API 的 OpenAPI 契约到 dashboard/openapi.json。

产物入库，作为前后端接口契约的机器事实源：后端 Pydantic schema 或路由一变，
重跑本脚本后 git diff 即可看出契约变化；前端用 openapi-typescript 从该文件
生成 TypeScript 类型（dashboard 的 `pnpm gen:api`）。

tests/modules/dashboard/test_openapi_contract.py 会断言入库产物与当前 app
生成的一致——改了 schema 忘了重跑本脚本时该测试转红。

用法（仓库根执行）：
  uv run python scripts/export_openapi.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# 产物落 dashboard/ 根：前端生成脚本以相对路径读取，review 时与前端类型同处
OUTPUT_PATH = Path(__file__).resolve().parents[1] / "dashboard" / "openapi.json"


def main() -> int:
    from src.modules.dashboard.api.router import create_app

    spec = create_app().openapi()
    # sort_keys 让产物与路由注册顺序解耦：后端调整注册顺序不再产生契约 diff，
    # 新增端点按字母序落入，diff 面最小
    text = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    OUTPUT_PATH.write_text(text, encoding="utf-8")
    print(f"OpenAPI 契约已导出: {OUTPUT_PATH}（paths={len(spec['paths'])}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
