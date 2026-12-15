"""AgentControl 域的兼容入口：实现按职责拆分在 delegation_core（委派受理核心）、
agent_control（框架控制接口）与 agent_control_provider（LLM 工具清单与装配工厂），此文件只做再导出。
既有 ``from src.modules.agents.control import ...`` 写法的消费方无需改动。
"""

from src.modules.agents.agent_control import AgentControl
from src.modules.agents.agent_control_provider import (
    PROVIDER_NAME,
    SuggestAttachment,
    AgentControlProvider,
    build_agent_control_provider,
)
from src.modules.agents.delegation_core import DelegationCore

# 兼容既有测试导入：tests/agents/minecraft/test_commentary_guard.py 直接从本模块取该常量
from src.modules.agents.agent_control_provider import _COMMENTARY_DESCRIPTION  # noqa: F401

__all__ = [
    "PROVIDER_NAME",
    "DelegationCore",
    "AgentControl",
    "SuggestAttachment",
    "AgentControlProvider",
    "build_agent_control_provider",
]
