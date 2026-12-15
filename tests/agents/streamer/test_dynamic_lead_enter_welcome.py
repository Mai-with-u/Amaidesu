"""动态主从：游戏主控期的进房秒迎通道。

覆盖观众合批迎新、零 Planner 直通 Replyer、重复迎新取消保护、
观众身份核验与事实标注、危险压制与实地速览拼装。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

from src.agents.streamer.planner_render import Delegation
from src.agents.streamer.replyer import Replyer
from src.modules.agents.lead import (
    CommentaryRequest,
    LeadCoordinator,
)
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.llm.payload import Response
from src.modules.storage.models.game_players import GamePlayer
from src.modules.storage.models.rundown import GAME_OPENING_TALK_RUNDOWN
from src.modules.storage.repos.viewers import ViewerPresenceStats
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TaskRecords
from tests.agents.streamer.helpers import (
    FakeAutonomousGameAgent,
    FakeClock,
    FakeRoundExecutor,
    FakeRundownRepo,
    make_streamer_agent,
)
from tests.modules.llm.fakes import FakeLLMManager


async def test_game_lead_enter_welcome_batches_unwelcomed_viewers_via_replyer_without_planner(prompts: Any) -> None:
    """game_lead 下多位未欢迎观众进房经短合并窗直通 Replyer 合为一句欢迎，不受解说刷新计时饿死且精准核销。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []
    speech_emitted = asyncio.Event()

    async def _capture_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _capture_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    # 假 Replyer 记录入参：只点名“小明”和“小红”，故意漏掉“小蓝”以验证不会误标未点名者为已欢迎
    replyer_calls: List[Dict[str, Any]] = []

    class _RecordingReplyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replyer_calls.append(dict(kwargs))
            return {"speech": "欢迎小明和小红来直播间坐坐呀！", "llm_request_id": "req_welcome_1"}

    planner_stub = MagicMock()
    planner_stub.plan = AsyncMock(side_effect=AssertionError("游戏主控轻量进房欢迎绝不能唤醒重型 Planner"))
    planner_stub.workbench = MagicMock()
    planner_stub.workbench.reset = MagicMock()
    planner_stub.workbench.current_goals = MagicMock(return_value=[])
    planner_stub.reset_player_notes = MagicMock()

    wait_started = asyncio.Event()
    release_wait = asyncio.Event()
    wait_delays: List[int] = []

    async def _controlled_wait(delay_ms: int) -> None:
        wait_delays.append(delay_ms)
        wait_started.set()
        await release_wait.wait()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        prompt=prompts,
        planner=planner_stub,
        replyer=_RecordingReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=7_000,
        enter_welcome_wait=_controlled_wait,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=801, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 刚发生过实况解说刷新 last_speech_ms，也不得饿死独立进房欢迎通道
        agent.room_state.record_speech(clock())

        # 短合并窗内连续进入三位新观众
        for uid, uname in (("u1", "小明"), ("u2", "小红"), ("u3", "小蓝")):
            await bus.emit(
                CoreEvents.ROOM_MESSAGE_ENTER,
                RoomMessagePayload(
                    message_type="enter",
                    message_id=f"enter_{uid}",
                    content="",
                    user=RoomMessageUser(id=uid, name=uname),
                    timestamp_ms=clock(),
                ),
                source="test",
            )
        await bus.wait_until_drained()
        await asyncio.wait_for(wait_started.wait(), timeout=2.0)
        assert wait_delays == [7_000]

        # 放行短合并窗，三位观众合为一次轻量 Replyer 调用
        release_wait.set()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert planner_stub.plan.await_count == 0
        assert len(replyer_calls) == 1
        assert replyer_calls[0]["reply_to"] == ""
        assert list(replyer_calls[0]["keep_names"]) == ["小明", "小红", "小蓝"]
        assert "刚进直播间待欢迎的观众：小明、小红、小蓝" in replyer_calls[0]["state_facts"]
        assert "新观众" not in replyer_calls[0]["state_facts"]
        assert len(speech_events) == 1
        assert speech_events[0].text == "欢迎小明和小红来直播间坐坐呀！"

        # 精准核销：点出名字的小明、小红记入已欢迎表，未点出名字的小蓝不得误标已欢迎
        assert agent.room_state.is_welcomed(user_id="u1", user_name="小明") is True
        assert agent.room_state.is_welcomed(user_id="u2", user_name="小红") is True
        assert agent.room_state.is_welcomed(user_id="u3", user_name="小蓝") is False
        # spoken echo 标记来源为 enter_welcome
        assert game.spoken_echoes[-1][1] == "enter_welcome"

        # 取消保护：新进房排入等待窗后立刻下播，未跑完的欢迎任务必须被取消不再出声
        wait_started.clear()
        release_wait.clear()
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_u4",
                content="",
                user=RoomMessageUser(id="u4", name="小紫"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(wait_started.wait(), timeout=2.0)

        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=801, kind="live", ended_at_ms=clock(), duration_ms=60_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(replyer_calls) == 1
    finally:
        release_wait.set()
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 开播主控双竞态 + 流程单切段同步 + 消除 game_lead 冗余 proactive:rundown
# ---------------------------------------------------------------------------


async def test_enter_welcome_skips_duplicate_when_concurrent_round_welcomed_during_generation(prompts: Any) -> None:
    """enter_welcome 在 Replyer 生成飞行期间若并发轮次已欢迎同批观众，播报前须剥除重复欢迎避免双迎。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _capture(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    gen_started = asyncio.Event()
    release_gen = asyncio.Event()

    class _GatedWelcomeReplyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            del kwargs
            gen_started.set()
            await release_gen.wait()
            return {"speech": "欢迎小明进来坐呀！", "llm_request_id": "req_flight"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id},
        prompt=prompts,
        replyer=_GatedWelcomeReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=805, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_flight",
                content="",
                user=RoomMessageUser(id="u_xm", name="小明"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(gen_started.wait(), timeout=2.0)

        # 生成飞行期间并发路径已经欢迎过小明并核销已欢迎表
        agent.room_state.note_spoken("欢迎小明来直播间呀！")
        release_gen.set()
        if agent._enter_welcome_task is not None:
            await agent._enter_welcome_task
        await bus.wait_until_drained()

        # 飞行期间已被覆盖，不再重复播报第二句欢迎
        assert speech_events == []
    finally:
        release_gen.set()
        await agent.stop()
        await game.stop()


async def test_enter_welcome_with_real_replyer_never_renders_game_companion_and_preserves_names(
    prompts: Any,
) -> None:
    """轻量进房欢迎接入真实 Replyer 时，绝不渲染「提及的游戏同伴」，且初稿与缩句重试均必保观众昵称。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []
    speech_emitted = asyncio.Event()

    async def _capture(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _capture, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    # 首稿触发极端长文熔断（> max(65*2, 120) = 130）：纯确定性截断，零二次 LLM 呼叫，仍完整保留 ViewerA 与 ViewerB
    long_draft = (
        "欢迎ViewerA和ViewerB来到直播间一起玩呀！"
        "今天咱们在工坊旁边搭水车、齿轮箱和矿车轨道，刚刚还在研究怎么把传送带和漏斗全都接起来，顺便把仓库箱子里的铁矿、煤炭和红石全部分类整理干净呢！"
        "待会儿还要去东边河岸继续探索新矿洞看看有没有新发现，晚上再去北边山坡插满火把呀！"
    )
    assert len(long_draft) > 130
    llm_calls: List[Dict[str, Any]] = []
    responses = iter(
        [
            Response(success=True, content=long_draft, request_id="req_w_orig"),
        ]
    )

    class _InspectLLM(FakeLLMManager):
        async def generate(self, input: Any, **kwargs: Any) -> Response:
            llm_calls.append({"messages": input, **kwargs})
            return next(responses)

    real_replyer = Replyer(
        config={"bot_name": "麦麦", "speech_max_chars": 25},
        llm_service=_InspectLLM(),
        prompt_service=prompts,
    )
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "speech_max_chars": 25},
        prompt=prompts,
        replyer=real_replyer,
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=806, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        for uid, uname in (("u_a", "ViewerA"), ("u_b", "ViewerB")):
            await bus.emit(
                CoreEvents.ROOM_MESSAGE_ENTER,
                RoomMessagePayload(
                    message_type="enter",
                    message_id=f"enter_{uid}",
                    content="",
                    user=RoomMessageUser(id=uid, name=uname),
                    timestamp_ms=clock(),
                ),
                source="test",
            )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert len(llm_calls) == 1
        initial_prompt = llm_calls[0]["messages"][0]["content"]
        assert "提及的游戏同伴" not in initial_prompt
        assert "刚在游戏里找过她" not in initial_prompt
        assert "刚进直播间待欢迎的观众：ViewerA、ViewerB" in initial_prompt
        assert "待欢迎的新观众" not in initial_prompt and "每一位新观众" not in initial_prompt
        assert "ViewerA" in initial_prompt and "ViewerB" in initial_prompt
        assert len(speech_events) == 1
        assert speech_events[0].text == "欢迎ViewerA和ViewerB来到直播间一起玩呀！"
        assert "ViewerA" in speech_events[0].text and "ViewerB" in speech_events[0].text
    finally:
        await agent.stop()
        await game.stop()


async def test_enter_welcome_stays_neutral_for_unknown_and_annotates_verified_viewer_and_player_facts(
    prompts: Any,
) -> None:
    """轻量进房欢迎移除硬编码「新观众」假前提：未知观众保持中性，仅查到真实到访记录或玩家别名时才附注真实身份。"""
    clock = FakeClock()
    bus = EventBus()
    speech_emitted = asyncio.Event()

    async def _on_speech(_name: str, _payload: StreamerSpeechPayload, _src: str) -> None:
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    replyer_calls: List[Dict[str, Any]] = []

    class _RecordingReplyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replyer_calls.append(dict(kwargs))
            names = "、".join(kwargs.get("keep_names") or ())
            return {"speech": f"欢迎{names}来直播间坐坐呀！", "llm_request_id": f"req_ev_{len(replyer_calls)}"}

    class _FakeViewerRepo:
        def __init__(self, stats_by_id: Dict[str, ViewerPresenceStats]) -> None:
            self._stats = stats_by_id

        async def resolve_presence_stats(
            self, *, external_id: str = "", user_name: str = "", current_session_id: Optional[int] = None
        ) -> Optional[ViewerPresenceStats]:
            del user_name, current_session_id
            return self._stats.get(external_id)

    class _FakePlayerRepo:
        def __init__(self, players: List[GamePlayer]) -> None:
            self._players = players

        async def list_players(self, *, limit: int = 200) -> List[GamePlayer]:
            return self._players[:limit]

    class _FakePrivacyService:
        def __init__(self, forgotten_external_ids: set[str]) -> None:
            self._forgotten_external_ids = forgotten_external_ids

        async def is_player_forgotten(self, *, game: str, uuid: str) -> bool:
            del game, uuid
            return False

        async def is_external_id_forgotten(self, *, id_kind: str, external_id: str) -> bool:
            del id_kind
            return external_id in self._forgotten_external_ids

    viewer_repo = _FakeViewerRepo(
        {
            "u_old": ViewerPresenceStats(
                primary_viewer_id=10,
                cluster_viewer_ids=(10,),
                user_name="老友甲",
                earlier_sessions=4,
                prev_seen_ms=clock() - 86_400_000,
                forget_requested_at_ms=None,
                replied_count=2,
            ),
            "u_forget": ViewerPresenceStats(
                primary_viewer_id=11,
                cluster_viewer_ids=(11,),
                user_name="已忘乙",
                earlier_sessions=8,
                prev_seen_ms=clock() - 86_400_000,
                forget_requested_at_ms=clock() - 10_000,
                replied_count=6,
            ),
            # 申请遗忘的观众昵称与活跃游戏玩家同名：必须阻断跨表穿透，绝不附注游戏熟人身份
            "u_forget_same_name": ViewerPresenceStats(
                primary_viewer_id=12,
                cluster_viewer_ids=(12,),
                user_name="PlayerAlpha",
                earlier_sessions=5,
                prev_seen_ms=clock() - 86_400_000,
                forget_requested_at_ms=clock() - 20_000,
                replied_count=3,
            ),
        }
    )
    player_repo = _FakePlayerRepo(
        [
            GamePlayer(
                id=1,
                game="adventure",
                uuid="uuid-p1",
                name="PlayerAlpha",
                names=["PlayerAlpha"],
                aliases=["阿法"],
                first_seen_ms=100,
                last_seen_ms=200,
            ),
            GamePlayer(
                id=2,
                game="adventure",
                uuid="uuid-p2",
                name="ForgottenPlayer",
                names=["ForgottenPlayer"],
                aliases=["小忘"],
                first_seen_ms=100,
                last_seen_ms=300,
                forget_requested_at_ms=clock() - 5_000,
            ),
        ]
    )
    privacy_service = _FakePrivacyService({"u_forget_list_alias"})

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        prompt=prompts,
        replyer=_RecordingReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        viewer_repo=viewer_repo,
        game_player_repo=player_repo,
        privacy_service=privacy_service,
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=908, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 无历史记录的陌生观众 + 已申请遗忘的观众（含与游戏玩家同名与命中不记录名单者）-> 全程零身份附注、绝不跨表穿透
        for uid, uname in (
            ("u_unknown", "路人丙"),
            ("u_forget", "已忘乙"),
            ("u_forget_same_name", "PlayerAlpha"),
            ("u_forget_list_alias", "阿法"),
        ):
            await bus.emit(
                CoreEvents.ROOM_MESSAGE_ENTER,
                RoomMessagePayload(
                    message_type="enter",
                    message_id=f"enter_{uid}",
                    content="",
                    user=RoomMessageUser(id=uid, name=uname),
                    timestamp_ms=clock(),
                ),
                source="test",
            )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_neutral = replyer_calls[-1]["state_facts"]
        assert "刚进直播间待欢迎的观众：路人丙、已忘乙、PlayerAlpha、阿法" in facts_neutral
        assert "新观众" not in facts_neutral
        assert "已核实的观众身份事实" not in facts_neutral
        assert "游戏里的熟人" not in facts_neutral

        # 复位本批名字的已欢迎状态后再测未遗忘老观众与游戏玩家别名命中
        agent.room_state.reset_session()
        speech_emitted.clear()
        for uid, uname in (("u_old", "老友甲"), ("u_alias", "阿法"), ("u_fp", "小忘")):
            await bus.emit(
                CoreEvents.ROOM_MESSAGE_ENTER,
                RoomMessagePayload(
                    message_type="enter",
                    message_id=f"enter_{uid}",
                    content="",
                    user=RoomMessageUser(id=uid, name=uname),
                    timestamp_ms=clock(),
                ),
                source="test",
            )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_verified = replyer_calls[-1]["state_facts"]
        assert "新观众" not in facts_verified
        assert "老友甲：来过多次的老观众" in facts_verified
        assert "阿法：游戏里的熟人（账号 PlayerAlpha，常叫：阿法）" in facts_verified
        assert "ForgottenPlayer" not in facts_verified and "小忘：" not in facts_verified
    finally:
        await agent.stop()
        await game.stop()


async def test_enter_welcome_injects_zero_io_activity_fact_and_omits_stale_activity(prompts: Any) -> None:
    """轻量进房欢迎注入零 I/O 当前活动只读快照（优先在跑步骤，其次近期解说摘要），过期旧活动省略且给出防编造边界。"""
    clock = FakeClock()
    bus = EventBus()
    speech_emitted = asyncio.Event()

    async def _on_speech(_name: str, _payload: StreamerSpeechPayload, _src: str) -> None:
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    replyer_calls: List[Dict[str, Any]] = []

    class _RecordingReplyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replyer_calls.append(dict(kwargs))
            names = "、".join(kwargs.get("keep_names") or ())
            if names:
                return {"speech": f"欢迎{names}来直播间呀！", "llm_request_id": f"req_act_{len(replyer_calls)}"}
            return {"speech": "刚回到地面准备整理仓库啦！", "llm_request_id": f"req_comm_{len(replyer_calls)}"}

    task_records = TaskRecords()
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        prompt=prompts,
        replyer=_RecordingReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        task_records=task_records,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=909, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 场景 1：游戏主控在委派记录中有正在运行的步骤（含坐标与内部编号）-> 脱敏后写入当前游戏活动事实
        task_records.register(
            task_id="step_1",
            provider=game.name,
            tool="move",
            initiator=game.name,
            executor=game.name,
            source="provider",
            status="running",
            snapshot={"purpose": "前往 (-120, 64, 88) 整理仓库箱子 goal_id=12"},
        )
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_act_1",
                content="",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_step = replyer_calls[-1]["state_facts"]
        assert "当前游戏活动：前往那里整理仓库箱子" in facts_step
        assert "(-120, 64, 88)" not in facts_step and "goal_id" not in facts_step
        assert "未给出时只做欢迎不补充活动细节" in facts_step

        # 场景 2：在跑步骤结束，但刚收到一条近期实况解说 -> 回退到近期实况解说摘要
        task_records.update("step_1", "succeeded")
        clock.advance(5_000)
        ack = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="刚回到地面营地准备扩建温室",
                urgency="normal",
                timestamp_ms=clock(),
            ),
        )
        assert ack.accepted is True

        speech_emitted.clear()
        clock.advance(10_000)
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_act_2",
                content="",
                user=RoomMessageUser(id="viewer_b", name="观众乙"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_commentary = replyer_calls[-1]["state_facts"]
        assert "当前游戏活动：刚回到地面营地准备扩建温室" in facts_commentary

        # 场景 3：13 分钟后没有新的在跑步骤也没有新的近期活动 -> 省略过期旧活动，仅保留防编造边界
        speech_emitted.clear()
        clock.advance(13 * 60 * 1000)
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_act_3",
                content="",
                user=RoomMessageUser(id="viewer_c", name="观众丙"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_stale = replyer_calls[-1]["state_facts"]
        assert "当前游戏活动：" not in facts_stale
        assert "扩建温室" not in facts_stale
        assert "未给出时只做欢迎不补充活动细节" in facts_stale
    finally:
        await agent.stop()
        await game.stop()


async def test_enter_welcome_real_replyer_respects_registered_alias_without_prepending(prompts: Any) -> None:
    """进房欢迎端到端：真实 Replyer 喊出熟人已登记别名时不再句首硬拼原账号名，且正确核销已欢迎表。"""
    clock = FakeClock()
    bus = EventBus()
    speeches: List[str] = []
    speech_emitted = asyncio.Event()

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speeches.append(payload.text)
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    class _FakePlayerRepo:
        async def list_players(self, *, limit: int = 200) -> List[GamePlayer]:
            del limit
            return [
                GamePlayer(
                    id=1,
                    game=game.name,
                    uuid="uuid-alias-1",
                    name="AccountAlpha",
                    names=["AccountAlpha"],
                    aliases=["昵称甲"],
                    first_seen_ms=100,
                    last_seen_ms=200,
                )
            ]

    llm = FakeLLMManager(Response(success=True, content="昵称甲来啦，快坐下一起看！", request_id="req_alias_welcome"))
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        llm=llm,
        prompt=prompts,
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        game_player_repo=_FakePlayerRepo(),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=912, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_alias_1",
                content="",
                user=RoomMessageUser(id="u_alias_1", name=" AccountAlpha "),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert speeches == ["昵称甲来啦，快坐下一起看！"]
        assert "AccountAlpha" not in speeches[0]
        assert agent.room_state.is_welcomed(user_id="u_alias_1", user_name="AccountAlpha") is True
    finally:
        await agent.stop()
        await game.stop()


async def test_enter_welcome_prefers_live_glance_and_suppresses_activity_during_danger(prompts: Any) -> None:
    """P2-4 回归：进房欢迎优先用实时 glance（覆盖旧解说并剔除背包），近 30 秒受击/死亡或 glance 危急态切为极简纯打招呼。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []
    speech_emitted = asyncio.Event()

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    glance_state: Dict[str, Any] = {
        "brief": "你是测试角色。在下界的绯红森林。血量健康。手上拿着钻石镐。手上在探索下界堡垒。背包里有圆石、火把、烤牛排。",
        "body": {"dimension": "nether", "health": 18},
        "entities": [],
    }
    glance_calls = {"count": 0}

    class _FakeGlanceProvider(BaseToolProvider):
        name = "adventure"

        def list_tools(self) -> List[ToolSpec]:
            return [
                ToolSpec(
                    name="glance",
                    description="读取游戏实时现场",
                    provider="adventure",
                    visible_to=["streamer"],
                )
            ]

        async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
            glance_calls["count"] += 1
            return ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=True,
                content=str(glance_state.get("brief") or ""),
                structured_content=dict(glance_state),
            )

    registry = ToolRegistry()
    registry.register_provider(_FakeGlanceProvider())

    replyer_calls: List[Dict[str, Any]] = []

    class _RecordingReplyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replyer_calls.append(dict(kwargs))
            names = "、".join(kwargs.get("keep_names") or ())
            if names:
                return {"speech": f"欢迎{names}来直播间！", "llm_request_id": f"req_w_{len(replyer_calls)}"}
            return {"speech": "翻出钻石镐啦，正打算重新下界！", "llm_request_id": f"req_c_{len(replyer_calls)}"}

    task_records = TaskRecords()
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
            "reference_tools": ["adventure_glance"],
        },
        prompt=prompts,
        replyer=_RecordingReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        tool_registry=registry,
        task_records=task_records,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=921, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 1) 1 分钟前发过旧解说“正打算重新下界”，随后已进下界且 glance 为实时下界现场 + 在跑步骤 -> 必须用实时现场，绝不报旧计划
        await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="刚从箱子里翻出钻石镐，正打算重新下界",
                urgency="normal",
                timestamp_ms=clock(),
            ),
        )
        await bus.wait_until_drained()
        clock.advance(65_000)
        task_records.register(
            task_id="step_nether",
            provider=game.name,
            tool="explore",
            initiator=game.name,
            executor=game.name,
            source="provider",
            status="running",
            snapshot={"purpose": "沿廊桥收集烈焰棒"},
        )
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_live_1",
                content="",
                user=RoomMessageUser(id="v_live_1", name="观众甲"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_live = replyer_calls[-1]["state_facts"]
        assert "当前游戏活动：" in facts_live
        assert "在下界的绯红森林" in facts_live
        assert "沿廊桥收集烈焰棒" in facts_live
        assert "打算重新下界" not in facts_live
        assert "背包里有" not in facts_live
        assert "你是测试角色" not in facts_live

        # 2) 近 30 秒内高危受击 -> 直接短路切为极简纯打招呼，不再额外调用参考工具，不附带活动与流程单，情绪切为中性
        clock.advance(5_000)
        await bus.emit(
            CoreEvents.GAME_BODY_ATTACKED,
            BodyEventPayload(
                game=game.name,
                kind="attacked",
                summary="正在被骷髅射箭攻击（已命中 3 次）",
                attacker="skeleton",
                hits=3,
                resolved=False,
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()

        calls_before_danger_welcome = glance_calls["count"]
        clock.advance(10_000)  # 距受击 10 秒，仍在 30 秒危急窗内
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_danger_1",
                content="",
                user=RoomMessageUser(id="v_danger_1", name="观众乙"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        call_danger = replyer_calls[-1]
        assert glance_calls["count"] == calls_before_danger_welcome
        assert "当前游戏活动：" not in call_danger["state_facts"]
        assert "极简" in call_danger["state_facts"]
        assert call_danger["rundown"] is None
        assert call_danger["plan"].emotion.value == "neutral"

        # 3a) 超过 30 秒危急窗，结构化 glance 仅有 20 格外未锁定敌对怪，且 brief 含告示牌/计划岩浆词与宠物墓碑 -> 不误触危急态
        clock.advance(25_000)  # 距上次受击已 35 秒
        glance_state["brief"] = (
            "你是测试角色。在下界的绯红森林。血量健康。"
            "身边有僵尸在北边，是敌对的。小白掉进熔岩里死了，墓碑就在身边。"
            "附近告示牌写着：前方岩浆湖危险。远处有骷髅正盯着你。"
            "手上在去岩浆湖边修路。背包里有岩浆桶、圆石。"
        )
        glance_state["entities"] = [{"type": "zombie", "hostile": True, "distance": 20.0, "targeting_me": False}]
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_far_mob_safe",
                content="",
                user=RoomMessageUser(id="v_far_mob", name="观众丙甲"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert "当前游戏活动：" in replyer_calls[-1]["state_facts"]
        assert replyer_calls[-1]["plan"].emotion.value == "happy"

        # 3b) 近身敌对怪（distance <= 10）-> 触发危急态，切为极简纯打招呼
        clock.advance(2_000)
        glance_state["entities"] = [{"type": "blaze", "hostile": True, "distance": 6.0, "targeting_me": False}]
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_danger_2",
                content="",
                user=RoomMessageUser(id="v_danger_2", name="观众丙"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert "当前游戏活动：" not in replyer_calls[-1]["state_facts"]
        assert replyer_calls[-1]["rundown"] is None

        # 近处有怪还不能证明已经交战。核对回复器实际收到的事实和发言指引。
        welcome = replyer_calls[-1]
        context = welcome["state_facts"] + welcome["plan"].reply_guidance
        assert "观众丙" in context
        assert all(event not in context for event in ("受击", "战斗", "阵亡", "突发状况"))

        # 3c) 远端敌对怪但明确锁定角色（targeting_me=True）-> 同样触发危急态，切为极简纯打招呼
        clock.advance(2_000)
        glance_state["entities"] = [{"type": "skeleton", "hostile": True, "distance": 18.0, "targeting_me": True}]
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_danger_3",
                content="",
                user=RoomMessageUser(id="v_danger_3", name="观众丙乙"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert "当前游戏活动：" not in replyer_calls[-1]["state_facts"]
        assert replyer_calls[-1]["rundown"] is None

        # 4) 危险解除（glance 无敌对且距受击 > 30 秒）-> 恢复正常迎新并准确带出当前实时活动
        glance_state["brief"] = "你是测试角色。在下界的绯红森林。血量健康。手上拿着钻石镐。手上在探索下界堡垒。"
        glance_state["entities"] = []
        clock.advance(5_000)
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_safe_1",
                content="",
                user=RoomMessageUser(id="v_safe_1", name="观众丁"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert "当前游戏活动：" in replyer_calls[-1]["state_facts"]
        assert "在下界的绯红森林" in replyer_calls[-1]["state_facts"]
        assert replyer_calls[-1]["plan"].emotion.value == "happy"
    finally:
        await agent.stop()
        await game.stop()


async def test_enter_welcome_danger_boundaries_and_stale_summary_fallback(prompts: Any) -> None:
    """P2-4 边界回归：轻摔伤与主动寻死不触发危急窗、过期解说摘要正确落入在跑委派兜底、纯文本 brief 降级不误判。"""
    clock = FakeClock()
    bus = EventBus()
    speech_emitted = asyncio.Event()

    async def _on_speech(_name: str, _payload: StreamerSpeechPayload, _src: str) -> None:
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    # 场景前半段：不配 reference_tools 且无 TaskRecords 在跑步骤，验证轻摔伤/主动寻死与过期摘要落入在跑委派兜底
    replyer_calls: List[Dict[str, Any]] = []

    class _RecordingReplyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replyer_calls.append(dict(kwargs))
            names = "、".join(kwargs.get("keep_names") or ())
            if names:
                return {"speech": f"欢迎{names}！", "llm_request_id": f"req_wb_{len(replyer_calls)}"}
            return {"speech": "先收一下庄稼！", "llm_request_id": f"req_cb_{len(replyer_calls)}"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
        },
        prompt=prompts,
        replyer=_RecordingReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        task_records=TaskRecords(),
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=923, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 先记一条旧实况解说摘要，并在工作台挂一条仍在进行中的委派
        await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="准备去河边收小麦",
                urgency="normal",
                timestamp_ms=clock(),
            ),
        )
        await bus.wait_until_drained()
        agent._planner.workbench.delegations[game.name] = Delegation(
            agent=game.name,
            instruction="修整农场栅栏",
            task_id="deleg_fence_1",
            at_ms=clock(),
        )

        # 1) 轻摔伤（resolved=False、无攻击者、hits=0）不应触发 30 秒危急窗，同时推进 50 秒让旧摘要过期 -> 应落入活跃委派兜底
        clock.advance(45_000)
        await bus.emit(
            CoreEvents.GAME_BODY_ATTACKED,
            BodyEventPayload(
                game=game.name,
                kind="attacked",
                summary="从台阶上轻轻摔了一下",
                attacker="",
                hits=0,
                resolved=False,
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()

        clock.advance(5_000)  # 距旧摘要已 50 秒（超过 45 秒保鲜窗），距轻摔伤 5 秒
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_minor_fall",
                content="",
                user=RoomMessageUser(id="v_fall_1", name="观众戊"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_fall = replyer_calls[-1]["state_facts"]
        assert "当前游戏活动：" in facts_fall
        assert "修整农场栅栏" in facts_fall
        assert "准备去河边收小麦" not in facts_fall
        assert replyer_calls[-1]["plan"].emotion.value == "happy"

        # 2) 主动寻死回家（intentional=True）清空旧活动摘要，但不应写入 30 秒战斗危急窗
        await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="背包满了准备寻死回家",
                urgency="normal",
                round_id="r_intent_1",
                timestamp_ms=clock(),
            ),
        )
        await bus.wait_until_drained()
        clock.advance(2_000)
        await bus.emit(
            CoreEvents.GAME_BODY_DIED,
            BodyEventPayload(
                game=game.name,
                kind="died",
                summary="主动寻死回基地",
                intentional=True,
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()

        clock.advance(5_000)
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_intentional_death",
                content="",
                user=RoomMessageUser(id="v_intent_1", name="观众己"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts_intent = replyer_calls[-1]["state_facts"]
        assert "极简" not in facts_intent
        assert "准备寻死回家" not in facts_intent
        assert "修整农场栅栏" in facts_intent
        assert replyer_calls[-1]["plan"].emotion.value == "happy"
    finally:
        await agent.stop()

    # 场景后半段：无结构化 body/entities 的纯文本 brief 降级判定——清洗告示牌/计划/背包/远处/宠物墓碑不误报，自身真危险必拦截
    brief_only_state: Dict[str, Any] = {
        "brief": (
            "你是测试角色。在主世界的平原。血是满的。"
            "小白掉进熔岩里死了，墓碑就在身边。"
            "附近告示牌写着：前方岩浆湖。远处有骷髅正盯着你。"
            "手上在去岩浆湖挖黑曜石。背包里有岩浆桶。"
        )
    }

    class _BriefOnlyGlanceProvider(BaseToolProvider):
        name = "adventure"

        def list_tools(self) -> List[ToolSpec]:
            return [
                ToolSpec(
                    name="glance",
                    description="纯文本现场快照",
                    provider="adventure",
                    visible_to=["streamer"],
                )
            ]

        async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
            return ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=True,
                content=str(brief_only_state["brief"]),
                structured_content=dict(brief_only_state),
            )

    registry_brief = ToolRegistry()
    registry_brief.register_provider(_BriefOnlyGlanceProvider())
    lead_coord_2 = LeadCoordinator(manager, event_bus=bus, clock=clock)
    replyer_calls.clear()
    agent_brief = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
            "reference_tools": ["adventure_glance"],
        },
        prompt=prompts,
        replyer=_RecordingReplyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        tool_registry=registry_brief,
        task_records=TaskRecords(),
        lead_coordinator=lead_coord_2,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent_brief)
    await agent_brief.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=924, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent_brief.rundown_control("next", now_ms=clock())

        # 纯文本降级安全态：告示牌/计划/背包/远处/宠物墓碑不应误判危急
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_brief_safe",
                content="",
                user=RoomMessageUser(id="v_brief_1", name="观众庚"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert "当前游戏活动：" in replyer_calls[-1]["state_facts"]
        assert replyer_calls[-1]["plan"].emotion.value == "happy"

        # 纯文本降级真危急态：自身血快没了 -> 正确拦截切极简打招呼
        brief_only_state["brief"] = "你是测试角色。在下界的玄武岩三角洲。血快没了。身上着火了。"
        clock.advance(2_000)
        speech_emitted.clear()
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_brief_danger",
                content="",
                user=RoomMessageUser(id="v_brief_2", name="观众辛"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        assert "当前游戏活动：" not in replyer_calls[-1]["state_facts"]
        assert "极简" in replyer_calls[-1]["state_facts"]
        assert replyer_calls[-1]["rundown"] is None
    finally:
        await agent_brief.stop()
        await game.stop()


async def test_enter_welcome_places_active_step_before_long_glance_so_step_is_never_truncated(prompts: Any) -> None:
    """长 glance 现场与在跑步骤并存时，正在执行步骤须排在活动事实最前面，不被长度上限截掉。"""
    clock = FakeClock()
    bus = EventBus()
    speech_emitted = asyncio.Event()

    async def _on_speech(_name: str, _payload: StreamerSpeechPayload, _src: str) -> None:
        speech_emitted.set()

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    long_glance = (
        "在下界的绯红森林里沿着漫长岩浆海岸线一格一格往前试探寻找通往废弃堡垒桥梁的落脚点同时盯着附近猪灵与恶魂动向"
    )

    class _LongGlanceProvider(BaseToolProvider):
        name = "adventure"

        def list_tools(self) -> List[ToolSpec]:
            return [ToolSpec(name="glance", description="读取实时现场", provider="adventure", visible_to=["streamer"])]

        async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
            return ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=True,
                content=long_glance,
                structured_content={"brief": long_glance, "body": {"dimension": "nether", "health": 18}},
            )

    registry = ToolRegistry()
    registry.register_provider(_LongGlanceProvider())
    replyer_calls: List[Dict[str, Any]] = []

    class _Replyer:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode
            return 70 if has_target else 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replyer_calls.append(dict(kwargs))
            names = "、".join(kwargs.get("keep_names") or ())
            return {"speech": f"欢迎{names}来直播间！", "llm_request_id": f"req_{len(replyer_calls)}"}

    task_records = TaskRecords()
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "reference_tools": ["adventure_glance"]},
        prompt=prompts,
        replyer=_Replyer(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        tool_registry=registry,
        task_records=task_records,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        enter_welcome_debounce_ms=0,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=924, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        task_records.register(
            task_id="step_priority_1",
            provider=game.name,
            tool="build",
            initiator=game.name,
            executor=game.name,
            source="provider",
            status="running",
            snapshot={"purpose": "铺设过峡谷防滑石桥"},
        )
        await bus.emit(
            CoreEvents.ROOM_MESSAGE_ENTER,
            RoomMessagePayload(
                message_type="enter",
                message_id="enter_priority_1",
                content="",
                user=RoomMessageUser(id="v_prio_1", name="观众甲"),
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await asyncio.wait_for(speech_emitted.wait(), timeout=2.0)
        await bus.wait_until_drained()

        facts = replyer_calls[-1]["state_facts"]
        assert "当前游戏活动：正在铺设过峡谷防滑石桥；" in facts
    finally:
        await agent.stop()
        await game.stop()
        await bus.cleanup()
