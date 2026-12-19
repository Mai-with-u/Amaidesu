"""Agent 框架域测试替身。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

__all__ = ["FakeAgentManager"]


class FakeAgentManager:
    """``src.modules.agents.AgentManager`` 的最小替身：名字到 Agent 的注册表加启停门面。

    两种用法并存：
    - 仪表盘 API 测试把一个固定 Agent 按名字直配（构造参数 ``agent`` + ``agent_name``，
      默认 ``"streamer"``），``get_agent_by_name`` 对该名字返回它、其余名字返回 None；
    - 组件运行时测试用 ``register`` / ``unregister`` 维护注册表，``enable_agent`` /
      ``disable_agent`` 记录入参并维护 ``running`` 集合（``fail_stop=True`` 时
      disable 返回 False 模拟停止失败）。
    """

    def __init__(self, agent: Optional[Any] = None, *, agent_name: str = "streamer", fail_stop: bool = False) -> None:
        self.agents: Dict[str, Any] = {}
        self._fixed_agent = agent
        self._fixed_agent_name = agent_name
        self.fail_stop = fail_stop
        self.enable_calls: List[dict] = []
        self.disable_calls: List[str] = []
        self.running: set[str] = set()

    def get_agent_by_name(self, name: str) -> Optional[Any]:
        if name in self.agents:
            return self.agents[name]
        return self._fixed_agent if name == self._fixed_agent_name else None

    def register(self, name: str, agent: Any) -> None:
        self.agents[name] = agent

    def unregister(self, name: str) -> None:
        self.agents.pop(name, None)

    def list_running(self) -> List[str]:
        return sorted(self.running)

    async def start_agent(self, name: str) -> bool:
        return name in self.agents

    async def enable_agent(
        self,
        name: str,
        config: Optional[dict] = None,
        *,
        deps: Any = None,
        **_kwargs: Any,
    ) -> bool:
        self.enable_calls.append({"name": name, "config": dict(config or {}), "deps": deps})
        self.register(name, object())
        self.running.add(name)
        return True

    async def disable_agent(self, name: str) -> bool:
        self.disable_calls.append(name)
        if self.fail_stop:
            return False
        self.unregister(name)
        self.running.discard(name)
        return True
