"""Agent 构造依赖值对象（AgentDeps）。

启动装配（main）与 Dashboard 动态启用（``AgentManager.enable_agent``）
共用的基建透传清单：字段与 Agent 构造所需一一对应。清单单点定义在
本模块——新增依赖改这里加字段 + 真正消费它的 Agent 形参即可，
factory 与调用方不再各自抄写签名。

字段语义按消费侧分两档：
- 调用方侧（main / ``enable_agent`` 的调用者）：None = 未指定。仓储与
  注册表类字段由 ``AgentManager`` 回退到构造时注入的成员默认（显式
  传参覆盖、未传回落默认）。
- 工厂侧（``factory.instantiate_agent``）：收到的是已解析的有效值，
  None = 该基建确实未装配，Agent 按各自降级语义处理（如 database
  缺失 = 对话历史读取等仓储能力整体短路）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from src.modules.storage.database import SQLiteDatabase
from src.modules.tools.registry import ToolRegistry

__all__ = ["AgentDeps"]


@dataclass(slots=True)
class AgentDeps:
    """enable_agent 的依赖集合（值对象）。

    字段与 Agent 构造所需的基础设施透传一一对应；全部 Optional 默认
    None——调用侧 None 表示未显式指定，由 AgentManager 回退到构造时
    注入的成员默认（显式传参覆盖、未传回落默认）。
    """

    llm_manager: Optional[object] = None
    prompt_manager: Optional[object] = None
    event_bus: Optional[object] = None
    tool_registry: Optional[ToolRegistry] = None
    thinking_sink: Optional[Any] = None
    speech_config: Optional[Dict[str, Any]] = None
    # 委派停滞告警的决断兜底阈值（[tools.tasks].stall_auto_cancel_alerts；
    # 传给 StreamerAgent：排队/等定夺的委派第 N 次告警仍无决断即自动撤单）
    stall_auto_cancel_alerts: int = 3
    tts_engine: Optional[Any] = None
    subtitle_service: Optional[Any] = None
    session_manager: Optional[Any] = None
    # 按域仓储门面（SQLiteDatabase）：rundown/对话历史/话题/承诺/档案/记忆索引/
    # 记忆线索/游戏玩家/社交事实/话题卡/事件/生物名册/工作文档/问题反馈等
    # 各域仓储统一从它的属性取（factory 按各 Agent 需要拆出传入）
    database: Optional[SQLiteDatabase] = None
    embedding_setup: Optional[Any] = None
    privacy_service: Optional[Any] = None
    storage_recorder: Optional[Any] = None
    context_assembler_config: Optional[Any] = None
    task_tracker: Optional[Any] = None
    task_records: Optional[Any] = None
    # 动态主从协调器（组合根单例；主播与支持自主领航的游戏 Agent 按需接收并绑定回调）
    lead_coordinator: Optional[Any] = None
    # MaiGO 生命周期入口与播中视图（可选；enabled=false 或未配地址时为 None，单机照常运行）
    maigo_lifecycle: Optional[Any] = None
    maigo_agent_view: Optional[Any] = None
