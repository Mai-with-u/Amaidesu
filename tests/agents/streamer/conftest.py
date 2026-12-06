# SPDX-License-Identifier: GPL-3.0-only
"""主播 Agent 测试域共享夹具。"""

from typing import Any

import pytest

from src.modules.prompts import get_prompt_manager, reset_prompt_manager


@pytest.fixture
def prompts() -> Any:
    """每个测试独立的提示词管理器：先重置再取全局单例，测后重置避免跨测试串态。"""
    reset_prompt_manager()
    yield get_prompt_manager()
    reset_prompt_manager()
