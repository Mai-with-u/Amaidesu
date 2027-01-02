"""主播 Agent 接线测试共用构造器与替身。"""

from __future__ import annotations

import inspect
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, ClassVar, Dict, Iterable, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock


from src.agents.streamer.config import StreamerConfig
from src.agents.streamer.constructor_params import (
    StreamerComponents,
    StreamerRepos,
    StreamerServices,
    StreamerSpeechChain,
)
from src.agents.streamer.streamer_agent import StreamerAgent
from src.modules.agents.base import BaseAgent
from src.modules.agents.lead import LeadCoordinator, LeadHandoverContext
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.storage.models.rundown import GAME_OPENING_TALK_RUNDOWN, Rundown
from src.modules.storage.models.social_facts import SocialFact
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider
from src.modules.types.game_save import GameSave
from tests.helpers import FakeClock
from tests.modules.llm.fakes import FakeLLMManager

__all__ = [
    "FakeRoundExecutor",
    "StreamerLeadEnv",
    "enter_game_lead_via_rundown",
    "forbidden_planner_stub",
    "make_streamer_agent",
    "make_streamer_lead_env",
    "start_streamer_lead_env",
    "stop_streamer_lead_env",
    "streamer_config",
    "stub_llm",
    "stub_prompt",
]

# 测试专用隔离诊断流目录：主播 Agent 续播重放（递话/未结便条/玩家聊天/礼物）数据源的缺省值。
# 生产构造器不传 events_dir 时按进程当前目录解析到 logs/events——测试从主工作区跑时那正是
# 真实实例的诊断流，续播场景会把机器上的真实运行数据重放进决策（多出提醒轮、决策上下文
# 掺入机器数据），测试结果随执行目录漂移。EventLogFileReader 对目录缺失按"无数据"降级，
# 这个目录从不创建即等于无重放数据；需要构造真实重放记录的测试显式传入自己的 events_dir
# （先例见 test_prompt_replay.py）。
_ISOLATED_EVENTS_DIR = Path(tempfile.gettempdir()) / "amaidesu-test-isolated-events"


def streamer_config(sections: Optional[Dict[str, Any]] = None) -> StreamerConfig:
    """测试缺省：关闭主动发言与词过滤，攒批窗口缩短；sections 按子段浅合并覆盖。"""
    merged: Dict[str, Any] = {
        "proactive": {"enabled": False},
        "word_filter": {"enabled": False},
        "batch": {"batch_window_ms": 100, "tick_interval_ms": 50},
    }
    for key, value in (sections or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return StreamerConfig.from_dict(merged)


def stub_llm() -> FakeLLMManager:
    """不应被真正调用的 LLM：调用即得到失败响应，而不是悬挂（统一假件 fail 态）。"""
    return FakeLLMManager(fail=True, fail_error="not used")


def stub_prompt() -> MagicMock:
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="PROMPT")
    return prompt


def forbidden_planner_stub(reason: str) -> MagicMock:
    """调用 plan 即断言失败的规划器替身：用于验证某条轻量通路绝不唤醒重型 Planner。"""
    planner_stub = MagicMock()
    planner_stub.plan = AsyncMock(side_effect=AssertionError(reason))
    planner_stub.workbench = MagicMock()
    planner_stub.workbench.reset = MagicMock()
    planner_stub.workbench.current_goals = MagicMock(return_value=[])
    planner_stub.reset_player_notes = MagicMock()
    return planner_stub


class FakeRoundExecutor:
    """决策轮执行器替身：``execute`` 记录调用并返回固定结果，供测试替换决策执行半。

    缺省不消费运营递话提醒队列（真实执行器在任何决策回合入口取空队列）；
    ``drain_reminders = True`` 后经 ``set_reminders_provider`` 接线注入的
    取空动词取空，模拟正常送达，每轮取到的递话与续播重放文本按轮记进
    ``window_reminders`` / ``window_resume_replay`` / ``window_resume_gift_replay``
    （与 ``calls`` 一一对应）。
    """

    def __init__(
        self,
        result: Optional[Dict[str, Any]] = None,
        *,
        on_execute: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.result: Dict[str, Any] = result if result is not None else {}
        self.calls: List[Dict[str, Any]] = []
        self.drain_reminders: bool = False
        # 开窗取到的素材：打开 drain_reminders 后每轮记一条，测试据此看递话/重放随哪一轮送出
        self.window_reminders: List[str] = []
        self.window_resume_replay: List[str] = []
        self.window_resume_gift_replay: List[str] = []
        self.on_execute: Optional[Callable[[Dict[str, Any]], Any]] = on_execute
        self._reminders_provider: Optional[Any] = None
        self._resume_replay_provider: Optional[Any] = None
        self._resume_gift_replay_provider: Optional[Any] = None

    def set_reminders_provider(self, fn: Callable[[], str]) -> None:
        """与真实 DecisionRoundExecutor 同签名的递话来源接线入口。"""
        self._reminders_provider = fn

    def set_resume_replay_provider(self, fn: Callable[[], str]) -> None:
        """与真实 DecisionRoundExecutor 同签名的续播重放来源接线入口。"""
        self._resume_replay_provider = fn

    def set_resume_gift_replay_provider(self, fn: Callable[[], str]) -> None:
        """与真实 DecisionRoundExecutor 同签名的续播礼物重放来源接线入口。"""
        self._resume_gift_replay_provider = fn

    async def execute(
        self,
        batch: List[Any],
        *,
        forced: bool,
        trigger_cause: Any,
        proactive: bool = False,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        entry = {
            "batch": list(batch),
            "forced": forced,
            "trigger_cause": trigger_cause,
            "proactive": proactive,
            **kwargs,
        }
        self.calls.append(entry)
        # 与真实执行器同序：开窗时先取空提醒队列，再取空续播重放与礼物缓冲
        if self.drain_reminders:
            self.window_reminders.append(self._reminders_provider() if self._reminders_provider else "")
            self.window_resume_replay.append(self._resume_replay_provider() if self._resume_replay_provider else "")
            self.window_resume_gift_replay.append(
                self._resume_gift_replay_provider() if self._resume_gift_replay_provider else ""
            )
        if self.on_execute is not None:
            ret = self.on_execute(entry)
            if inspect.isawaitable(ret):
                await ret
        return dict(self.result)


# make_streamer_agent 透传字段 → StreamerAgent 参数包的归类表：字段名与
# constructor_params 各包字段一一对应；不在表内的字段（clock / settle_wait_ms /
# stall_auto_cancel_alerts 等散参）原样透传给构造器。
_STREAMER_PACK_FIELDS: Dict[str, frozenset[str]] = {
    "repos": frozenset(
        {
            "rundown_repo",
            "rundown_instance_repo",
            "rundown_transition_repo",
            "chat_repo",
            "sessions_repo",
            "topic_repo",
            "viewer_repo",
            "commitments_repo",
            "archive_repo",
            "memory_index_repo",
            "memory_cue_log_repo",
            "game_player_repo",
            "social_fact_repo",
            "work_docs_repo",
            "talk_card_repo",
            "event_repo",
        }
    ),
    "services": frozenset(
        {
            "event_bus",
            "tool_registry",
            "privacy_service",
            "embedding_setup",
            "session_manager",
            "stream_recorder",
            "thinking_sink",
            "task_records",
            "lead_coordinator",
            "maigo_lifecycle",
            "maigo_agent_view",
        }
    ),
    "speech_chain": frozenset({"speech_config", "tts_engine", "subtitle_service"}),
    "components": frozenset(
        {
            "planner",
            "replier",
            "round_executor",
            "reply_provider",
            "session_scope",
            "mouth",
            "memory_cues",
            "rundown_coordinator",
            "room_state",
        }
    ),
}


def _collect_streamer_pack_fields(kwargs: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """把透传 kwargs 按字段名归类进各参数包（就地取走已归类的键）。"""
    collected: Dict[str, Dict[str, Any]] = {pack: {} for pack in _STREAMER_PACK_FIELDS}
    for pack, field_names in _STREAMER_PACK_FIELDS.items():
        for field_name in field_names:
            if field_name in kwargs:
                collected[pack][field_name] = kwargs.pop(field_name)
    return collected


def make_streamer_agent(
    sections: Optional[Dict[str, Any]] = None,
    *,
    llm: Any = None,
    prompt: Any = None,
    **kwargs: Any,
) -> StreamerAgent:
    """最小 StreamerAgent；其余构造字段（各参数包字段与散参）按名归类后原样透传。

    透传字段按名拆进 StreamerAgent 的四个参数包：仓储名进 ``repos``、平台服务名进
    ``services``、出声链路名进 ``speech_chain``、内部部件替身名进 ``components``
    （planner / round_executor / speech / rundown_coordinator / room_state 等）。
    替身注入面：传替身时 Agent 直接使用，不内建真件，测试不必穿透私有组装链替换
    LLM/规划器/决策执行半。注入的流程单协调器、发言管线与房间状态经 Agent 的
    只读访问器 ``rundown_coordinator`` / ``speech`` / ``room_state`` 触发与断言，
    不直取私有字段。
    events_dir 未传时注入隔离诊断流目录（``_ISOLATED_EVENTS_DIR``），续播重放
    不读执行目录下的真实诊断流；要构造重放数据的测试显式传自己的 events_dir。
    """
    kwargs.setdefault("events_dir", _ISOLATED_EVENTS_DIR)
    packs = _collect_streamer_pack_fields(kwargs)
    return StreamerAgent(
        config=streamer_config(sections),
        repos=StreamerRepos(**packs["repos"]),
        services=StreamerServices(
            llm_manager=llm or stub_llm(),
            prompt_manager=prompt or stub_prompt(),
            **packs["services"],
        ),
        speech_chain=StreamerSpeechChain(**packs["speech_chain"]),
        components=StreamerComponents(**packs["components"]),
        **kwargs,
    )


@dataclass
class StreamerLeadEnv:
    """动态主从主播侧测试的装配环境：一组默认互连的假件与主播 Agent。

    ``sections`` / 构造期替身经 ``make_streamer_lead_env`` 的同名参数定制；
    缺省装配 = 一名就绪的 FakeAutonomousGameAgent（adventure）+ LeadCoordinator
    + 主播 Agent（默认流程单 GAME_OPENING_TALK_RUNDOWN，配置与仓储同流程单）。
    """

    clock: FakeClock
    bus: EventBus
    manager: AgentManager
    game: "FakeAutonomousGameAgent"
    lead_coord: LeadCoordinator
    agent: StreamerAgent
    round_executor: FakeRoundExecutor


def make_streamer_lead_env(
    prompts: Any,
    *,
    sections: Optional[Dict[str, Any]] = None,
    rundown: Optional[Rundown] = GAME_OPENING_TALK_RUNDOWN,
    game: Optional["FakeAutonomousGameAgent"] = None,
    lead_coord: Optional[LeadCoordinator] = None,
    coordinator_enabled: bool = True,
    round_executor: Optional[FakeRoundExecutor] = None,
    clock: Optional[FakeClock] = None,
    bus: Optional[EventBus] = None,
    agent_kwargs: Optional[Dict[str, Any]] = None,
) -> StreamerLeadEnv:
    """装配默认动态主从环境；不启动，不切权——由测试按需调 start/enter 原语。

    ``rundown`` 同时决定主播配置的 ``rundown_id`` 与预置仓储内容；传 None 表示
    不预置流程单也不写 rundown_id。``coordinator_enabled`` 透传 LeadCoordinator
    的 enabled 构造参数。``agent_kwargs`` 原样透传 make_streamer_agent
    （replier / planner / tts_engine / enter_welcome_debounce_ms 等）。
    """
    env_clock = clock or FakeClock()
    env_bus = bus or EventBus()
    manager = AgentManager()
    env_game = game or FakeAutonomousGameAgent(ready=True)
    manager.register(env_game)
    env_round_executor = round_executor or FakeRoundExecutor()
    merged_sections = dict(sections or {})
    merged_kwargs = dict(agent_kwargs or {})
    if rundown is not None:
        merged_sections.setdefault("rundown_id", rundown.rundown_id)
        merged_kwargs.setdefault("rundown_repo", FakeRundownRepo(rundown))
    env_coord = lead_coord or LeadCoordinator(manager, event_bus=env_bus, clock=env_clock, enabled=coordinator_enabled)
    agent = make_streamer_agent(
        merged_sections,
        prompt=prompts,
        round_executor=env_round_executor,
        lead_coordinator=env_coord,
        event_bus=env_bus,
        clock=env_clock,
        **merged_kwargs,
    )
    return StreamerLeadEnv(
        clock=env_clock,
        bus=env_bus,
        manager=manager,
        game=env_game,
        lead_coord=env_coord,
        agent=agent,
        round_executor=env_round_executor,
    )


async def start_streamer_lead_env(env: StreamerLeadEnv) -> None:
    """启动环境中的游戏 Agent 与主播 Agent（均已注册进 manager）。"""
    await env.game.start()
    env.manager.register(env.agent)
    await env.agent.start()


async def enter_game_lead_via_rundown(
    env: StreamerLeadEnv, *, live_session_id: int = 900, assert_game_lead: bool = True
) -> None:
    """开播并使环境进入游戏主控态。

    开播后若尚未进入游戏主控（当前环节为 talk 段），经流程单 next 推进一段触发
    自动交权；play 首段的流程单在开播时即自动交权，无需推进。
    ``assert_game_lead=False`` 用于 streamer_only 等不交权的用例，只完成开播与推进。
    """
    await env.bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=live_session_id, kind="live", started_at_ms=env.clock()),
        source="test",
    )
    await env.bus.wait_until_drained()
    if not env.lead_coord.is_game_lead:
        await env.agent.rundown_control("next", now_ms=env.clock())
    if assert_game_lead:
        assert env.lead_coord.is_game_lead is True


async def stop_streamer_lead_env(env: StreamerLeadEnv) -> None:
    """停止主播 Agent 与游戏 Agent；bus 交由测试按需 cleanup。"""
    await env.agent.stop()
    await env.game.stop()


class ActiveSessionStub:
    """场次管理器的最小替身：只给出进行中场次的主键与类型（``active_pk=None`` 即未开播）。

    主播 Agent 用 ``active_pk`` 把备忘录落进本场、回忆时排除本场；历史读取与后台心跳
    走 ``resolve_pk``。测试直接改 ``active_pk`` 模拟开播与结算。
    ``wrapup_active_pk`` 同理是准备下播状态的只读镜像（``None`` 即不在收尾），
    主播 Agent 的收尾门禁（结束工具可见性、交权冻结、收场落地校验）都读它。
    """

    def __init__(
        self,
        active_pk: Optional[int] = None,
        active_kind: str = "live",
        wrapup_active_pk: Optional[int] = None,
        prelive_active: bool = False,
    ) -> None:
        self.active_pk = active_pk
        self.active_kind = active_kind
        self.wrapup_active_pk = wrapup_active_pk
        self.prelive_active = prelive_active

    async def resolve_pk(self) -> Optional[int]:
        return self.active_pk


# 长期笔记样本：各节、各种标签、人工行、搁置区与人自己加的节都齐（条目格式与合并测试共用）
SAMPLE_NOTES = """运营写在最前面的说明

## 答应过的事
- 答应老王下次玩恐怖游戏〔未兑现 · 对 老王#12 · 始于 #3 · 最近 #5〕
- 答应全场周末更新整活视频〔已兑现 · 始于 #2 · 最近 #5〕
## 老梗与口头禅
- 翻车时坚称是节目效果〔始于 #1 · 最近 #4 · 不认识的标签〕
- 床名叫咕咕床
## 长线目标
- 给苦力怕盖海景房〔游戏 minecraft · 始于 #2 · 最近 #5〕
## 不确定
- 好像怕黑〔始于 #5 · 最近 #5〕
## 搁置
- 答应小明画头像〔未兑现 · 对 小明#7 · 始于 #1 · 最近 #1 · 原 答应过的事 · 搁置 #4 过期〕
## 运营自己的节
- 周三不播
"""

# 动态主从测试的替身（自 test_dynamic_lead.py 迁入）


class FakeAutonomousGameAgent(BaseAgent):
    """通用自主领航型假游戏 Agent（刻意不用具体游戏名，验证游戏无关边界）。"""

    name = "adventure"
    description = "通用冒险游戏代理"
    supports_autonomous_lead: ClassVar[bool] = True

    def __init__(self, *, ready: bool = True, yield_summary: str = "完成了营地围墙，待补照明") -> None:
        super().__init__()
        self.ready = ready
        self.yield_summary = yield_summary
        self.enter_contexts: List[LeadHandoverContext] = []
        self.received_delegations: List[Tuple[str, str]] = []
        self.released_delegations: List[Tuple[str, str, bool]] = []
        self.on_enter_lead: Optional[Callable[[LeadHandoverContext], Any]] = None
        self.yield_reasons: List[str] = []
        self.spoken_echoes: List[Tuple[str, str, int]] = []
        self.viewer_messages: List[Tuple[str, str]] = []
        self.rundown_updates: List[Tuple[str, str, str, int]] = []
        self.rundown_nudges: List[Dict[str, Any]] = []
        self.silence_nudges: List[int] = []
        self.suggestions: List[Tuple[str, str, Optional[List[str]]]] = []
        self.wrapup_notices: List[bool] = []
        self.woken_by_echo: bool = False

    async def _on_start(self) -> None:
        return None

    async def _on_stop(self) -> None:
        return None

    def list_tools(self) -> Iterable[ToolSpec]:
        return []

    def can_take_lead(self) -> bool:
        return self.ready

    async def enter_lead(self, context: LeadHandoverContext) -> bool:
        if not self.ready:
            return False
        self.enter_contexts.append(context)
        if self.on_enter_lead is not None:
            ret = self.on_enter_lead(context)
            if inspect.isawaitable(ret):
                await ret
        return True

    async def yield_lead(self, *, reason: str = "") -> str:
        self.yield_reasons.append(reason)
        return self.yield_summary

    def receive_viewer_message(self, sender: str, content: str) -> None:
        self.viewer_messages.append((sender, content))

    def receive_spoken_echo(self, text: str, *, source: str = "", timestamp_ms: int = 0) -> None:
        self.spoken_echoes.append((text, source, timestamp_ms))

    def receive_rundown_update(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        segment_goal: str = "",
        expected_ms: int = 0,
        segment_notes: str = "",
        rundown_finished: bool = False,
    ) -> None:
        self.rundown_updates.append((segment_id, segment_title, segment_goal, expected_ms))

    def receive_silence_nudge(self, *, silent_ms: int) -> None:
        self.silence_nudges.append(silent_ms)

    def receive_wrapup_notice(self, *, cancelled: bool) -> None:
        self.wrapup_notices.append(cancelled)

    def receive_rundown_nudge(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        elapsed_ms: int = 0,
        expected_ms: int = 0,
        next_segment_id: str = "",
        next_segment_title: str = "",
    ) -> None:
        self.rundown_nudges.append(
            {
                "segment_id": segment_id,
                "segment_title": segment_title,
                "elapsed_ms": elapsed_ms,
                "expected_ms": expected_ms,
                "next_segment_id": next_segment_id,
                "next_segment_title": next_segment_title,
            }
        )

    async def receive_suggestion(
        self,
        content: str,
        *,
        source: str = "streamer",
        source_dialogue: Optional[List[str]] = None,
    ) -> bool:
        self.suggestions.append((content, source, source_dialogue))
        return True

    def receive_delegation(self, *, instruction: str, source: str = "", task_id: str = "") -> Optional[str]:
        del source
        self.received_delegations.append((task_id, instruction))
        return None

    async def release_delegation(self, task_id: str, *, reason: str = "", handover: bool = False) -> Optional[str]:
        self.released_delegations.append((task_id, reason, handover))
        return self.yield_summary

    def receive_prompt(self, *, content: str, source: str = "") -> bool:
        del content, source
        return True


class FakeRundownRepo:
    """流程单仓储替身：内存字典存取，可只读预置一份，也可增删改查模拟运行中写入。

    构造时传入 ``rundown`` 即预置该份流程单（只读用例的形态）；不传则从空库开始，
    经 ``upsert_rundown`` / ``list_rundowns`` / ``delete_rundown`` 模拟流程单库的
    增删改查。测试也可直接往 ``_store`` 播种绕过异步接口。
    """

    def __init__(self, rundown: Optional[Rundown] = None) -> None:
        self._store: Dict[str, Rundown] = {}
        if rundown is not None:
            self._store[rundown.rundown_id] = rundown

    async def upsert_rundown(self, rundown: Rundown) -> None:
        self._store[rundown.rundown_id] = rundown

    async def get_rundown(self, rundown_id: str) -> Optional[Rundown]:
        return self._store.get(rundown_id)

    async def list_rundowns(self) -> List[Rundown]:
        return list(self._store.values())

    async def delete_rundown(self, rundown_id: str) -> bool:
        return self._store.pop(rundown_id, None) is not None


class RecordingReplier:
    """记录 ``generate`` 入参的回复器替身：预算值与出话内容由构造参数定制。

    每次调用的关键字入参按序记进 ``generate_calls``；``budget_for`` 按
    ``has_target`` 返回构造时给定的两档预算。缺省出话固定回 ``speech``；
    测试需要按入参出话（如按 keep_names 拼欢迎语、按轮次编号）时，在构造后
    覆写 ``respond`` 属性——它接收本次调用入参的拷贝，返回完整出话字典，
    此时 ``generate_calls`` 已含本次调用，可直接用 ``len`` 做轮次编号。
    """

    def __init__(
        self,
        *,
        speech: str = "这句是测试台词",
        llm_request_id: Optional[str] = "req_test",
        budget_with_target: int = 70,
        budget_without_target: int = 30,
    ) -> None:
        self.generate_calls: List[Dict[str, Any]] = []
        self._speech = speech
        self._llm_request_id = llm_request_id
        self._budget_with_target = budget_with_target
        self._budget_without_target = budget_without_target
        self.respond: Callable[[Dict[str, Any]], Dict[str, Any]] = self._fixed_response

    def _fixed_response(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        del kwargs
        return {"speech": self._speech, "llm_request_id": self._llm_request_id}

    def budget_for(self, mode: str, *, has_target: bool) -> int:
        del mode
        return self._budget_with_target if has_target else self._budget_without_target

    async def generate(self, **kwargs: Any) -> Dict[str, Any]:
        self.generate_calls.append(dict(kwargs))
        return self.respond(dict(kwargs))


class FakeGameToolProvider(BaseToolProvider):
    """带存档读数与只读查询/游戏公屏发送工具的通用游戏工具提供者。"""

    def __init__(self, game_name: str = "adventure", save_name: str = "星空营地") -> None:
        self._game = game_name
        self._save = GameSave(id="save_star", name=save_name)
        self.glance_calls: int = 0

    @property
    def name(self) -> str:
        return self._game

    def list_tools(self) -> Iterable[ToolSpec]:
        return [
            ToolSpec(
                name="glance",
                description="读取游戏现场速览（只读）",
                parameters_schema={"type": "object", "properties": {}},
                kind="sync",
                provider=self._game,
                visible_to=["streamer"],
            ),
            ToolSpec(
                name="get_work_log",
                description="读取游戏工作日志（只读）",
                parameters_schema={"type": "object", "properties": {}},
                kind="sync",
                provider=self._game,
                visible_to=["streamer"],
            ),
            ToolSpec(
                name="chat_send",
                description="向游戏公屏发字",
                parameters_schema={"type": "object", "properties": {"message": {"type": "string"}}},
                kind="sync",
                provider=self._game,
                visible_to=["streamer"],
            ),
        ]

    def current_save(self) -> GameSave:
        return self._save

    def guide_for(self, agent_name: str) -> str:
        if agent_name == "streamer":
            return f"{self._game}：支持只读查询。"
        return ""

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        if invocation.tool_name == f"{self._game}_glance":
            self.glance_calls += 1
            return ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=True,
                structured_content={"brief": "在营地门口"},
            )
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, structured_content={"ok": True})


class FakeSocialFactRepo:
    """只读游戏社交事实仓储替身。"""

    def __init__(self, facts: List[SocialFact]) -> None:
        self._facts = list(facts)

    async def list_active_facts(self, *, game: Optional[str] = None, save_id: Optional[str] = None) -> List[SocialFact]:
        result: List[SocialFact] = []
        for fact in self._facts:
            if game and fact.game != game:
                continue
            if save_id and fact.save_id and fact.save_id != save_id:
                continue
            result.append(fact)
        return result
