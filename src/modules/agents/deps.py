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
  None = 该基建确实未装配，Agent 按各自降级语义处理（如 chat_repo
  缺失 = 对话历史读取整体短路）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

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
    rundown_repo: Optional[Any] = None
    rundown_instance_repo: Optional[Any] = None
    rundown_transition_repo: Optional[Any] = None
    chat_repo: Optional[Any] = None
    sessions_repo: Optional[Any] = None
    topic_repo: Optional[Any] = None
    viewer_repo: Optional[Any] = None
    commitments_repo: Optional[Any] = None
    archive_repo: Optional[Any] = None
    # 记忆检索的派生索引仓储与嵌入服务装配结果（没配嵌入时客户端为空，只补全文索引）
    memory_index_repo: Optional[Any] = None
    embedding_setup: Optional[Any] = None
    # 记忆线索记录仓储（被动想起每推一张卡记一行）
    memory_cue_log_repo: Optional[Any] = None
    # 游戏里的人（主播的玩家线索读：玩家在游戏里开口或冲她做动作时，这位是谁、和她有过什么）
    game_player_repo: Optional[Any] = None
    # 游戏社交事实（主播的社交事实工具、参考段与回忆读写）
    social_fact_repo: Optional[Any] = None
    # 自备话题匣与提问箱仓储（主播杂谈档预摆卡片与 talk_draw_cards 工具读写）
    talk_card_repo: Optional[Any] = None
    event_repo: Optional[Any] = None
    creature_repo: Optional[Any] = None
    work_docs_repo: Optional[Any] = None
    # 游戏问题反馈仓储（Minecraft Agent 的问题反馈工具读写）
    problem_feedback_repo: Optional[Any] = None
    privacy_service: Optional[Any] = None
    storage_recorder: Optional[Any] = None
    context_assembler_config: Optional[Any] = None
    task_tracker: Optional[Any] = None
    task_records: Optional[Any] = None
    # 动态主从协调器（组合根单例；主播与支持自主领航的游戏 Agent 按需接收并绑定回调）
    lead_coordinator: Optional[Any] = None
    # MaiGO 跨端记忆交换桥（可选；enabled=false 或未配地址时为 None，单机照常运行）
    maigo_bridge: Optional[Any] = None
