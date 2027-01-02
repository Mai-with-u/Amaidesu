"""MinecraftAgent 动态主从（自主领航模式）全链路测试。

覆盖：
- 能力声明（supports_autonomous_lead）、工厂自动注入 lead_coordinator 与 can_take_lead 三要素校验；
- enter_lead / yield_lead 生命周期（幂等、交接简报与开局资料、收尾进度摘要、取消在跑目标、live.ended 复位）；
- 主控态自主循环语义（不发 undelivered、有待办继续推进、无待办有界等待、防空转保护）；
- 直接主导游戏公屏（普通玩家闲聊立即唤醒并用 chat 回应）；
- 非强杀观众建议 receive_suggestion（不取消在跑目标、来源原话去重）；
- 只读台词回执 receive_spoken_echo（严格零唤醒、有界去重截断、下步拼接）；
- 工具清单与提示词切换（framework_commentary 可见、minecraft_report 隐藏、主播侧 minecraft_chat_send 业务拒绝与 guide_for 切换）；
- 运行态保护（MCP 断连与 LLM 连续失败/致命故障平滑降级回主播主控，重连恢复不乱自启）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional

import pytest

from src.agents.minecraft.agent import MinecraftAgent
from src.agents.minecraft.config import MinecraftConfig
from src.agents.minecraft.context import INSTRUCTION_KEY, STATE_KEY
from src.agents.minecraft.lead_mode import (
    LEAD_HANDOVER_BRIEF_TASK_ENTRY,
    LEAD_MODE_PROMPT_SECTION,
    MAX_SELF_CHAT_ECHOES,
    WRAPUP_CANCELLED_NOTICE_PREFIX,
    WRAPUP_NOTICE_PREFIX,
    SpokenEchoBuffer,
    format_lead_handover_brief,
    format_rundown_nudge_notice,
    format_suggestion_message,
    format_wrapup_notice,
)
from src.agents.minecraft.tools import STREAMER_GUIDE, STREAMER_LEAD_GUIDE
from src.modules.agents import (
    AgentManager,
    BaseAgent,
    CommentaryAck,
    CommentaryRequest,
    LeadCoordinator,
    LeadHandoverContext,
    build_agent_control_provider,
)
from src.modules.agents.lead import SELF_CHAT_ECHO_SOURCE
from src.modules.agents.deps import AgentDeps
from src.modules.agents.factory import instantiate_agent
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.agents import AgentLeadChangedPayload
from src.modules.events.payloads.game import GameCommentaryRejectedPayload, GamePayload
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.llm.payload import Response
from src.modules.mcp.config import McpServerConfig
from src.modules.tools.models import ToolInvocation, ToolSpec
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TaskRecords

from .minecraft_v1_fakes import (
    FakeMaicraft,
    ScriptLlm,
    _call,
    _resp,
    _texts,
    _wait_until,
    assemble_minecraft_agent,
    history_messages,
    error,
    make_minecraft_agent,
    offline_config,
)


class _StreamerStub(BaseAgent):
    """最小主播桩（仅用于在 AgentManager 中占位，不反向依赖 streamer 包）。"""

    name = "streamer"
    description = "测试主播"

    def __init__(self) -> None:
        super().__init__(heartbeat_interval_ms=0)

    def list_tools(self) -> Iterable[ToolSpec]:
        return []


class _McpDisconnectableProvider(FakeMaicraft):
    """支持模拟 MCP 断连与重连恢复的 FakeMaicraft 变体（零私有 patch）。"""

    def __init__(self) -> None:
        super().__init__()
        self.tools_exposed = True
        self.on_connection_changed: Optional[Any] = None

    def list_tools(self) -> List[ToolSpec]:
        if not self.tools_exposed:
            return []
        return super().list_tools()


def _make_lead_env(
    *,
    server: FakeMaicraft,
    script: Any,
    fake_clock: Any,
    bus: Optional[EventBus] = None,
    live: bool = True,
    mcp_client: Optional[Any] = None,
    lead_idle_wakeup_s: float = 30.0,
    lead_max_empty_turns: int = 2,
    lead_llm_failure_threshold: int = 3,
    lead_llm_retry_delay_s: float = 0.0,
    lead_llm_cooldown_s: float = 60.0,
    lead_llm_unreachable_retry_interval_s: float = 0.0,
    lead_llm_unreachable_max_retries: int = 3,
    chat_batch_window_ms: Optional[int] = None,
    chat_flush_wait: Optional[Any] = None,
) -> Dict[str, Any]:
    """同步构造测试环境句柄（由协程内启动 agent 与 manager）。"""
    bus = bus or EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=fake_clock.now_ms)
    manager = AgentManager()
    manager.register(_StreamerStub())
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=fake_clock.now_ms)
    return {
        "bus": bus,
        "registry": registry,
        "records": records,
        "manager": manager,
        "coordinator": coordinator,
        "server": server,
        "script": script,
        "live": live,
        "mcp_client": mcp_client or SimpleNamespace(connected=True),
        "clock": fake_clock,
        "lead_idle_wakeup_s": lead_idle_wakeup_s,
        "lead_max_empty_turns": lead_max_empty_turns,
        "lead_llm_failure_threshold": lead_llm_failure_threshold,
        "lead_llm_retry_delay_s": lead_llm_retry_delay_s,
        "lead_llm_cooldown_s": lead_llm_cooldown_s,
        "lead_llm_unreachable_retry_interval_s": lead_llm_unreachable_retry_interval_s,
        "lead_llm_unreachable_max_retries": lead_llm_unreachable_max_retries,
        "chat_batch_window_ms": chat_batch_window_ms,
        "chat_flush_wait": chat_flush_wait,
    }


async def _start_lead_env(
    env: Dict[str, Any], *, commentary_guard_window_ms: int = 0
) -> tuple[MinecraftAgent, ScriptLlm, Any]:
    """启动完整的动态主从联调环境：AgentManager + LeadCoordinator + AgentControlProvider + MinecraftAgent。

    解说前提守卫暂扣窗默认置 0（旧脚本"提交目标后同批紧跟解说"不受守卫拦截）；测守卫时显式传窗。
    """
    clock = env["clock"]
    agent, llm, _ = await make_minecraft_agent(
        env["server"],
        env["script"],
        registry=env["registry"],
        bus=env["bus"],
        live=env["live"],
        mcp_client=env["mcp_client"],
        clock=lambda: clock.now_ms() / 1000.0,
        lead_coordinator=env["coordinator"],
        lead_idle_wakeup_s=env["lead_idle_wakeup_s"],
        lead_max_empty_turns=env["lead_max_empty_turns"],
        lead_llm_failure_threshold=env["lead_llm_failure_threshold"],
        lead_llm_retry_delay_s=env["lead_llm_retry_delay_s"],
        lead_llm_cooldown_s=env["lead_llm_cooldown_s"],
        lead_llm_unreachable_retry_interval_s=env["lead_llm_unreachable_retry_interval_s"],
        lead_llm_unreachable_max_retries=env["lead_llm_unreachable_max_retries"],
        chat_batch_window_ms=env["chat_batch_window_ms"],
        chat_flush_wait=env["chat_flush_wait"],
        config=offline_config(events_wait_ms=1000, commentary_guard_window_ms=commentary_guard_window_ms),
    )
    env["manager"].register(agent)
    control_provider = build_agent_control_provider(
        env["manager"],
        env["records"],
        event_bus=env["bus"],
        clock=clock.now_ms,
        lead_coordinator=env["coordinator"],
    )
    env["registry"].register_provider(control_provider)
    env["control_provider"] = control_provider
    return agent, llm, control_provider


async def _stop_lead_env(env: Dict[str, Any], agent: MinecraftAgent) -> None:
    await agent.stop()
    await env["bus"].cleanup()


async def _settle_loop(bus: EventBus, turns: int = 6) -> None:
    """排空事件总线并让出数轮事件循环，替代真实 sleep 等待负向断言。"""
    await bus.wait_until_drained()
    for _ in range(turns):
        await asyncio.sleep(0)


# ======================================================================
# 1. 纯函数与缓冲区单元测试
# ======================================================================


def test_spoken_echo_buffer_bounds_dedupe_and_drain() -> None:
    """只读回执缓冲：忽略空白、去重、截断、有界滚动，取出后即清空。"""
    buf = SpokenEchoBuffer(maxlen=3, max_chars=16)
    assert buf.push("   ") is False
    assert buf.push("刚挖到第一块铁矿") is True
    assert buf.push("刚挖到第一块铁矿") is False  # 同文去重
    assert buf.push("前面好像有个大洞穴可以去探一探看看里面有什么宝贝") is True
    assert buf.push("观众说小心背后") is True
    assert buf.push("马上回基地放箱子") is True

    # 超出 maxlen=3，最早一条被滚出
    snap = buf.snapshot()
    assert len(snap) == 3
    assert all("第一块铁矿" not in item.text for item in snap)
    assert len(snap[0].text) <= 16 and snap[0].text.endswith("…")

    notice = buf.drain_notice()
    assert "[直播间刚说过]" in notice
    assert "观众说小心背后" in notice
    assert "马上回基地放箱子" in notice
    assert len(buf) == 0
    # 未读已清空，出队条目转入"本场已播"归档：再次取出只剩归档段
    followup = buf.drain_notice()
    assert "[直播间刚说过]" not in followup
    assert "[直播间更早已播]" in followup
    assert "马上回基地放箱子" in followup


def test_drain_notice_labels_spoken_channel_per_source() -> None:
    """每行带出口渠道标注：这段话是主播对观众说的，不是游戏里发生的事（场 90 误读修复）。"""
    buf = SpokenEchoBuffer()
    buf.push("接下来去下矿洞", source="planner")
    buf.push("小心苦力怕", source="mouth")
    buf.push("第一个阶段目标做完了", source="game_commentary")
    buf.push("谢谢关注", source="some_future_source")  # 枚举外的来源走无渠道兜底

    notice = buf.drain_notice()
    assert "不是游戏里发生的事" in notice
    assert "- （说给直播间观众听的·主动话题）接下来去下矿洞" in notice
    assert "- （说给直播间观众听的·即时反应）小心苦力怕" in notice
    assert "- （说给直播间观众听的·游戏解说）第一个阶段目标做完了" in notice
    assert "- （说给直播间观众听的）谢谢关注" in notice


def test_spoken_echo_archive_persists_across_drains_and_clears_with_the_buffer() -> None:
    """“本场已播”归档：出队条目跨轮保留并滚动淘汰最旧、同文不重复占位、clear 两层一起清空。"""
    buf = SpokenEchoBuffer(maxlen=2, max_chars=16)
    # 逐条播出并取出：11 条话题进归档各留一条，最旧的被滚动淘汰
    for idx in range(11):
        buf.push(f"本场第 {idx} 个已播话题")
        notice = buf.drain_notice()
        assert "[直播间刚说过]" in notice
    archive = buf.archive_snapshot()
    assert len(archive) == 10
    assert all("第 0 个" not in item.text for item in archive), "最旧的已播条目被滚动淘汰"
    assert any("第 10 个" in item.text for item in archive)

    # 同一句话再次播出并取出：归档里不重复占位
    buf.push("本场第 10 个已播话题")
    buf.drain_notice()
    assert len(buf.archive_snapshot()) == 10

    # 未读与归档同时在场：两段各带段头一起拼出（拼接文案覆盖两层）
    buf.push("刚播出的一句话")
    notice = buf.drain_notice()
    assert "[直播间刚说过]" in notice
    assert "刚播出的一句话" in notice
    assert "[直播间更早已播]" in notice
    assert "- （说给直播间观众听的）本场第 10 个已播话题" in notice
    assert "只用于避免重复已播过的话题" in notice

    # 未读为空时只出归档段，每轮推理都在场
    notice = buf.drain_notice()
    assert "[直播间刚说过]" not in notice
    assert "[直播间更早已播]" in notice

    # clear 两层一起清空
    buf.clear()
    assert buf.drain_notice() == ""
    assert buf.archive_snapshot() == []


def test_self_chat_echo_is_kept_in_its_own_section_not_mixed_with_spoken() -> None:
    """她自己的游戏公屏话单独成段：不进口播未读/归档层，段头写明那是公屏话不是口播（场115 盲区）。

    对同一人整包重发 8 分钟前公屏回答的实证：主控看不到自己最近发过什么才会重发。
    """
    buf = SpokenEchoBuffer(max_chars=40)
    assert buf.push("刚忙完一轮，有活要我搭把手吗", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=1) is True
    # 紧邻同文不重复占位；隔开再发同样的话照实各留一条（重发本身就是该看到的信息）
    assert buf.push("刚忙完一轮，有活要我搭把手吗", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=2) is False
    assert buf.push("谢谢，这就来", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=3) is True
    assert buf.push("刚忙完一轮，有活要我搭把手吗", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=4) is True

    # 口播未读层不受公屏话影响
    assert buf.snapshot() == []
    notice = buf.drain_notice()
    assert "[直播间刚说过]" not in notice and "[直播间更早已播]" not in notice
    assert "[你在游戏公屏说过]" in notice
    assert "不是对直播间观众说的口播" in notice
    assert "对同一位同伴别把同样的话原样再发一遍" in notice
    assert notice.count("刚忙完一轮，有活要我搭把手吗") == 2

    # 公屏话跨取出保留（滚动层，不随取出清空），口播归档段不因此出现
    assert buf.drain_notice().count("刚忙完一轮，有活要我搭把手吗") == 2
    buf.clear()
    assert buf.drain_notice() == ""
    assert buf.self_chat_snapshot() == []


def test_self_chat_echo_rolls_with_bound_and_truncates_long_lines() -> None:
    """她的公屏话滚动保留最近 MAX_SELF_CHAT_ECHOES 句（最早的淘汰），超长行按口播同款上限截断。"""
    buf = SpokenEchoBuffer(max_chars=12)
    for idx in range(MAX_SELF_CHAT_ECHOES + 3):
        buf.push(f"短句{idx}号", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=idx)
    snap = buf.self_chat_snapshot()
    assert len(snap) == MAX_SELF_CHAT_ECHOES
    assert all("短句0号" not in item.text and "短句2号" not in item.text for item in snap), "最早的被滚动淘汰"
    assert any(f"短句{MAX_SELF_CHAT_ECHOES + 2}号" in item.text for item in snap), "最新的一句在场"

    long_text = "这是一句特别特别长的公屏发言，长得足以超过单条截断下限十六个字"
    buf.push(long_text, source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=99)
    assert buf.self_chat_snapshot()[-1].text == long_text[:15] + "…"


async def test_self_chat_echo_enters_anti_repeat_notice_but_not_spoken_layer(fake_clock: Any) -> None:
    """她自己的公屏话回灌：下一推理步只读回执里单独成段可见；不计入口播未读层（spoken_echo_count 不变）。"""
    server = FakeMaicraft()
    env = _make_lead_env(
        server=server,
        script=lambda _messages: _resp("知道了"),
        fake_clock=fake_clock,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="日常"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

        coord.publish_spoken_echo("刚忙完一轮，有活要我搭把手吗", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=5_000)
        coord.publish_spoken_echo("我们继续往前走", source="planner")
        await _settle_loop(env["bus"])

        # 公屏话不占口播未读层
        assert agent.observation()["spoken_echo_count"] == 1
        await coord.send_suggestion("回头看看背包")
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)
        second_text = _texts(llm.seen[1])
        assert "[你在游戏公屏说过]" in second_text
        assert "刚忙完一轮，有活要我搭把手吗" in second_text
        assert "我们继续往前走" in second_text
    finally:
        await _stop_lead_env(env, agent)


async def test_enter_welcome_not_fed_into_spoken_echo_buffer(fake_clock: Any) -> None:
    """进房欢迎词不进防复读缓冲（场 90 "羊羊上线"被误读成游戏内事件）；普通口播照常进。"""
    server = FakeMaicraft()
    env = _make_lead_env(
        server=server,
        script=lambda _messages: _resp("明白了"),
        fake_clock=fake_clock,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="日常"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

        coord.publish_spoken_echo("欢迎羊羊进入直播间", source="enter_welcome")
        coord.publish_spoken_echo("我们继续往前走", source="planner")
        await _settle_loop(env["bus"])

        assert agent.observation()["spoken_echo_count"] == 1
        await coord.send_suggestion("回头看看背包")
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)
        second_text = _texts(llm.seen[1])
        assert "欢迎羊羊" not in second_text
        assert "我们继续往前走" in second_text
    finally:
        await _stop_lead_env(env, agent)


def test_handover_brief_and_suggestion_formatting() -> None:
    """交权简报与观众建议格式包含全部关键信息并正确去重。"""
    ctx = LeadHandoverContext(
        segment_id="seg-play",
        segment_title="矿洞探险",
        segment_goal="收集铁矿并升级全套铁装备",
        expected_ms=1_500_000,
        save_name="机械动力二周目",
        memory_brief="答应观众今晚做出铁镐并去东边矿洞",
        operator_notes=["注意别碰同伴小明的红石机器", "注意别碰同伴小明的红石机器"],
        recent_speech=["大家久等了，马上进矿洞！"],
    )
    brief = format_lead_handover_brief(ctx)
    assert "[主控交接简报]" in brief
    assert "矿洞探险（预计时长：约 25 分钟）" in brief
    assert "收集铁矿并升级全套铁装备" in brief
    assert "机械动力二周目" in brief
    assert "答应观众今晚做出铁镐" in brief
    assert brief.count("注意别碰同伴小明的红石机器") == 1
    assert "大家久等了，马上进矿洞！" in brief

    sug = format_suggestion_message(
        "顺路采点煤炭",
        source="streamer",
        source_dialogue=["顺路采点煤炭", "观众A：火把快没了", "观众A：火把快没了", "观众B：采点煤"],
    )
    assert "[直播间建议]" in sug
    assert "建议内容：顺路采点煤炭" in sug
    assert sug.count("顺路采点煤炭") == 1
    assert sug.count("观众A：火把快没了") == 1
    assert "观众B：采点煤" in sug


# ======================================================================
# 2. 能力声明、工厂注入与 can_take_lead 校验
# ======================================================================


async def test_supports_autonomous_lead_factory_injection_and_can_take_lead(fake_clock: Any) -> None:
    """声明自主领航能力、工厂自动注入 lead_coordinator，且 can_take_lead 严格校验三项前置条件。"""
    assert MinecraftAgent.supports_autonomous_lead is True

    mgr = AgentManager()
    coord = LeadCoordinator(mgr, clock=fake_clock.now_ms)
    deps = AgentDeps(lead_coordinator=coord)
    built = instantiate_agent("minecraft", {"mcp": {"enabled": False}}, deps=deps)
    assert isinstance(built, MinecraftAgent)
    assert built.supports_autonomous_lead is True

    # 离线未开播、无 MCP、无 LLM → 不可接管
    assert built.can_take_lead() is False

    # 开播但未连 MCP → False
    agent_no_mcp, _, _ = await make_minecraft_agent(server=None, live=True)
    try:
        assert agent_no_mcp.can_take_lead() is False
    finally:
        await agent_no_mcp.stop()

    # 连了 MCP 但未开播 → False
    agent_not_live, _, _ = await make_minecraft_agent(FakeMaicraft(), live=False)
    try:
        assert agent_not_live.can_take_lead() is False
    finally:
        await agent_not_live.stop()

    # 连了 MCP 且开播但无 LLM → False
    agent_no_llm, _, _ = await make_minecraft_agent(FakeMaicraft(), live=True, llm=None)
    try:
        assert agent_no_llm.can_take_lead() is False
    finally:
        await agent_no_llm.stop()

    # 三项全部就绪 → True；MCP 断开立即变 False
    mcp_client = SimpleNamespace(connected=True)
    agent_ok, _, _ = await make_minecraft_agent(FakeMaicraft(), live=True, mcp_client=mcp_client)
    try:
        assert agent_ok.can_take_lead() is True
        mcp_client.connected = False
        assert agent_ok.can_take_lead() is False
    finally:
        await agent_ok.stop()


class _SelfViewNotInWorldFake(FakeMaicraft):
    """断连恢复窗口替身：连接与工具就绪，但角色还没回到世界（observe(self) 回 not_in_world）。"""

    def __init__(self) -> None:
        super().__init__()
        self.self_not_in_world = True

    async def _observe(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if arguments.get("what") == "self" and self.self_not_in_world:
            return error("not_in_world", "角色不在世界里")
        return await super()._observe(arguments)


async def test_enter_lead_probes_world_presence_before_first_takeover(fake_clock: Any) -> None:
    """首次接管前探测角色在不在世界：不在世界不接管，回世界后接管成功，已主控态幂等重入不再探测。"""
    server = _SelfViewNotInWorldFake()
    env = _make_lead_env(server=server, script=lambda messages: _resp("好"), fake_clock=fake_clock)
    agent, _llm, _ = await _start_lead_env(env)
    try:
        ctx = LeadHandoverContext(
            segment_id="seg-probe",
            segment_title="探测窗口",
            segment_goal="验证角色不在世界时不接管主控",
            expected_ms=600_000,
            save_name="生存周目",
            memory_brief="",
            operator_notes=[],
            recent_speech=[],
            reason="periodic_sync",
        )
        # 连接、工具与 LLM 就绪但角色还在世界外：探测不通过，拒绝接管且不置位主控态
        assert await agent.enter_lead(ctx) is False
        assert agent.in_lead_mode is False

        # 角色回到世界：探测通过，接管成功
        server.self_not_in_world = False
        assert await agent.enter_lead(ctx) is True
        assert agent.in_lead_mode is True

        # 已在主控态的幂等重入走幂等分支，不再探测（世界态翻回坏也不影响）
        server.self_not_in_world = True
        assert await agent.enter_lead(ctx) is True
        assert agent.in_lead_mode is True
    finally:
        await _stop_lead_env(env, agent)


# ======================================================================
# 3. 交权进入、工具清单与提示词切换、解说调用、收权退出与 live.ended 复位
# ======================================================================


async def test_enter_lead_commentary_and_yield_lead_full_lifecycle(fake_clock: Any) -> None:
    """完整主控生命周期：交接简报 + 开局资料 + 动态工具清单 + 解说提交 + 收权取消目标与摘要。"""
    server = FakeMaicraft()
    server.enter_world("save-survival", "生存周目")
    commentaries: List[CommentaryRequest] = []

    step_counter = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step_counter[0] += 1
        if step_counter[0] == 1:
            return _resp(
                "先立好待办、开干并给直播间报个开场进展",
                calls=[
                    _call(
                        "minecraft_todo",
                        {
                            "action": "write",
                            "todos": [
                                {"content": "砍树做工具", "status": "done"},
                                {"content": "收集原木盖小屋", "status": "in_progress"},
                            ],
                        },
                        "c1",
                    ),
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "gather", "purpose": "砍橡木原木"}},
                        "c2",
                    ),
                    _call(
                        "framework_commentary",
                        {
                            "summary": "刚进林地开始砍橡木，准备先凑够材料盖小屋",
                            "mood": "excited",
                            "urgency": "normal",
                        },
                        "c3",
                    ),
                ],
            )
        return _resp("后台目标正在砍树，静默等待完成")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        commentaries.append(req)
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        ctx = LeadHandoverContext(
            segment_id="seg-1",
            segment_title="林地建家",
            segment_goal="搭一座能遮风挡雨的小木屋",
            expected_ms=1_200_000,
            save_name="生存周目",
            memory_brief="上次约定盖在河边空地",
            operator_notes=["注意不要动东边仓库"],
            recent_speech=["咱们先去林子里弄点木头！"],
            reason="rundown_play",
        )
        chosen = await coord.request_game_lead(ctx, target="minecraft")
        assert chosen == "minecraft"
        assert agent.in_lead_mode is True
        # 幂等 enter_lead
        assert await agent.enter_lead(ctx) is True

        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

        # 首轮系统提示词包含自主领航段，用户消息包含 [主控交接简报] 与 [开局资料]
        first_messages = llm.seen[0]
        assert LEAD_MODE_PROMPT_SECTION.strip()[:20] in str(first_messages[0]["content"])
        joined_first = _texts(first_messages)
        assert "[主控交接简报]" in joined_first
        assert "林地建家" in joined_first
        assert "搭一座能遮风挡雨的小木屋" in joined_first
        assert "上次约定盖在河边空地" in joined_first
        assert "注意不要动东边仓库" in joined_first
        assert "咱们先去林子里弄点木头！" in joined_first
        assert "[开局资料]" in joined_first

        # 首轮工具列表：纳入 framework_commentary，隐藏 minecraft_report
        tool_names = {t["name"] for t in llm.tools_given[0]}
        assert "framework_commentary" in tool_names
        assert "minecraft_report" not in tool_names

        # framework_commentary 经 LeadCoordinator 成功送达主播解说处理器
        assert len(commentaries) == 1
        assert commentaries[0].game == "minecraft"
        assert "砍橡木" in commentaries[0].summary

        # 在跑目标存在且 glance 显示自主游玩中
        assert len(agent.tracked_goal_ids) == 1
        goal_id = agent.tracked_goal_ids[0]
        glance_res = await env["registry"].invoke(
            ToolInvocation(tool_name="minecraft_glance", arguments={}, source="streamer", invoking_agent="streamer")
        )
        assert glance_res.success is True
        assert glance_res.structured_content["work"]["state"] == "自主游玩中"

        # 兜底校验：主控态下强行直调 minecraft_report 被拒绝且不发 game.report
        report_events: List[GamePayload] = []

        async def _capture_report(_n: str, p: GamePayload, _s: str) -> None:
            report_events.append(p)

        env["bus"].on(CoreEvents.GAME_REPORT, _capture_report, model_class=GamePayload)
        report_res = await env["registry"].invoke(
            ToolInvocation(
                tool_name="minecraft_report",
                arguments={"kind": "delivery", "content": "误调交付"},
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        await env["bus"].wait_until_drained()
        assert report_res.structured_content["success"] is False
        assert "framework_commentary" in report_res.structured_content["error"]
        assert report_events == []

        # 收权退出：取消在跑目标、返回客观收尾摘要、清空临时状态、恢复工具清单
        summary = await coord.reclaim_streamer_lead(reason="segment_ended")
        await env["bus"].wait_until_drained()
        assert agent.in_lead_mode is False
        assert server.goals[goal_id]["result"]["status"] == "cancelled"
        assert agent.tracked_goal_ids == []
        assert "砍树做工具" in summary
        assert "收集原木盖小屋" in summary
        assert "砍橡木原木" in summary
        assert agent.observation()["task_finished"] is True
        assert agent.queued_messages == []
        assert await agent.yield_lead(reason="repeat") == ""

        # 退出主控态后：minecraft_report 恢复可见，framework_commentary 隐藏
        restored_tools = {s.full_name for s in env["registry"].list_tools(for_agent="minecraft")}
        assert "minecraft_report" in restored_tools
        assert "framework_commentary" not in restored_tools
    finally:
        await _stop_lead_env(env, agent)


async def test_lead_brief_keeps_single_full_copy_in_fixed_layer(fake_clock: Any) -> None:
    """简报全文只由固定层消息单点持有：任务指令清单只记一行引用，任务状态交付不重复携带简报正文。

    开局请求里固定层简报带全文；续做批的任务状态里简报只剩引用行，流程单切段原位刷新
    固定层消息时指令清单不受影响（镜像只剩队列与固定层两处）。
    """
    server = FakeMaicraft()
    server.enter_world("save-survival", "生存周目")

    def script(_messages: List[Dict[str, Any]]) -> Response:
        return _resp("先观察四周，规划本环节怎么开工")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert (
            await coord.request_game_lead(
                LeadHandoverContext(
                    segment_id="seg-1",
                    segment_title="林地建家",
                    segment_goal="搭一座能遮风挡雨的小木屋",
                    save_name="生存周目",
                    reason="rundown_play",
                ),
                target="minecraft",
            )
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        # 开局请求：固定层简报消息带全文，且简报正文全请求只出现这一次（不再有任务状态副本）
        pinned_first = [m for m in llm.seen[0] if m.get(INSTRUCTION_KEY)]
        assert len(pinned_first) == 1
        assert "林地建家" in pinned_first[0]["content"]
        assert "搭一座能遮风挡雨的小木屋" in pinned_first[0]["content"]
        joined_first = _texts(llm.seen[0])
        assert joined_first.count("搭一座能遮风挡雨的小木屋") == 1
        assert agent.observation()["task_instructions"] == [LEAD_HANDOVER_BRIEF_TASK_ENTRY]

        # 流程单切段：固定层简报原位刷新，任务指令清单仍只有引用行
        agent.receive_rundown_update(segment_id="seg-2", segment_title="下山探矿", segment_goal="找到铁矿露头")
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

        pinned_second = [m for m in llm.seen[1] if m.get(INSTRUCTION_KEY)]
        assert len(pinned_second) == 1 and "下山探矿" in pinned_second[0]["content"]
        states = [m for m in llm.seen[1] if m.get(STATE_KEY)]
        assert states, "续做批应交付任务状态"
        state_text = "\n".join(str(m["content"]) for m in states)
        assert "全文见对话开头固定层的同名消息" in state_text
        assert "林地建家" not in state_text
        assert "搭一座能遮风挡雨的小木屋" not in state_text
        assert "下山探矿" not in state_text
        assert agent.observation()["task_instructions"] == [LEAD_HANDOVER_BRIEF_TASK_ENTRY]
    finally:
        await _stop_lead_env(env, agent)


async def test_live_ended_cleanly_yields_lead_and_cancels_goals(fake_clock: Any) -> None:
    """live.ended 到达时若仍处于游戏主控态，自动干净收手、取消在跑目标并切回主播态。"""
    server = FakeMaicraft()
    fired = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not fired[0]:
            fired[0] = True
            return _resp(
                "开挖", calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "挖石头"}})]
            )
        return _resp("等挖完")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="采矿"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(agent.tracked_goal_ids) == 1 and not agent.batch_active)
        goal_id = agent.tracked_goal_ids[0]
        coord.publish_spoken_echo("观众说加油挖矿", source="streamer")
        assert agent.observation()["spoken_echo_count"] == 1

        await env["bus"].emit(CoreEvents.LIVE_ENDED, LiveEndedPayload(live_session_id=99), source="test")
        await env["bus"].wait_until_drained()

        assert agent.in_lead_mode is False
        assert coord.mode == "streamer"
        assert server.goals[goal_id]["result"]["status"] == "cancelled"
        assert agent.tracked_goal_ids == []
        assert agent.observation()["spoken_echo_count"] == 0
    finally:
        await _stop_lead_env(env, agent)


async def test_stop_while_in_lead_mode_notifies_coordinator_and_cancels_goals(fake_clock: Any) -> None:
    """游戏主控态下停止/禁用 MinecraftAgent 时，主动通知协调器切回主播主控并取消在跑目标。"""
    server = FakeMaicraft()
    fired = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not fired[0]:
            fired[0] = True
            return _resp(
                "去挖铁矿", calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "挖铁矿"}})]
            )
        return _resp("等待挖矿完成")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, _llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    lead_events: List[AgentLeadChangedPayload] = []
    coord.bind_lead_changed_listener(lambda payload: lead_events.append(payload))

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="采矿"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(agent.tracked_goal_ids) == 1 and not agent.batch_active)
        goal_id = agent.tracked_goal_ids[0]

        # 模拟 Dashboard 停用/热重启停止 Agent：必须主动通知协调器切回主播主控，不能卡死在 mode="game"
        await agent.stop()
        await env["bus"].wait_until_drained()

        assert agent.in_lead_mode is False
        assert coord.mode == "streamer"
        assert coord.active_lead_agent is None
        assert server.goals[goal_id]["result"]["status"] == "cancelled"
        assert lead_events[-1].mode == "streamer"
        assert lead_events[-1].lead_agent == "streamer"
        assert lead_events[-1].previous_lead == "minecraft"
        assert lead_events[-1].reason == "agent_stopped"
    finally:
        await _stop_lead_env(env, agent)


# ======================================================================
# 4. 自主循环语义：不发 undelivered、待办推进、有界等待与防空转保护
# ======================================================================


async def test_lead_loop_continues_open_todos_and_guards_against_spin(fake_clock: Any) -> None:
    """主控态有未完成待办时自动提醒推进，连续无行动达上限后触发防空转保护挂起，且绝不发 undelivered。"""
    server = FakeMaicraft()
    calls_made = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        calls_made[0] += 1
        if calls_made[0] == 1:
            return _resp(
                "先建一条待办",
                calls=[
                    _call(
                        "minecraft_todo",
                        {"action": "write", "todos": [{"content": "找羊剪羊毛", "status": "pending"}]},
                    )
                ],
            )
        # 后续故意连续不调用工具，验证先提醒推进再触发防空转保护挂起
        return _resp("先看看再说")

    env = _make_lead_env(
        server=server,
        script=script,
        fake_clock=fake_clock,
        lead_max_empty_turns=2,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    reports: List[GamePayload] = []

    async def _capture_report(_n: str, p: GamePayload, _s: str) -> None:
        reports.append(p)

    env["bus"].on(CoreEvents.GAME_REPORT, _capture_report, model_class=GamePayload)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="牧场"), target="minecraft") == "minecraft"
        )
        # 第 1 步写 todo；第 2、3 步无 tool_calls 触发 2 次 [自主推进] 提醒；第 4 步再次无行动命中防空转上限挂起
        await _wait_until(lambda: agent.observation()["lead_idle_waiting"] and not agent.batch_active)
        await env["bus"].wait_until_drained()

        assert len(llm.seen) == 4
        assert "[自主推进]" in _texts(llm.seen[2])
        assert "[自主推进]" in _texts(llm.seen[3])
        assert reports == []  # 绝不发 undelivered / escalation
        assert agent.in_lead_mode is True
        assert agent.observation()["task_finished"] is False
    finally:
        await _stop_lead_env(env, agent)


async def test_lead_loop_bounded_idle_wakeup_then_halts_until_external_event(fake_clock: Any) -> None:
    """无待办自然结束后进入有界休眠（按假时钟唤醒一次），连续空转达上限后彻底挂起纯等外部事件。"""
    server = FakeMaicraft()
    env = _make_lead_env(
        server=server,
        script=lambda _messages: _resp("眼下先观望一下"),
        fake_clock=fake_clock,
        lead_idle_wakeup_s=30.0,
        lead_max_empty_turns=2,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    reports: List[GamePayload] = []

    async def _capture_report(_n: str, p: GamePayload, _s: str) -> None:
        reports.append(p)

    env["bus"].on(CoreEvents.GAME_REPORT, _capture_report, model_class=GamePayload)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="自由探索"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)
        assert agent.observation()["lead_idle_waiting"] is True
        assert reports == []

        # 假时钟只前进 10 秒（未满 30 秒）：不提前唤醒
        fake_clock.tick(10_000)
        server.body_event("sky_changed", "微风拂过")  # 触发事件页刷新（不直接唤醒）
        await _settle_loop(env["bus"])
        assert len(llm.seen) == 1

        # 假时钟前进 25 秒（累计 35 秒 >= 30 秒）：有界休眠到点唤醒一次
        fake_clock.tick(25_000)
        server.body_event("sky_changed", "云朵飘过")
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)
        assert "短暂休整结束" in _texts(llm.seen[1])

        # 第二次仍无行动（达到 lead_max_empty_turns=2）：即使再前进 120 秒也不再自唤醒，严格零空转
        fake_clock.tick(120_000)
        server.body_event("sky_changed", "天色渐晚")
        await _settle_loop(env["bus"])
        assert len(llm.seen) == 2
        assert reports == []
    finally:
        await _stop_lead_env(env, agent)


# ======================================================================
# 5. 直接主导游戏公屏 & 非强杀观众建议 & 零唤醒台词回执
# ======================================================================


async def test_lead_mode_directly_handles_player_chat_even_casual_banter(fake_clock: Any) -> None:
    """主控态下身边同伴的日常闲聊游戏公屏经 2 秒合批窗唤醒游戏循环，由游戏侧直接用 chat 回应同伴。"""
    server = FakeMaicraft()
    replied = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        text = _texts(messages)
        if "今天建得不错呀" in text and not replied[0]:
            replied[0] = True
            return _resp(
                "回同伴一句",
                calls=[
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "chat", "parameters": {"message": "谢谢夸奖，一会来参观"}}},
                    )
                ],
            )
        return _resp("先看着")

    async def _no_real_sleep(_delay_ms: int) -> None:
        return None

    env = _make_lead_env(
        server=server,
        script=script,
        fake_clock=fake_clock,
        lead_idle_wakeup_s=0.0,
        chat_flush_wait=_no_real_sleep,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="联机日常"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

        # 发送一条身边同伴（10 格内）不含喊停/点名关键词的普通日常闲聊游戏公屏，推进假时钟 2 秒后经合批唤醒
        await env["bus"].emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="同伴甲",
                sender_distance=10.0,
                content="今天建得不错呀",
            ),
            source="test",
        )
        await env["bus"].wait_until_drained()
        fake_clock.tick(2_000)
        assert await agent.flush_pending_chat() is True

        await _wait_until(lambda: replied[0] and not agent.batch_active)
        prompt_text = _texts(llm.seen[1])
        assert "[游戏公屏合批]" in prompt_text
        assert "[游戏公屏·身边10格] 同伴甲：今天建得不错呀" in prompt_text
        chat_calls = [args for args in server.calls_to("execute") if (args.get("goal") or {}).get("ability") == "chat"]
        assert len(chat_calls) == 1
        assert chat_calls[0]["goal"]["parameters"]["message"] == "谢谢夸奖，一会来参观"
    finally:
        await _stop_lead_env(env, agent)


async def test_receive_suggestion_is_non_destructive_and_preserves_running_goal(fake_clock: Any) -> None:
    """观众建议经 receive_suggestion 入队唤醒但不取消在跑目标、不建委派记录。"""
    server = FakeMaicraft()
    started_goal = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not started_goal[0]:
            started_goal[0] = True
            return _resp(
                "先去砍树", calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "砍树"}})]
            )
        return _resp("收到建议，砍完树再去")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        # 非主控空闲态拒收建议
        assert await agent.receive_suggestion("空闲时试试") is False

        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="砍树"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(agent.tracked_goal_ids) == 1 and not agent.batch_active)
        goal_id = agent.tracked_goal_ids[0]
        calls_before = len(llm.seen)

        # 通过框架坐标发送观众建议（带重复来源原话）
        result = await coord.send_suggestion(
            "观众想看去河边钓鱼",
            source="streamer",
            source_dialogue=["观众想看去河边钓鱼", "水友1：去钓鱼吧", "水友1：去钓鱼吧"],
        )
        assert result == {"accepted": True, "target": "minecraft", "lead_agent": "minecraft", "reason": ""}

        await _wait_until(lambda: len(llm.seen) > calls_before and not agent.batch_active)
        # 在跑目标完好无损，绝不被强杀
        assert server.goals[goal_id]["state"] == "running"
        assert goal_id in agent.tracked_goal_ids
        assert len(env["records"]) == 0

        latest_text = _texts(llm.seen[-1])
        assert "[直播间建议]" in latest_text
        assert "建议内容：观众想看去河边钓鱼" in latest_text
        assert latest_text.count("水友1：去钓鱼吧") == 1
    finally:
        await _stop_lead_env(env, agent)


async def test_spoken_echo_zero_wakeup_and_attached_on_next_reasoning_step(fake_clock: Any) -> None:
    """receive_spoken_echo 严格零唤醒，仅在下一次正常推理步里极简拼入 [直播间刚说过]。"""
    server = FakeMaicraft()
    env = _make_lead_env(
        server=server,
        script=lambda _messages: _resp("明白了"),
        fake_clock=fake_clock,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="日常"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

        # 挂起态连续推 6 条台词回执（含重复），绝不触发任何 LLM 推理
        for idx in range(6):
            coord.publish_spoken_echo(f"主播刚聊到的第 {idx} 个话题", source="streamer")
        coord.publish_spoken_echo("主播刚聊到的第 5 个话题", source="streamer")  # 去重
        await _settle_loop(env["bus"])

        assert len(llm.seen) == 1
        assert agent.observation()["spoken_echo_count"] == 5

        # 直到收到真正外部事件（观众建议）唤醒下一次推理步，才把未读回执一并带上并清空缓冲
        await coord.send_suggestion("回头看看背包")
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)
        second_text = _texts(llm.seen[1])
        assert "[直播间刚说过]" in second_text
        assert "主播刚聊到的第 0 个话题" not in second_text  # 超出 5 条上限已滚出
        assert "主播刚聊到的第 5 个话题" in second_text
        assert agent.observation()["spoken_echo_count"] == 0

        # 再次唤醒时不重复注入已经消费过的回执
        await coord.send_suggestion("再看一眼天色")
        await _wait_until(lambda: len(llm.seen) == 3 and not agent.batch_active)
        assert "[直播间刚说过]" not in str(llm.seen[2][-1].get("content", ""))
    finally:
        await _stop_lead_env(env, agent)


# ======================================================================
# 6. 主播侧 minecraft_chat_send 业务拒绝与 guide_for 动态切换
# ======================================================================


async def test_streamer_chat_send_blocked_and_guide_switches_in_lead_mode(fake_clock: Any) -> None:
    """主控态下禁用主播侧 minecraft_chat_send（返回 business_fail_result 不熔断）并切换 guide_for；收权后 100% 恢复。"""
    server = FakeMaicraft()
    env = _make_lead_env(
        server=server,
        script=lambda _messages: _resp("待机"),
        fake_clock=fake_clock,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    registry: ToolRegistry = env["registry"]
    mc_provider = next(p for p in registry.providers() if p.name == "minecraft")

    try:
        # 1. 非主控态：保持原 STREAMER_GUIDE 且 minecraft_chat_send 正常发送
        assert mc_provider.guide_for("streamer") == STREAMER_GUIDE
        assert mc_provider.guide_for("minecraft") == ""
        ok_send = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_chat_send",
                arguments={"text": "大家好我来了"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert ok_send.success is True
        assert ok_send.structured_content["success"] is True

        # 2. 进入游戏主控态：guide_for("streamer") 切为只读主控说明；minecraft_chat_send 返回业务拒绝且不熔断
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="联机"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        lead_guide = mc_provider.guide_for("streamer")
        assert lead_guide == STREAMER_LEAD_GUIDE
        assert "minecraft_glance" in lead_guide
        assert "minecraft_get_work_log" in lead_guide
        assert "framework_suggest" in lead_guide
        assert "framework_delegate" not in lead_guide
        assert "minecraft_chat_send" not in lead_guide

        calls_before = len(server.calls_to("execute"))
        for _ in range(4):
            blocked = await registry.invoke(
                ToolInvocation(
                    tool_name="minecraft_chat_send",
                    arguments={"text": "主播别乱承诺"},
                    source="planner-react",
                    invoking_agent="streamer",
                )
            )
            assert blocked.success is False
            assert blocked.failure_kind == "business"
            assert "主控态" in (blocked.error_message or "")
        assert registry.is_tripped("minecraft_chat_send") is False
        assert len(server.calls_to("execute")) == calls_before  # 未触碰底层 chat 能力

        # 3. 收权回主播主控：guide_for 与 minecraft_chat_send 100% 恢复原样
        await coord.reclaim_streamer_lead(reason="back_to_talk")
        assert mc_provider.guide_for("streamer") == STREAMER_GUIDE
        ok_after = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_chat_send",
                arguments={"text": "我回来了"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert ok_after.success is True
        assert ok_after.structured_content["success"] is True
    finally:
        await _stop_lead_env(env, agent)


# ======================================================================
# 7. 运行态保护：MCP 断连降级、重连不乱自启、LLM 连续失败与致命故障降级
# ======================================================================


async def test_mcp_disconnect_degrades_to_streamer_and_reconnect_stays_safe(fake_clock: Any) -> None:
    """主控态期间 MCP 断连主动降级回主播主控；重连恢复后保持安全待命，不自行抢回主控也不乱启循环。"""
    server = _McpDisconnectableProvider()
    mcp_client = SimpleNamespace(connected=True)
    env = _make_lead_env(
        server=server,
        script=lambda _messages: _resp("正在看周围"),
        fake_clock=fake_clock,
        mcp_client=mcp_client,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    lead_events: List[AgentLeadChangedPayload] = []
    coord.bind_lead_changed_listener(lambda p: lead_events.append(p))

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="探险"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)
        assert coord.mode == "game"

        # 模拟 MCP 突然断连（客户端断开 + 工具摘除 + 触发连接事件页/状态变化）
        mcp_client.connected = False
        server.tools_exposed = False
        server.body_event("sky_changed", "断连前最后一次轮询")
        await _wait_until(lambda: coord.mode == "streamer" and not agent.in_lead_mode)

        assert agent.can_take_lead() is False
        assert lead_events[-1].mode == "streamer"
        assert lead_events[-1].reason == "mcp_disconnected"

        # 模拟 MCP 重连恢复：can_take_lead 恢复 True，但不自行切回主控、不自启 LLM 循环
        mcp_client.connected = True
        server.tools_exposed = True
        env["registry"].refresh_provider_tools(server)
        await _settle_loop(env["bus"])

        assert agent.can_take_lead() is True
        assert agent.in_lead_mode is False
        assert coord.mode == "streamer"
        assert len(llm.seen) == 1  # 未乱自启
    finally:
        await _stop_lead_env(env, agent)


@pytest.mark.parametrize(
    ("responses", "expected_reason", "expected_calls", "recovers_after_cooldown"),
    [
        (
            [
                Response(success=False, error="timeout-1"),
                Response(success=False, error="timeout-2"),
                Response(success=False, error="timeout-3"),
            ],
            "llm_unavailable",
            3,
            True,
        ),
        (
            [Response(success=False, error="余额不足", fault_kind="balance")],
            "llm_fatal:balance",
            1,
            False,
        ),
    ],
)
async def test_llm_failure_in_lead_mode_triggers_graceful_fallback(
    fake_clock: Any,
    responses: List[Response],
    expected_reason: str,
    expected_calls: int,
    recovers_after_cooldown: bool,
) -> None:
    """主控态下 LLM 连续失败达阈值或致命故障时，主动通知协调器平滑降级回主播主控。"""
    server = FakeMaicraft()
    idx = [0]

    def script(_messages: List[Dict[str, Any]]) -> Response:
        cur = responses[min(idx[0], len(responses) - 1)]
        idx[0] += 1
        return cur

    env = _make_lead_env(
        server=server,
        script=script,
        fake_clock=fake_clock,
        lead_llm_failure_threshold=3,
        lead_llm_retry_delay_s=0.0,
        lead_llm_cooldown_s=60.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    lead_events: List[AgentLeadChangedPayload] = []
    coord.bind_lead_changed_listener(lambda p: lead_events.append(p))

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="建造"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: coord.mode == "streamer" and not agent.in_lead_mode and not agent.batch_active)

        assert len(llm.seen) == expected_calls
        assert lead_events[-1].mode == "streamer"
        assert lead_events[-1].reason == expected_reason
        assert agent.can_take_lead() is False

        # 冷却期内仍不可接管；推进假时钟超过冷却期后，仅瞬时失败允许重新评估，致命故障维持 False
        fake_clock.tick(30_000)
        assert agent.can_take_lead() is False
        fake_clock.tick(35_000)
        assert agent.can_take_lead() is recovers_after_cooldown
    finally:
        await _stop_lead_env(env, agent)


async def test_unreachable_failure_retries_then_recovers_in_lead_mode(fake_clock: Any) -> None:
    """主控态全模型连不上首败：不判死，按间隔重试整轮调用，第二轮成功即恢复正常。"""
    server = FakeMaicraft()
    responses = [
        Response(success=False, error="全模型连接失败", fault_kind="unreachable"),
        _resp("继续观察"),
    ]
    idx = [0]

    def script(_messages: List[Dict[str, Any]]) -> Response:
        cur = responses[min(idx[0], len(responses) - 1)]
        idx[0] += 1
        return cur

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="建造"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)

        assert coord.mode == "game"
        assert agent.in_lead_mode is True
        assert agent.can_take_lead() is True  # 未设降级冷却，主控权未交回
    finally:
        await _stop_lead_env(env, agent)


async def test_unreachable_retry_counter_resets_after_success(fake_clock: Any) -> None:
    """主控态连不上重试耗尽前某轮成功：计数清零，之后的连不上重新按满额轮数重试。"""
    server = FakeMaicraft()
    continue_work = _resp(
        "接着干", calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "挖石头"}})]
    )
    responses = [
        Response(success=False, error="断-1", fault_kind="unreachable"),
        Response(success=False, error="断-2", fault_kind="unreachable"),
        Response(success=False, error="断-3", fault_kind="unreachable"),
        continue_work,  # 第 4 次成功（3 次重试耗尽前的最后一轮），带工具调用让本批继续推进
        Response(success=False, error="断-4", fault_kind="unreachable"),  # 计数已清零，应重新重试而非判死
        _resp("收尾"),
    ]
    idx = [0]

    def script(_messages: List[Dict[str, Any]]) -> Response:
        cur = responses[min(idx[0], len(responses) - 1)]
        idx[0] += 1
        return cur

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="建造"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 6 and not agent.batch_active)

        # 计数若未清零，第 5 次连不上会立即判死交回主播；这里仍留在主控且走满了 6 次调用
        assert coord.mode == "game"
        assert agent.in_lead_mode is True
    finally:
        await _stop_lead_env(env, agent)


async def test_unreachable_retries_exhausted_falls_back_fatal(fake_clock: Any) -> None:
    """主控态连不上重试满 3 轮仍全败：走既有致命降级路径，报错文案与判死口径一致。"""
    server = FakeMaicraft()
    error_messages: List[str] = []

    async def on_game_error(_event_name: str, payload: GamePayload, _source: str) -> None:
        error_messages.append(payload.message)

    bus = EventBus(enable_stats=False)
    bus.on(CoreEvents.GAME_ERROR, on_game_error, GamePayload)

    idx = [0]

    def script(_messages: List[Dict[str, Any]]) -> Response:
        idx[0] += 1
        return Response(success=False, error="全模型连接失败", fault_kind="unreachable")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, bus=bus)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    lead_events: List[AgentLeadChangedPayload] = []
    coord.bind_lead_changed_listener(lambda p: lead_events.append(p))

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="建造"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: coord.mode == "streamer" and not agent.in_lead_mode and not agent.batch_active)
        await bus.wait_until_drained()

        assert len(llm.seen) == 4  # 首轮 + 3 轮重试
        assert lead_events[-1].reason == "llm_fatal:unreachable"
        assert agent.can_take_lead() is False
        assert (
            error_messages[-1] == "游戏侧模型不可用（连不上）：全模型连接失败；游戏那边现在动不了，派活没用，等运营处理"
        )
    finally:
        await _stop_lead_env(env, agent)


async def test_mcp_reconnect_notifies_ready_listener_without_self_grabbing_lead(fake_clock: Any) -> None:
    """直播中 MCP 重连恢复时，MinecraftAgent 仅发送 mcp_reconnected 就绪通知，不自行抢回主控权。"""
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(_StreamerStub())
    coord = LeadCoordinator(manager, event_bus=bus, clock=fake_clock.now_ms)

    ready_events: List[tuple[str, str]] = []
    coord.bind_ready_listener(lambda name, reason: ready_events.append((name, reason)))

    class _ReconnectableMcpClient:
        def __init__(self) -> None:
            self.connected = False

        async def close(self) -> None:
            self.connected = False

    class _ReconnectableMcpProvider(_McpDisconnectableProvider):
        def __init__(self, client: _ReconnectableMcpClient) -> None:
            super().__init__()
            self._client = client
            self.tools_exposed = False
            self.switch_config: Dict[str, Any] = {}

        async def setup(self) -> int:
            return len(self.list_tools())

        def start_recovery(self) -> None:
            return None

    fake_client = _ReconnectableMcpClient()
    fake_provider = _ReconnectableMcpProvider(fake_client)

    agent = assemble_minecraft_agent(
        config=MinecraftConfig(mcp=McpServerConfig(enabled=True, url="http://127.0.0.1:8766/mcp"), events_wait_ms=1000),
        llm=ScriptLlm(lambda _messages: _resp("待机")),
        bus=bus,
        registry=registry,
        live=True,
        clock=lambda: fake_clock.now_ms() / 1000.0,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        mcp_client_factory=lambda _name, _cfg: fake_client,
        mcp_provider_factory=lambda **_kwargs: fake_provider,
    )
    manager.register(agent)
    await agent.start()

    try:
        assert agent.can_take_lead() is False
        assert fake_provider.on_connection_changed is not None

        # 模拟 MCP 重连成功并触发连接恢复回调
        fake_client.connected = True
        fake_provider.tools_exposed = True
        fake_provider.on_connection_changed(True)
        await _wait_until(lambda: len(ready_events) == 1)

        assert ready_events == [("minecraft", "mcp_reconnected")]
        assert agent.can_take_lead() is True
        # 未自行抢权：没有主播监听器裁决交权时，协调器仍维持 streamer 态
        assert coord.mode == "streamer"
        assert agent.in_lead_mode is False
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_commentary_self_echo_not_reinjected_on_next_step_while_external_echo_kept(fake_clock: Any) -> None:
    """framework_commentary 同步产出自产回声时，紧邻下一步不尾插该自产回声，且保留早先外部主播回声。"""
    server = FakeMaicraft()
    step = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step[0] += 1
        if step[0] == 1:
            return _resp(
                "开工并顺手解说一句",
                calls=[
                    _call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "砍白桦木"}}, "c_gather"),
                    _call(
                        "framework_commentary",
                        {"summary": "正在营地西边砍白桦木准备扩建", "mood": "neutral", "urgency": "normal"},
                        "c_comm",
                    ),
                ],
            )
        return _resp("继续等后台砍树完成")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, lead_idle_wakeup_s=0.0)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        # 模拟主播侧同步润色播报并立即把刚说出的解说回声推回游戏侧（与 StreamerAgent 生产 source="game_commentary" 一致）
        coord.publish_spoken_echo(f"主播润色：{req.summary}", source="game_commentary")
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="扩建营地"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

        # 第 2 步是刚发完 framework_commentary 的紧邻步：不得尾插刚刚自产的 [直播间刚说过]
        assert len(llm.seen) == 2
        step2_tail = str(llm.seen[1][-1].get("content") or "")
        assert "[直播间刚说过]" not in step2_tail
        assert "正在营地西边砍白桦木" not in step2_tail
        assert agent.observation()["spoken_echo_count"] == 0

        # 之后主播独立回复观众弹幕（非本步自产回声），在下一次外部事件唤醒时照常带入
        coord.publish_spoken_echo("刚回复观众说今晚会盖二楼", source="streamer")
        assert agent.observation()["spoken_echo_count"] == 1
        await coord.send_suggestion("顺便留点木板")
        await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)
        assert "刚回复观众说今晚会盖二楼" in _texts(llm.seen[2])
    finally:
        await _stop_lead_env(env, agent)


async def test_commentary_only_step_with_running_goal_yields_immediately_without_extra_llm_turn(
    fake_clock: Any,
) -> None:
    """后台已有运行中目标且无排队事件时，仅含 framework_commentary 的推理步直接让出等待，不空烧下一轮。"""
    server = FakeMaicraft()
    commentary_calls: List[str] = []

    def script(messages: List[Dict[str, Any]]) -> Response:
        joined = _texts(messages)
        if "[直播间静默提醒]" in joined and not commentary_calls:
            commentary_calls.append("sent")
            return _resp(
                "后台还在挖矿，顺手给观众解说一句近况",
                calls=[
                    _call(
                        "framework_commentary",
                        {"summary": "正在矿道深处继续采集铁矿，再挖几块就回营地", "urgency": "normal"},
                        "c_only_comm",
                    )
                ],
            )
        if not server.goals:
            return _resp(
                "开始下矿挖铁",
                calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "挖铁矿"}}, "c_start")],
            )
        return _resp("后台在跑，静默等待")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, lead_idle_wakeup_s=0.0)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        coord.publish_spoken_echo(f"主播润色：{req.summary}", source="game_commentary")
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="采矿"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(agent.tracked_goal_ids) == 1 and not agent.batch_active)
        turns_before_nudge = len(llm.seen)

        # 触发静默提醒：模型只调一次 framework_commentary -> 直接让出等待，仅消耗 1 次 LLM 调用（绝不空烧第 2 次）
        coord.publish_silence_nudge(silent_ms=90_000)
        await _wait_until(lambda: bool(commentary_calls) and not agent.batch_active)
        await _settle_loop(env["bus"])

        assert len(llm.seen) == turns_before_nudge + 1
        assert agent.observation()["spoken_echo_count"] == 0
        assert len(agent.tracked_goal_ids) == 1
    finally:
        await _stop_lead_env(env, agent)


async def test_commentary_strip_preserves_concurrent_external_echo_and_does_not_yield_on_failed_commentary(
    fake_clock: Any,
) -> None:
    """并发外部主播回声在 framework_commentary 期间不被误吞；解说调用参数报错未受理时不提前让出等待。"""
    server = FakeMaicraft()
    step = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step[0] += 1
        if step[0] == 1:
            return _resp(
                "开工并提交实况解说",
                calls=[
                    _call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "采圆石"}}, "c_gather"),
                    _call(
                        "framework_commentary",
                        {"summary": "正在矿洞口采集圆石准备修炉子", "mood": "neutral", "urgency": "normal"},
                        "c_comm_ok",
                    ),
                ],
            )
        if step[0] == 2:
            # 紧邻步收到并发外部弹幕回声后，故意发一次空 summary 的非法解说调用，验证失败不会提前让出
            return _resp(
                "尝试发一条非法空解说",
                calls=[_call("framework_commentary", {"summary": ""}, "c_comm_bad")],
            )
        return _resp("收到错误观察后正常收尾等待")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, lead_idle_wakeup_s=0.0)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        # 模拟在 framework_commentary await 期间并发穿插一条主播回复观众弹幕的外部回声 + 本次自产解说回声
        coord.publish_spoken_echo("刚回复弹幕说待会顺路去修水车", source="streamer")
        coord.publish_spoken_echo(f"主播润色：{req.summary}", source="game_commentary")
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="采圆石"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)

        # 第 2 步：自产 game_commentary 回声被精准剥离，但并发外部 streamer 回声完整保留并注入
        # 尾部取历史最后一条：请求末尾的时刻行是逐请求临时消息，不算历史
        step2_tail = str(history_messages(llm.seen[1])[-1].get("content") or "")
        assert "刚回复弹幕说待会顺路去修水车" in step2_tail
        assert "正在矿洞口采集圆石" not in step2_tail

        # 第 2 步调非法空 summary 报错未受理 -> 不触发提前让出，模型顺利进入第 3 步看到报错并收尾
        assert len(llm.seen) == 3
        step3_text = _texts(llm.seen[2])
        assert "commentary 需要非空的 summary" in step3_text
    finally:
        await _stop_lead_env(env, agent)


async def test_commentary_premise_guard_rejects_right_after_goal_submit(fake_clock: Any) -> None:
    """解说前提守卫接线：同批"提交目标后紧跟普通解说"被守卫拒回，解说未经主播受理，并发出结构化观测事件。"""
    server = FakeMaicraft()
    commentaries: List[CommentaryRequest] = []
    rejected_events: List[GameCommentaryRejectedPayload] = []
    step = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step[0] += 1
        if step[0] == 1:
            return _resp(
                "开干并给直播间报进展",
                calls=[
                    _call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "砍橡木原木"}}, "c_gather"),
                    _call(
                        "framework_commentary",
                        {"summary": "正在砍橡木原木准备盖小屋", "mood": "excited", "urgency": "normal"},
                        "c_comm",
                    ),
                ],
            )
        return _resp("解说被守卫拒回，等待目标结果")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    bus: EventBus = env["bus"]

    async def _on_rejected(event_name: str, payload: GameCommentaryRejectedPayload, source: str) -> None:
        del event_name, source
        rejected_events.append(payload)

    bus.on(CoreEvents.GAME_COMMENTARY_REJECTED, _on_rejected, model_class=GameCommentaryRejectedPayload)
    agent, llm, _ = await _start_lead_env(env, commentary_guard_window_ms=2000)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        commentaries.append(req)
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="林地建家"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)
        await bus.wait_until_drained()

        # 解说未送达主播侧解说处理器（守卫在工具执行前拦截）
        assert commentaries == []
        # 模型下一步读到的工具回执是守卫的拒收文案（含目标编号与“先说打算再下目标”指引）
        step2_text = _texts(llm.seen[1])
        assert "解说暂不受理" in step2_text
        assert "发起目标前提交解说" in step2_text
        # 结构化观测事件落地，包含命中条件、阻塞目标编号与当前窗口时长
        assert len(rejected_events) == 1
        evt = rejected_events[0]
        assert evt.game == "minecraft"
        assert evt.condition == "recently_issued"
        assert evt.blocking_goal_ids == [1]
        assert evt.window_ms == 2000
        assert "解说暂不受理" in evt.reason
    finally:
        await _stop_lead_env(env, agent)


async def test_commentary_guard_allows_plan_before_execute_and_ignores_auxiliary_abilities(fake_clock: Any) -> None:
    """同一步先解说再下目标正常放行；chat/find/body_language/timer 辅助能力既不触发条件①也不触发条件②。"""
    server = FakeMaicraft()
    commentaries: List[CommentaryRequest] = []
    rejected_events: List[GameCommentaryRejectedPayload] = []
    step = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step[0] += 1
        if step[0] == 1:
            # 同一步先提交解说交代打算，再发起非世界状态变更的辅助能力 chat / find / body_language / timer
            return _resp(
                "先说明打算再发辅助能力",
                calls=[
                    _call(
                        "framework_commentary",
                        {"summary": "打算先打个招呼顺便查一下附近矿脉", "mood": "neutral", "urgency": "normal"},
                        "c_plan",
                    ),
                    _call(
                        "maicraft_execute",
                        {
                            "goal": {
                                "ability": "maicraft:chat",
                                "purpose": "游戏公屏打招呼",
                                "parameters": {"message": "嗨"},
                            }
                        },
                        "c_chat",
                    ),
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "maicraft:find", "purpose": "找铁矿"}},
                        "c_find",
                    ),
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "maicraft:body_language", "purpose": "点头示意"}},
                        "c_body",
                    ),
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "maicraft:timer", "purpose": "设倒计时"}},
                        "c_timer",
                    ),
                ],
            )
        if step[0] == 2:
            # 辅助能力刚下达未终态（<2 秒）且期间把 chat 目标收成终态：普通解说依然放行，不受条件①②误杀
            server.finish(1, status="done", summary="游戏公屏已发出")
            return _resp(
                "辅助能力在跑/刚结束时提交解说",
                calls=[
                    _call(
                        "framework_commentary",
                        {"summary": "刚跟同伴打完招呼准备动身找铁矿", "mood": "happy", "urgency": "normal"},
                        "c_after_aux",
                    ),
                ],
            )
        return _resp("等待结果")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, lead_idle_wakeup_s=0.0)
    bus: EventBus = env["bus"]

    async def _on_rejected(event_name: str, payload: GameCommentaryRejectedPayload, source: str) -> None:
        del event_name, source
        rejected_events.append(payload)

    bus.on(CoreEvents.GAME_COMMENTARY_REJECTED, _on_rejected, model_class=GameCommentaryRejectedPayload)
    agent, llm, _ = await _start_lead_env(env, commentary_guard_window_ms=2000)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        commentaries.append(req)
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="探矿"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)
        await bus.wait_until_drained()

        assert len(commentaries) == 2
        assert rejected_events == []
    finally:
        await _stop_lead_env(env, agent)


async def test_commentary_guard_silence_nudge_exempts_condition1_once_and_keeps_condition2(fake_clock: Any) -> None:
    """收到 [直播间静默提醒] 后的首次解说豁免条件①、受理后清零；忽略提醒结束本轮后标记清零不跨轮泄漏。"""
    server = FakeMaicraft()
    commentaries: List[CommentaryRequest] = []
    rejected_events: List[GameCommentaryRejectedPayload] = []
    step = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step[0] += 1
        if step[0] == 1:
            # 阶段 1 第 1 步：先下达一个普通世界目标 #1
            return _resp(
                "先下达采石目标",
                calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "采圆石"}}, "c_g1")],
            )
        if step[0] == 2:
            # 阶段 1 第 2 步：不调工具自然让出，等待后台目标
            return _resp("等待采石推进")
        if step[0] == 3:
            # 阶段 2（收到静默提醒后）：仅过 500ms（仍在 2 秒窗内），首次解说应豁免条件①成功受理；
            # 同一步内紧接着再发第二次解说，豁免已消耗，应被条件①拒回；
            # 本步仅调用 framework_commentary 且首次已受理成功 + 后台有目标，随后自动让出结束本批
            assert "[直播间静默提醒]" in _texts(messages)
            return _resp(
                "收到静默提醒后连续两次解说",
                calls=[
                    _call(
                        "framework_commentary",
                        {"summary": "正在矿洞采圆石，进度顺利", "mood": "neutral", "urgency": "normal"},
                        "c_nudge_first",
                    ),
                    _call(
                        "framework_commentary",
                        {"summary": "马上再补充一句进展", "mood": "neutral", "urgency": "normal"},
                        "c_nudge_second",
                    ),
                ],
            )
        if step[0] == 4:
            # 阶段 3（再次收到静默提醒但模型忽略、不调工具直接结束本轮）：标记应在批次退出时清零
            assert "[直播间静默提醒]" in _texts(messages)
            return _resp("眼下暂无新变化，直接结束本轮")
        if step[0] == 5:
            # 阶段 4（普通建议唤醒，不含静默提醒）：紧跟刚下达目标 #2 后解说，应被条件①拦截（验证上一轮未泄漏）
            return _resp(
                "下达新目标后尝试普通解说",
                calls=[
                    _call("maicraft_execute", {"goal": {"ability": "mine", "purpose": "挖铁矿"}}, "c_g2"),
                    _call(
                        "framework_commentary",
                        {"summary": "正在挖铁矿", "mood": "neutral", "urgency": "normal"},
                        "c_no_leak",
                    ),
                ],
            )
        return _resp("被拦后让出等待")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, lead_idle_wakeup_s=0.0)
    bus: EventBus = env["bus"]

    async def _on_rejected(event_name: str, payload: GameCommentaryRejectedPayload, source: str) -> None:
        del event_name, source
        rejected_events.append(payload)

    bus.on(CoreEvents.GAME_COMMENTARY_REJECTED, _on_rejected, model_class=GameCommentaryRejectedPayload)
    agent, llm, _ = await _start_lead_env(env, commentary_guard_window_ms=2000)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        commentaries.append(req)
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        # 阶段 1：进入主控下达目标 #1 并让出等待
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="采石挖矿"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: step[0] >= 2 and not agent.batch_active)

        # 仅推进 500ms（仍在 2000ms 条件①窗内），投递静默提醒
        fake_clock.tick(500)
        agent.receive_silence_nudge(silent_ms=80_000)
        await _wait_until(lambda: step[0] >= 3 and not agent.batch_active)
        await bus.wait_until_drained()

        # 静默提醒后首次解说豁免条件①成功送达；同批第二次解说恢复条件①拦截
        assert [c.summary for c in commentaries] == ["正在矿洞采圆石，进度顺利"]
        assert len(rejected_events) == 1
        assert rejected_events[0].condition == "recently_issued"
        assert rejected_events[0].blocking_goal_ids == [1]

        # 阶段 3：推进 3000ms 让 #1 超窗，再发一次静默提醒但模型忽略直接结束本轮
        fake_clock.tick(3000)
        agent.receive_silence_nudge(silent_ms=90_000)
        await _wait_until(lambda: step[0] >= 4 and not agent.batch_active)

        # 阶段 4：用普通观众建议唤醒（非静默提醒），下达新目标 #2 并立即解说 -> 必须被条件①拦截（无跨轮泄漏）
        assert await agent.receive_suggestion("顺便找点铁矿")
        await _wait_until(lambda: step[0] >= 6 and not agent.batch_active)
        await bus.wait_until_drained()
        assert len(commentaries) == 1
        assert len(rejected_events) == 2
        assert rejected_events[1].condition == "recently_issued"
        assert rejected_events[1].blocking_goal_ids == [2]
    finally:
        await _stop_lead_env(env, agent)


async def test_commentary_guard_silence_nudge_still_enforces_condition2_when_goal_settles(fake_clock: Any) -> None:
    """收到 [直播间静默提醒] 后，若本步推理开始时在跑的受守卫目标在本步变为终态，条件②仍 100% 拒回并发事件。"""
    server = FakeMaicraft()
    commentaries: List[CommentaryRequest] = []
    rejected_events: List[GameCommentaryRejectedPayload] = []
    step = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        step[0] += 1
        if step[0] == 1:
            return _resp(
                "下达受守卫目标",
                calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "采圆石"}}, "c_g1")],
            )
        if step[0] == 2:
            return _resp("先让出等待")
        if step[0] == 3:
            # 收到静默提醒后，在本步内目标 #1 通过 goal(cancel) 变为终态，紧接的普通解说触发条件②拒回
            assert "[直播间静默提醒]" in _texts(messages)
            return _resp(
                "先取消再提交旧前提解说",
                calls=[
                    _call("maicraft_goal", {"operation": "cancel", "goal_id": 1}, "c_cancel"),
                    _call(
                        "framework_commentary",
                        {"summary": "还在采圆石呢", "mood": "neutral", "urgency": "normal"},
                        "c_stale",
                    ),
                ],
            )
        return _resp("收到条件②拒回后结束")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock, lead_idle_wakeup_s=0.0)
    bus: EventBus = env["bus"]

    async def _on_rejected(event_name: str, payload: GameCommentaryRejectedPayload, source: str) -> None:
        del event_name, source
        rejected_events.append(payload)

    bus.on(CoreEvents.GAME_COMMENTARY_REJECTED, _on_rejected, model_class=GameCommentaryRejectedPayload)
    agent, llm, _ = await _start_lead_env(env, commentary_guard_window_ms=2000)
    coord: LeadCoordinator = env["coordinator"]

    async def _on_commentary(req: CommentaryRequest) -> CommentaryAck:
        commentaries.append(req)
        return CommentaryAck(accepted=True, spoken=True, reason="spoken")

    coord.bind_commentary_handler(_on_commentary)

    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="采石"), target="minecraft") == "minecraft"
        )
        await _wait_until(lambda: step[0] >= 2 and not agent.batch_active)

        # 推进 500ms（条件①窗口内）发静默提醒 -> 条件①被豁免，但 #1 在本步变终态，条件②仍必须拦截
        fake_clock.tick(500)
        agent.receive_silence_nudge(silent_ms=80_000)
        await _wait_until(lambda: step[0] >= 4 and not agent.batch_active)
        await bus.wait_until_drained()

        assert commentaries == []
        assert len(rejected_events) == 1
        assert rejected_events[0].condition == "settled_during_step"
        assert rejected_events[0].blocking_goal_ids == [1]
        assert rejected_events[0].window_ms == 2000
    finally:
        await _stop_lead_env(env, agent)


async def test_receive_rundown_nudge_wakes_lead_mode_and_replaces_pending_without_stacking(fake_clock: Any) -> None:
    """receive_rundown_nudge：非主控忽略，主控态入队唤醒并支持原地替换防堆积，提醒可调 rundown_control。"""
    server = FakeMaicraft()
    env = _make_lead_env(
        server=server,
        script=lambda _msgs: _resp("收到流程单提醒"),
        fake_clock=fake_clock,
        lead_idle_wakeup_s=0.0,
    )
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]

    try:
        # 非主控态直接忽略
        agent.receive_rundown_nudge(
            segment_id="seg-1",
            segment_title="营地建设",
            elapsed_ms=1_800_000,
            expected_ms=1_500_000,
            next_segment_id="seg-2",
            next_segment_title="下矿探险",
        )
        assert agent.queued_messages == []

        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="营地建设"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

        # 暂停循环后连续推送两次流程单超时提醒：只留最新一条，不堆积两条
        await agent.pause()
        agent.receive_rundown_nudge(
            segment_id="seg-1",
            segment_title="营地建设",
            elapsed_ms=1_800_000,
            expected_ms=1_500_000,
            next_segment_id="seg-2",
            next_segment_title="下矿探险",
        )
        agent.receive_rundown_nudge(
            segment_id="seg-1",
            segment_title="营地建设",
            elapsed_ms=2_100_000,
            expected_ms=1_500_000,
            next_segment_id="seg-2",
            next_segment_title="下矿探险",
        )
        queued_nudges = [item for item in agent.queued_messages if "[流程单超时提醒]" in str(item[1])]
        assert len(queued_nudges) == 1
        assert "35 分钟" in str(queued_nudges[0][1]) or "35分" in str(queued_nudges[0][1])

        await agent.resume()
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)
        nudge_prompt = _texts(llm.seen[1])
        assert "[流程单超时提醒]" in nudge_prompt
        assert "营地建设" in nudge_prompt
        assert "下矿探险" in nudge_prompt
        assert "rundown_control" in nudge_prompt
    finally:
        await _stop_lead_env(env, agent)


def test_format_rundown_nudge_notice_with_next_segment_and_last_segment() -> None:
    """带下一段提示包含 next/renew 指引；末段不再诱导调用 next，仅提示计划时间已到、收尾交权或 renew 续期。"""
    with_next = format_rundown_nudge_notice(
        segment_id="play_1",
        segment_title="主线探索",
        elapsed_ms=960_000,
        expected_ms=900_000,
        next_segment_id="closing",
        next_segment_title="收尾告别",
    )
    assert with_next.startswith("[流程单超时提醒]")
    assert "主线探索" in with_next and "16 分钟" in with_next and "15 分钟" in with_next
    assert "这是这一环节的计划时间，不是直播剩余时间；何时下播由运营者决定" in with_next
    assert "收尾告别" in with_next and "closing" in with_next
    assert "rundown_control" in with_next and "next" in with_next and "renew" in with_next

    last_seg = format_rundown_nudge_notice(
        segment_id="closing",
        segment_title="收尾告别",
        elapsed_ms=420_000,
        expected_ms=300_000,
    )
    assert last_seg.startswith("[流程单超时提醒]")
    assert "最后一段" in last_seg and "计划时间已到" in last_seg and "renew" in last_seg
    assert "交还控制权" in last_seg and "next" not in last_seg
    assert "这是这一环节的计划时间" in last_seg
    assert "[流程单超时提醒]" in LEAD_MODE_PROMPT_SECTION
    assert "环节的续期与切换按节目节奏自己判断" in LEAD_MODE_PROMPT_SECTION
    assert "提醒只是核对点，不是行动的触发条件" in LEAD_MODE_PROMPT_SECTION


# ----------------------------------------------------------------------
# 准备下播通知（receive_wrapup_notice）
# ----------------------------------------------------------------------


def test_format_wrapup_notice_uses_distinct_prefixes() -> None:
    """进入与取消两种通知前缀可区分；进入通知先请求收尾宣告再要求停手待命。

    收尾宣告（本场游戏事实的收尾内容）由游戏 Agent 在自己上下文里生成，经
    framework_commentary 带 wrapup_announcement 标记提交、主播润色播出；其余
    普通解说仍被收尾守卫拒回，不与主播侧告别词背靠背双告别（场 90 实证）。
    """
    enter = format_wrapup_notice(cancelled=False)
    cancel = format_wrapup_notice(cancelled=True)
    assert enter.startswith(WRAPUP_NOTICE_PREFIX)
    assert cancel.startswith(WRAPUP_CANCELLED_NOTICE_PREFIX)
    assert "收尾" in enter and "取消" in cancel
    assert "停手待命" in enter and "不再新开目标" in enter
    assert "minecraft_notebook" in enter
    assert "wrapup_announcement=true" in enter, "进入通知请求带标记的收尾宣告要点"
    assert "按目标回执原样讲清" in enter, "宣告素材以回执为准"


def test_wrapup_announcement_requested_in_lead_prompt_section() -> None:
    """主控期收尾规则要求先提交收尾宣告再停手待命；普通解说仍不转述给观众。"""
    assert "先提交一条本场的收尾宣告要点" in LEAD_MODE_PROMPT_SECTION
    assert "wrapup_announcement=true" in LEAD_MODE_PROMPT_SECTION
    assert "除这条收尾宣告外的其余解说不转述给观众" in LEAD_MODE_PROMPT_SECTION


async def test_receive_wrapup_notice_enqueues_and_wakes_lead_loop(fake_clock: Any) -> None:
    """主控态下收到准备下播通知：包装成一条消息入队并置唤醒事件，下一次推理步读到通知文本。"""
    server = FakeMaicraft()

    def _user_text(messages: List[Dict[str, Any]]) -> str:
        # 通知走 user 消息通道；系统提示词里的收尾规则段也含前缀，不能拿全文判
        return " ".join(str(m.get("content")) for m in messages if m.get("role") == "user")

    def script(messages: List[Dict[str, Any]]) -> Response:
        if WRAPUP_NOTICE_PREFIX not in _user_text(messages):
            return _resp("按交接简报继续推进，等待事件唤醒")
        return _resp("收到收尾通知，本轮把手头进度交代后收束")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    coord: LeadCoordinator = env["coordinator"]
    try:
        assert await coord.request_game_lead(LeadHandoverContext(segment_title="林地建家"), target="minecraft") == (
            "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)
        steps_before = len(llm.seen)
        assert all(WRAPUP_NOTICE_PREFIX not in _user_text(m) for m in llm.seen), (
            "进入主控时的 user 消息里还没有收尾通知"
        )

        agent.receive_wrapup_notice(cancelled=False)
        await _wait_until(lambda: len(llm.seen) >= steps_before + 1)
        assert any(WRAPUP_NOTICE_PREFIX in _user_text(m) for m in llm.seen), "通知文本进入下一次推理步的 user 消息"
    finally:
        await _stop_lead_env(env, agent)


async def test_receive_wrapup_notice_ignored_outside_lead_mode(fake_clock: Any) -> None:
    """非主控态收到通知直接忽略：不入队、不唤醒（主播主控态本就不经此旁路）。"""
    server = FakeMaicraft()

    def script(messages: List[Dict[str, Any]]) -> Response:
        del messages
        return _resp("主播主控下不跑自主循环")

    env = _make_lead_env(server=server, script=script, fake_clock=fake_clock)
    agent, llm, _ = await _start_lead_env(env)
    try:
        steps_before = len(llm.seen)
        agent.receive_wrapup_notice(cancelled=False)
        agent.receive_wrapup_notice(cancelled=True)
        await _settle_loop(env["bus"])
        assert len(llm.seen) == steps_before, "非主控态通知不触发任何推理步"
    finally:
        await _stop_lead_env(env, agent)
