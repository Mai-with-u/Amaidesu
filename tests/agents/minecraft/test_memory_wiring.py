"""MinecraftAgent 移出原文保留与查回、短期语义回捞与被动记忆线索接线测试（假时钟、零真实 sleep）。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, List

from src.agents.minecraft.config import MinecraftContextConfig
from src.modules.agents import AgentManager, LeadCoordinator, LeadHandoverContext
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.llm.embedding import EmbeddingSetup
from src.modules.llm.payload import Response
from src.modules.storage.database import SQLiteDatabase
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from tests.agents.minecraft._wiring_helpers import StreamerPlaceholder, settle
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    _call,
    _resp,
    _texts,
    _wait_until,
    history_messages,
    make_minecraft_agent,
    offline_config,
)
from tests.helpers import FakeClock
from tests.modules.llm.fakes import FakeEmbeddingServer


async def test_archive_retains_player_words_without_generation(
    chars_as_tokens: None,
) -> None:
    """消息退出操作历史后仍可按原文查到，不依赖摘要模型。"""
    del chars_as_tokens
    clock = FakeClock()
    emb_server = FakeEmbeddingServer()
    emb_client = emb_server.client(clock=clock.now_ms)
    server = FakeMaicraft()
    server.scene_view["summary"] = "前方有大片草地与小溪" + "草" * 2000

    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    step = {"n": 0}
    recalled: List[Dict[str, Any]] = []

    def script(messages: List[Dict[str, Any]]) -> Response:
        assert "[宿主整理请求]" not in str(messages[-1])
        step["n"] += 1
        joined = _texts(messages)
        if "记得给那只猫留条鱼干" not in joined:
            # 等游戏公屏先入历史再开始连续观察使消息退出当前历史
            return _resp("先等一下同伴开口")
        if "较早操作原文" in joined and step["n"] >= 14 and not recalled:
            recalled.append({"triggered": True})
            return _resp(
                "查找刚才的原话",
                calls=[_call("minecraft_context_recall", {"query": "留条鱼干"}, "r_sem_1")],
            )
        if any(msg.get("tool_call_id") == "r_sem_1" for msg in messages) or step["n"] > 20:
            return _resp("先休息一下")
        return _resp(calls=[_call("maicraft_observe", {"what": "scene"}, f"obs_{step['n']}")])

    cfg = offline_config(events_wait_ms=1000).model_copy(
        update={"context": MinecraftContextConfig(max_tokens=30_000, recent_turns=1)}
    )
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        config=cfg,
        embedding_setup=EmbeddingSetup(client=emb_client, note=""),
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="营地日常"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)
        # 在移出发生前送入一条含“小猫”的人类原话游戏公屏，确保它进入被移出区间
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="同伴甲",
                sender_distance=6.0,
                content="记得给那只猫留条鱼干",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: bool(recalled) and not agent.batch_active)

        assert "较早操作原文" in _texts(llm.seen[-1])
        assert "记得给那只猫留条鱼干" in _texts(llm.seen[-1])
        res = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_context_recall",
                arguments={"query": "留条鱼干"},
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        assert res.success is True
        body = res.structured_content
        assert body["ok"] is True
        assert "记得给那只猫留条鱼干" in body["related_dialogue"]
        assert any("记得给那只猫留条鱼干" in hit["snippet"] for hit in body["hits"])
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_landmark_arrival_attaches_passive_flash_at_tail_without_rewriting_fixed_prefix() -> None:
    """主控态刚走近记住地标时，经 LeadCoordinator.fetch_passive_cues 拉取被动线索并作为 [脑中闪过] 附在尾部。"""
    clock = FakeClock()
    server = FakeMaicraft()
    server.enter_world("save_landmark", "北境二周目")
    server.world_memory_view = {
        "places": [
            {
                "name": "北岸水车房",
                "position": {"dimension": "minecraft:overworld", "x": 100.0, "y": 64.0, "z": 0.0},
            }
        ],
        "regions": [],
        "records": [],
    }
    server.self_view["position"] = {"x": 0.0, "y": 64.0, "z": 0.0, "dimension": "minecraft:overworld"}

    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    cue_calls: List[Dict[str, Any]] = []

    async def _passive_provider(
        *,
        game: str,
        texts: Any = (),
        players: Any = (),
        situation: Any = None,
        arrived_places: Any = (),
        exclude_texts: Any = (),
        limit: int = 2,
    ) -> List[str]:
        cue_calls.append(
            {
                "game": game,
                "texts": texts,
                "players": players,
                "situation": situation,
                "arrived_places": arrived_places,
                "exclude_texts": exclude_texts,
                "limit": limit,
            }
        )
        if "北岸水车房" in arrived_places:
            return ["跨场线索：北岸水车房的主齿轮拆了会停机"]
        return []

    coord.set_passive_cue_provider(_passive_provider)

    turn = {"n": 0}

    def script(messages: List[Dict[str, Any]]) -> Response:
        turn["n"] += 1
        if turn["n"] == 1:
            # 第 1 步在远处先观测一次，之后移动到地标跟前再观测一次
            server.self_view["position"] = {"x": 92.0, "y": 64.0, "z": 0.0, "dimension": "minecraft:overworld"}
            return _resp("走近北岸水车房看看", calls=[_call("maicraft_observe", {"what": "self"}, "obs_near")])
        return _resp("已经记着主齿轮别乱拆啦")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        # 先经主播只读速览预热 remembered_places 缓存（距离 100 格，远离状态）
        glance_res = await registry.invoke(
            ToolInvocation(tool_name="minecraft_glance", arguments={}, source="streamer", invoking_agent="streamer")
        )
        assert glance_res.success is True

        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="巡检水车"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

        assert cue_calls
        assert cue_calls[-1]["arrived_places"] == ("北岸水车房",)
        # 第 2 步尾部出现 [脑中闪过]，且头部系统提示词与主控交接简报完全未被改写
        assert llm.seen[0][0] == llm.seen[1][0]
        assert llm.seen[0][1] == llm.seen[1][1]
        tail_content = str(history_messages(llm.seen[1])[-1].get("content") or "")
        assert "[脑中闪过]" in tail_content
        assert "北岸水车房的主齿轮拆了会停机" in tail_content
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_private_chat_never_sent_to_passive_cues_or_embedding_and_stays_private_after_trim(
    chars_as_tokens: None,
) -> None:
    """私聊正文绝不发往跨场被动检索与外部嵌入服务（保留 sender_id 走玩家线索），且含私聊的移出原文块标 private=True。"""
    del chars_as_tokens
    clock = FakeClock()
    emb_server = FakeEmbeddingServer()
    emb_client = emb_server.client(clock=clock.now_ms)
    server = FakeMaicraft()
    server.scene_view["summary"] = "前方有大片草地与小溪" + "草" * 2000

    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    cue_calls: List[Dict[str, Any]] = []

    async def _passive_provider(
        *,
        game: str,
        texts: Any = (),
        players: Any = (),
        situation: Any = None,
        arrived_places: Any = (),
        exclude_texts: Any = (),
        limit: int = 2,
    ) -> List[str]:
        cue_calls.append({"game": game, "texts": texts, "players": players, "arrived_places": arrived_places})
        return []

    coord.set_passive_cue_provider(_passive_provider)

    step = {"n": 0}
    folded = {"done": False}

    def script(messages: List[Dict[str, Any]]) -> Response:
        assert "[宿主整理请求]" not in str(messages[-1])
        step["n"] += 1
        joined = _texts(messages)
        if step["n"] <= 1 and "藏宝库密码在床下" not in joined:
            return _resp("先等一下同伴消息")
        if "较早操作原文" in joined or step["n"] > 18:
            folded["done"] = "较早操作原文" in joined
            return _resp("好了，暂停观察")
        return _resp(calls=[_call("maicraft_observe", {"what": "scene"}, f"obs_priv_{step['n']}")])

    cfg = offline_config(events_wait_ms=1000).model_copy(
        update={"context": MinecraftContextConfig(max_tokens=30_000, recent_turns=1)}
    )
    agent, _, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        config=cfg,
        embedding_setup=EmbeddingSetup(client=emb_client, note=""),
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="私聊防泄测试"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: not agent.batch_active)

        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="密友甲",
                sender_id="uuid-secret-friend",
                sender_online=True,
                private=True,
                content="藏宝库密码在床下",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: folded["done"] and not agent.batch_active)
        await settle(bus, turns=10)

        # 1) 被动线索回调收到玩家身份 (minecraft, uuid-secret-friend) 供玩家往来卡使用，但绝不携带私聊正文
        assert cue_calls
        assert any(("minecraft", "uuid-secret-friend") in call["players"] for call in cue_calls)
        assert all("藏宝库密码" not in " ".join(str(t) for t in call["texts"]) for call in cue_calls)

        # 2) 外部嵌入服务绝未收到私聊正文或含私聊的移出原文块文本
        all_embedded = " ".join(text for batch in emb_server.requests for text in batch)
        assert "藏宝库密码" not in all_embedded
        assert "刚才收到一条私下提醒" not in all_embedded

        # 3) query_short_term_memory 返回的游戏聊天命中均带 private=True
        fold_hits = await agent.query_short_term_memory("私下提醒 藏宝库密码", scope="this_stream", limit=6)
        assert fold_hits
        assert any(item["private"] and "藏宝库密码" in item["text"] for item in fold_hits)
        assert all(
            item["private"] is True for item in fold_hits if "藏宝库密码" in item["text"] or "私下提醒" in item["text"]
        )
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_passive_flash_returns_keyword_hit_under_slow_embedding() -> None:
    """慢嵌入（远超 passive_cue_timeout_ms）下，[脑中闪过] 走 wait_vector_ms=0 仍即时返回本场规矩关键词命中。"""
    clock = FakeClock()
    slow_gate = asyncio.Event()

    class _SlowEmbeddingClient:
        backing_off = False

        async def embed(self, texts: List[str]) -> List[List[float]]:
            # 模拟慢外部嵌入 API：挂起等待门闸，测试绝不放行也不会阻断关键词命中
            await slow_gate.wait()
            return [[1.0, 0.0] for _ in texts]

    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    added_rule = {"done": False}

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not added_rule["done"]:
            added_rule["done"] = True
            return _resp(
                "记下本场红石机关规矩",
                calls=[
                    _call(
                        "minecraft_rules",
                        {"action": "add", "rule": "仓库地下的红石机关拉杆绝对不能乱拉", "durable": False},
                        "c_rule_slow",
                    )
                ],
            )
        return _resp("明白，没动拉杆")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        embedding_setup=EmbeddingSetup(client=_SlowEmbeddingClient(), note=""),
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        passive_cue_timeout_ms=80,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="慢嵌入耐受测试"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: added_rule["done"] and not agent.batch_active)

        turns_before = len(llm.seen)
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="同伴乙",
                sender_distance=5.0,
                content="我去看看红石机关拉杆怎么回事",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: len(llm.seen) > turns_before and not agent.batch_active)

        tail_text = str(history_messages(llm.seen[-1])[-1].get("content") or "")
        assert "[脑中闪过]" in tail_text
        assert "[刚刚] [本场规矩] 仓库地下的红石机关拉杆绝对不能乱拉" in tail_text
    finally:
        slow_gate.set()
        await agent.stop()
        await bus.cleanup()


async def test_self_chat_synced_to_gate_and_short_term_memory_without_self_wakeup_and_stale_flash_blocked() -> None:
    """己方 maicraft:chat 确认后同步记入 chat_gate 与短期记忆且不自唤醒；97 分钟前旧话绝不闪回。"""
    clock = FakeClock(2_000_000)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    replied = {"done": False}

    def script(messages: List[Dict[str, Any]]) -> Response:
        joined = _texts(messages)
        if "给你羊肉" in joined and not replied["done"]:
            replied["done"] = True
            return _resp(
                "回同伴收下羊肉",
                calls=[
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "chat", "parameters": {"message": "羊肉收下啦"}}},
                        "c_self_chat",
                    )
                ],
            )
        return _resp("继续观察")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="游戏公屏记忆测试"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

        # 1) 97 分钟前玩家发过一条短闲聊“你要猪排吗”
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="PlayerA",
                sender_distance=5.0,
                content="你要猪排吗",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: len(llm.seen) == 2 and not agent.batch_active)

        # 2) 推进 97 分钟后，玩家说“给你羊肉”，模型用 chat 回复“羊肉收下啦”
        clock.tick(97 * 60_000)
        turns_before_mutton = len(llm.seen)
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="PlayerA",
                sender_distance=5.0,
                content="给你羊肉",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: replied["done"] and not agent.batch_active)
        turns_after_reply = len(llm.seen)

        # 排空总线后验证：己方发出的 GAME_SELF_CHATTED 被 _own_emitted_chats 过滤，绝不再次自唤醒
        await settle(bus)
        assert len(llm.seen) == turns_after_reply
        # 97 分钟前的“猪排”未在“给你羊肉”这轮尾部 [脑中闪过] 里闪回，也不再挂在任务状态 recent_human_lines 里
        mutton_tail = str(llm.seen[turns_before_mutton][-1].get("content") or "")
        assert "你要猪排吗" not in mutton_tail
        state_msgs = [
            str(m.get("content") or "")
            for m in llm.seen[turns_before_mutton]
            if str(m.get("content") or "").startswith("[当前任务状态]")
        ]
        assert all("你要猪排吗" not in msg for msg in state_msgs)

        # 3) 短期记忆已收录己方回复“你回过：羊肉收下啦”
        stm_hits = await agent.query_short_term_memory("羊肉收下啦")
        assert any("你回过：羊肉收下啦" in item["text"] for item in stm_hits)

        # 4) 推进 2 分钟后再发一条关于猪排的游戏公屏：97+2 分钟前的旧猪排依然绝不闪回；
        #    而如果切出续做，近期双向对话包含 [你回过·2分钟前] 羊肉收下啦
        clock.tick(2 * 60_000)
        turns_before_pork = len(llm.seen)
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="PlayerA",
                sender_distance=5.0,
                content="猪排还有吗",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: len(llm.seen) > turns_before_pork and not agent.batch_active)
        pork_tail = str(history_messages(llm.seen[-1])[-1].get("content") or "")
        assert "你要猪排吗" not in pork_tail
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_clock_domain_isolation_unix_payloads_decay_and_skill_wall_clock(db_path: Path) -> None:
    """单调时钟域与 wall-clock 严格分离：Unix epoch 事件不破坏短期衰减与近期游戏公屏窗，技能入库写 epoch 毫秒。"""
    mono_clock = FakeClock(1_000_000)
    wall_clock = FakeClock(1_795_000_000_000)
    db = SQLiteDatabase(db_path)
    await db.initialize()
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=mono_clock.now_ms)
    server = FakeMaicraft()
    server.enter_world("save-clock", "时钟域测试档")

    try:
        agent, llm, _ = await make_minecraft_agent(
            server,
            lambda _msgs: _resp("收到"),
            registry=registry,
            bus=bus,
            live=True,
            work_docs_repo=db.game_work_docs,
            lead_coordinator=coord,
            lead_idle_wakeup_s=0.0,
            chat_batch_window_ms=0,
            clock=lambda: mono_clock.now_ms() / 1000.0,
            wall_clock_ms=wall_clock.now_ms,
        )
        manager.register(agent)
        try:
            assert (
                await coord.request_game_lead(LeadHandoverContext(segment_title="时钟测试"), target="minecraft")
                == "minecraft"
            )
            await _wait_until(lambda: len(llm.seen) == 1 and not agent.batch_active)

            # 1) T=0 收到带真实 Unix epoch timestamp_ms 的玩家旧闲聊 + 外部替说游戏公屏事件
            await bus.emit(
                CoreEvents.GAME_CHAT_RECEIVED,
                GameChatPayload(
                    game="minecraft",
                    kind="player",
                    sender="PlayerA",
                    sender_distance=5.0,
                    content="你要猪排吗",
                    timestamp_ms=wall_clock.now_ms(),
                ),
                source="test",
            )
            await bus.emit(
                CoreEvents.GAME_SELF_CHATTED,
                GameSelfChattedPayload(
                    game="minecraft",
                    message="先去整理仓库啦",
                    timestamp_ms=wall_clock.now_ms(),
                ),
                source="external_streamer",
            )
            await bus.wait_until_drained()
            await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

            # 2) 外部 GAME_SELF_CHATTED 不得用 Unix epoch 毫秒把单调时钟下的近期游戏公屏窗整窗洗空
            mono_clock.tick(2 * 60_000)
            wall_clock.tick(2 * 60_000)
            stm_recent = await agent.query_short_term_memory("猪排")
            assert any("你要猪排吗" in item["text"] for item in stm_recent)
            # 切出后通过只读公开查询确认短期记忆随单调时钟正常推进，不是恒为 [刚刚]
            mono_clock.tick(10 * 60_000)
            wall_clock.tick(10 * 60_000)
            await bus.emit(
                CoreEvents.GAME_CHAT_RECEIVED,
                GameChatPayload(
                    game="minecraft",
                    kind="player",
                    sender="PlayerA",
                    sender_distance=5.0,
                    content="仓库整理好了吗",
                    timestamp_ms=wall_clock.now_ms(),
                ),
                source="test",
            )
            await bus.wait_until_drained()
            await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)
            flash_12m_tail = str(history_messages(llm.seen[-1])[-1].get("content") or "")
            assert "[12分钟前]" in flash_12m_tail
            assert "先去整理仓库啦" in flash_12m_tail

            # 3) 推进至 97 分钟后，旧闲聊“你要猪排吗”被单调时钟衰减彻底淘汰，不再闪回
            mono_clock.tick(85 * 60_000)
            wall_clock.tick(85 * 60_000)
            stm_after_97m = await agent.query_short_term_memory("PlayerA 猪排")
            assert all("你要猪排吗" not in item["text"] for item in stm_after_97m)

            # 4) 自建技能入库写的是 wall_clock_ms（Unix epoch 毫秒），而非单调时钟毫秒
            skill_res = await registry.invoke(
                ToolInvocation(
                    tool_name="minecraft_skill",
                    arguments={
                        "action": "upsert",
                        "name": "clock_verified_skill",
                        "scope": "world",
                        "trigger": "校验落库时间戳",
                        "content": "测试步骤",
                    },
                    source="minecraft-react",
                    invoking_agent="minecraft",
                )
            )
            assert skill_res.success is True
            persisted = await db.learned_skills.get_skill(
                game="minecraft",
                scope="world",
                save_id="save-clock",
                name="clock_verified_skill",
            )
            assert persisted is not None
            assert persisted.updated_at_ms == wall_clock.now_ms()
            assert persisted.updated_at_ms >= 1_795_000_000_000
        finally:
            await agent.stop()
    finally:
        await bus.cleanup()
        await db.close()


async def test_streamer_chat_send_does_not_double_record_when_player_chat_interleaves() -> None:
    """活跃委派任务期间主播直发 minecraft_chat_send 且中途穿插玩家游戏公屏时，GAME_SELF_CHATTED 不得二次写入重复 [你回过]。"""
    clock = FakeClock(5_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)
    server = FakeMaicraft()

    interleaved = {"fired": False}

    async def _interleave_player_chat(_event: str, _payload: GameSelfChattedPayload, _source: str) -> None:
        if interleaved["fired"]:
            return
        interleaved["fired"] = True
        # 在 _on_self_chatted 之前先写入一条玩家游戏公屏，打破单纯“相邻去重”的假设
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="PlayerB",
                sender_distance=4.0,
                content="晚上好",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )

    # 先于 agent.start() 订阅，确保穿插玩家游戏公屏发生在 _send_self_chat 之后、_on_self_chatted 之前
    bus.on(CoreEvents.GAME_SELF_CHATTED, _interleave_player_chat, GameSelfChattedPayload)

    started_goal = {"sent": False}

    def script(_msgs: List[Dict[str, Any]]) -> Response:
        if not started_goal["sent"]:
            started_goal["sent"] = True
            return _resp(
                "先去砍木头",
                calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "砍木头"}}, "c_g1")],
            )
        return _resp("继续等后台砍木头")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        # 委派一个后台长任务（非主控态且任务活跃：_task_run_state.finished=False），主播可通过 minecraft_chat_send 代发游戏公屏
        agent.receive_delegation(instruction="去营地西边砍一点木头", task_id="d-chat-send")
        await _wait_until(lambda: len(agent.tracked_goal_ids) == 1 and not agent.batch_active)

        send_res = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_chat_send",
                arguments={"text": "大家晚上好呀"},
                source="streamer",
                invoking_agent="streamer",
            )
        )
        assert send_res.success is True
        await bus.wait_until_drained()
        await _wait_until(lambda: not agent.batch_active)
        assert interleaved["fired"] is True

        # 短期记忆中只存在 1 条己方回复记录（未被 _on_self_chatted 二次写入）
        hits = await agent.query_short_term_memory("大家晚上好呀", limit=5)
        self_hits = [item for item in hits if "你回过：大家晚上好呀" in item["text"]]
        assert len(self_hits) == 1

        # 随后切入游戏主控态，核对 [继续原游戏任务] / 近期双向对话窗口中仅出现 1 次 [你回过]
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="复核双向游戏公屏"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(
            lambda: not agent.batch_active and any("复核双向游戏公屏" in _texts(seen) for seen in llm.seen)
        )
        lead_msgs = [str(m.get("content") or "") for m in llm.seen[-1] if "[你回过" in str(m.get("content") or "")]
        assert sum(msg.count("大家晚上好呀") for msg in lead_msgs) <= 1
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_inventory_only_change_triggers_tail_state_without_other_dirty_flags() -> None:
    """仅背包读数变化（承诺表与设施目录都干净）也独立触发尾部 [当前任务状态] 追加，不再依赖其他状态搭便车。"""
    clock = FakeClock(7_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    server = FakeMaicraft()
    server.enter_world("save_inventory_gate_1", "背包通道测试档")

    step = {"n": 0}

    def script(messages: List[Dict[str, Any]]) -> Response:
        step["n"] += 1
        if step["n"] == 1:
            # 第 2 步 observe(self) 发出前改背包：模拟这步推理期间吃掉了橡木原木换成了面包
            server.self_view["inventory"] = [{"item": "minecraft:bread", "count": 5}]
            return _resp("先清点身上物资", calls=[_call("maicraft_observe", {"what": "self"}, "c_inv_gate")])
        return _resp("身上是 5 个面包，继续任务")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="背包通道测试"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)

        # 开局资料带全量背包（橡木原木×6）并已对齐已展示读数；第 2 步请求（携带 observe(self) 回执）应
        # 因仅背包读数变化而追加尾部任务状态
        second_seen = llm.seen[1]
        state_msgs = [
            str(m.get("content") or "") for m in second_seen[1:] if "[当前任务状态]" in str(m.get("content") or "")
        ]
        assert state_msgs, "仅背包读数变化也要追加尾部 [当前任务状态]"
        latest_state = state_msgs[-1]
        assert '"inventory":{"minecraft:bread":5}' in latest_state
        # 本步承诺表与设施目录都没变化：尾部任务状态里不应带出其他键
        assert "commitment_ledger" not in latest_state
        assert "known_places" not in latest_state
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_commitment_ledger_injected_at_tail_only_omitted_when_empty_and_keeps_msg0_prefix() -> None:
    """权威承诺表仅挂在尾部任务状态，空时省略键，绝不修改 msg[0] 前缀，且透传视野与近期游戏公屏在线玩家 UUID。"""
    clock = FakeClock(6_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    server = FakeMaicraft()
    server.enter_world("save_commitments_1", "联机承诺测试档")
    server.scene_view["entities"] = [
        {
            "id": "e1",
            "type": "minecraft:player",
            "name": "PlayerA",
            "uuid": "uuid-player-a",
            "distance": 4.0,
        }
    ]

    fetch_calls: List[Dict[str, Any]] = []
    commitments_state: Dict[str, Any] = {"value": {}}

    async def _commitments_provider(
        *,
        game: str,
        save_id: str = "",
        player_uuids: Any = (),
        limit: int = 8,
    ) -> Dict[str, Any]:
        fetch_calls.append(
            {
                "game": game,
                "save_id": save_id,
                "player_uuids": tuple(player_uuids),
                "limit": limit,
            }
        )
        return dict(commitments_state["value"])

    coord.set_commitment_store(_commitments_provider)

    agent, llm, _ = await make_minecraft_agent(
        server,
        lambda _messages: _resp("明白，记着当前任务与承诺"),
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        # 1) 承诺表为空时开局：尾部完全不出现 commitment_ledger，零多余 token
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="承诺表测试"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        first_seen = llm.seen[0]
        msg0_before = dict(first_seen[0])
        assert "commitment_ledger" not in _texts(first_seen)
        assert "约#43" not in str(msg0_before.get("content") or "")
        assert fetch_calls
        assert fetch_calls[-1]["game"] == "minecraft"
        assert fetch_calls[-1]["save_id"] == "save_commitments_1"
        assert "uuid-player-a" in fetch_calls[-1]["player_uuids"]

        # 2) 承诺表变为非空且 PlayerB 在游戏公屏发言唤醒：尾部任务状态出现 commitment_ledger，同时携带视野 PlayerA 与游戏公屏 PlayerB UUID，msg[0] 纹丝不动
        commitments_state["value"] = {
            "open": [{"id": "约#43", "target": "PlayerA", "what": "补还 3 颗钻石"}],
            "closed_this_session": [],
        }
        turns_before = len(llm.seen)
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="PlayerB",
                sender_id="uuid-player-b",
                sender_online=True,
                sender_distance=5.0,
                content="钻石挖够了吗",
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: len(llm.seen) > turns_before and not agent.batch_active)

        second_seen = llm.seen[-1]
        assert second_seen[0] == msg0_before, "权威承诺表绝不能改写 msg[0] 系统提示词前缀"
        assert "约#43" not in str(second_seen[0].get("content") or "")
        joined = _texts(second_seen)
        assert "commitment_ledger" in joined
        assert "约#43" in joined
        assert "补还 3 颗钻石" in joined
        assert "closed_this_session" not in joined
        assert "uuid-player-a" in fetch_calls[-1]["player_uuids"]
        assert "uuid-player-b" in fetch_calls[-1]["player_uuids"]
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_game_lead_sees_and_invokes_streamer_memory_correct_and_receives_items_tossed_receipt() -> None:
    """游戏主控态可见并可调用 streamer_memory_correct，收到 items_tossed 时上下文给简明 [交付回执] 并刷新尾部承诺表。"""
    from src.modules.tools.models import ToolExecutionResult, ToolSpec
    from src.modules.tools.provider import BaseToolProvider

    clock = FakeClock(7_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    invocations: List[Dict[str, Any]] = []
    commitments_state: Dict[str, Any] = {
        "open": [{"id": "约#12", "target": "PlayerA", "what": "还 2 颗钻石"}],
        "closed_this_session": [],
    }

    class _FakeMemoryCorrectProvider(BaseToolProvider):
        @property
        def name(self) -> str:
            return "streamer"

        def list_tools(self) -> List[ToolSpec]:
            return [
                ToolSpec(
                    name="memory_correct",
                    provider="streamer",
                    description="更新本场记忆或承诺表",
                    parameters_schema={"type": "object", "properties": {}},
                    visible_to=["streamer", "minecraft"],
                )
            ]

        async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
            invocations.append(dict(invocation.arguments))
            commitments_state["open"] = []
            commitments_state["closed_this_session"] = [
                {"id": "约#12", "what": "还 2 颗钻石", "summary": "已当面扔还 2 颗钻石"}
            ]
            return ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=True,
                structured_content={"ok": True, "effect": "约#12 已了结"},
            )

    registry.register_provider(_FakeMemoryCorrectProvider())

    async def _commitments_provider(
        *,
        game: str,
        save_id: str = "",
        player_uuids: Any = (),
        limit: int = 8,
    ) -> Dict[str, Any]:
        del game, save_id, player_uuids, limit
        return dict(commitments_state)

    coord.set_commitment_store(_commitments_provider)

    server = FakeMaicraft()
    server.enter_world("save_toss_1", "交付回执测试档")

    corrected = {"done": False}
    seen_tools: List[List[str]] = []

    def script(messages: List[Dict[str, Any]]) -> Response:
        joined = _texts(messages)
        if "[交付回执]" in joined and not corrected["done"]:
            corrected["done"] = True
            match = re.search(r"\[交付回执\]\s*([^。]+)。", joined)
            assert match is not None
            receipt_quote = match.group(1)
            return _resp(
                "已当面扔出钻石，调用 streamer_memory_correct 结案",
                calls=[
                    _call(
                        "streamer_memory_correct",
                        {
                            "target": "约#12",
                            "verdict": "done",
                            "summary": "已当面扔还 2 颗钻石",
                            "evidence_kind": "game_receipt",
                            "evidence_quote": receipt_quote,
                        },
                        "c_mc_correct_1",
                    )
                ],
            )
        return _resp("收到，继续推进")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)

    # 包装 generate 以核验传给游戏侧模型的工具定义列表包含 streamer_memory_correct
    orig_generate = llm.generate

    async def _spy_generate(messages: Any, **kwargs: Any) -> Response:
        tools = kwargs.get("tools") or []
        seen_tools.append([str(t.get("name") or "") for t in tools if isinstance(t, dict)])
        return await orig_generate(messages, **kwargs)

    llm.generate = _spy_generate  # type: ignore[method-assign]
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="交付验证"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)
        assert any("streamer_memory_correct" in names for names in seen_tools)

        turns_before = len(llm.seen)
        # 模拟 Mod 发来带观察编号与括号坐标的真实 items_tossed 事实事件 -> GoalWatch -> MinecraftAgent._on_body_event
        server.body_event(
            "items_tossed",
            "朝 PlayerA（e4）扔出了 2 个 minecraft:diamond（12, 64, -8）",
            {
                "items_tossed": {
                    "to": "PlayerA",
                    "to_uuid": "uuid-player-a",
                    "at": {"x": 12, "y": 64, "z": -8, "dimension": "minecraft:overworld"},
                    "items": [{"id": "minecraft:diamond", "count": 2}],
                }
            },
        )
        await _wait_until(lambda: corrected["done"] and len(llm.seen) >= turns_before + 2 and not agent.batch_active)

        assert len(invocations) == 1
        assert invocations[0]["verdict"] == "done"
        # 游戏侧 [交付回执] 已按同源口径剥除观察编号与括号坐标，模型直接照抄即与落库消息一致
        assert invocations[0]["evidence_quote"] == "朝 PlayerA 扔出了 2 个 minecraft:diamond"
        # 调完 streamer_memory_correct 后，紧邻下一步尾部 [当前任务状态] 立即反映本场已了结
        latest = _texts(llm.seen[-1])
        assert "[交付回执] 朝 PlayerA 扔出了 2 个 minecraft:diamond。" in latest
        assert "（e4）" not in latest and "（12, 64, -8）" not in latest
        assert "closed_this_session" in latest
        assert "已当面扔还 2 颗钻石" in latest

        # 顺带验证 others_things_touched：stored 剥除括号坐标与落库同源，非 stored（如 took）保留原话不动
        turns_before_stored = len(llm.seen)
        server.body_event(
            "others_things_touched",
            "往 PlayerA 放的木桶（10, 64, 5）存进了 1 个 minecraft:diamond",
            {
                "others_things": {
                    "action": "stored",
                    "owner": "PlayerA",
                    "owner_uuid": "uuid-player-a",
                    "block": "minecraft:barrel",
                    "at": {"x": 10, "y": 64, "z": 5},
                    "items": [{"item": "minecraft:diamond", "count": 1}],
                }
            },
        )
        await _wait_until(lambda: len(llm.seen) > turns_before_stored and not agent.batch_active)
        stored_notice = str(history_messages(llm.seen[-1])[-1].get("content") or "")
        assert "[遭遇] 往 PlayerA 放的木桶存进了 1 个 minecraft:diamond。" in stored_notice
        assert "（10, 64, 5）" not in stored_notice

        turns_before_took = len(llm.seen)
        server.body_event(
            "others_things_touched",
            "从 PlayerA 放的箱子（20, 64, 8）拿了 1 个 minecraft:oak_planks",
            {
                "others_things": {
                    "action": "took",
                    "owner": "PlayerA",
                    "owner_uuid": "uuid-player-a",
                    "block": "minecraft:chest",
                    "at": {"x": 20, "y": 64, "z": 8},
                    "items": [{"item": "minecraft:oak_planks", "count": 1}],
                }
            },
        )
        await _wait_until(lambda: len(llm.seen) > turns_before_took and not agent.batch_active)
        took_notice = str(history_messages(llm.seen[-1])[-1].get("content") or "")
        assert "[遭遇] 从 PlayerA 放的箱子（20, 64, 8）拿了 1 个 minecraft:oak_planks。" in took_notice
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_known_places_tail_injection_steady_state_remember_refresh_and_world_switch_clear() -> None:
    """known_places 挂在尾部 [当前任务状态]，稳态零重发，msg[0] 全程零改写，remember 后刷新且换存档干净清空。"""
    clock = FakeClock(8_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    server = FakeMaicraft()
    server.enter_world("save_kp_1", "设施目录测试档")
    server.self_view["position"] = {"x": 0.0, "y": 64.0, "z": 0.0, "dimension": "minecraft:overworld"}
    server.world_memory_view = {
        "places": [
            {
                "name": "地狱门（主世界侧）",
                "kind": "place",
                "position": {"dimension": "minecraft:overworld", "x": 12, "y": 64, "z": -8},
                "distance": 14,
            },
            {
                "name": "建筑@12,64,-8",
                "kind": "building",
                "position": {"dimension": "minecraft:overworld", "x": 12, "y": 64, "z": -8},
            },
            {
                "name": "地狱门（下界侧）",
                "kind": "place",
                "position": {"dimension": "minecraft:the_nether", "x": 2, "y": 64, "z": -1},
            },
        ],
        "stations": [
            {
                "name": "自动冶炼站",
                "via": "smelting",
                "input": {"dimension": "minecraft:overworld", "x": 5, "y": 64, "z": 3},
                "output": {"dimension": "minecraft:overworld", "x": 7, "y": 64, "z": 3},
                "exclude": [],
            }
        ],
        "regions": [],
        "records": [],
    }

    step = {"n": 0}

    def script(messages: List[Dict[str, Any]]) -> Response:
        step["n"] += 1
        if step["n"] == 1:
            # 第 1 步仅只读观察，不改写设施，验证稳态第 2 步不重复发 known_places
            return _resp("看看周围情况", calls=[_call("maicraft_observe", {"what": "scene"}, "c_kp_obs")])
        if step["n"] == 2:
            # 第 2 步调用 remember 登记新地标并同步更新替身视图，验证第 3 步尾部自动刷新 known_places
            # 同一存档的设施发生变化，旧站仍在记忆里，但不应继续当作本地站推荐。
            server.world_memory_view["bases"] = [
                {"name": "山口", "status": "retired", "distance": 3000},
                {"name": "河湾", "status": "main", "distance": 2},
            ]
            server.world_memory_view["current_base"] = "河湾"
            server.world_memory_view["stations"][0]["base"] = "山口"
            server.world_memory_view["places"].append(
                {
                    "name": "东坡矿洞口",
                    "kind": "place",
                    "position": {"dimension": "minecraft:overworld", "x": 40, "y": 60, "z": 12},
                }
            )
            return _resp(
                "记下矿洞入口",
                calls=[
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "remember", "parameters": {"name": "东坡矿洞口"}}},
                        "c_kp_rem",
                    )
                ],
            )
        return _resp("收到，设施目录已对齐")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="营地盘点"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)

        # 1) msg[0] 系统提示词前缀全程纹丝不动
        msg0 = dict(llm.seen[0][0])
        assert all(seen[0] == msg0 for seen in llm.seen)
        assert "地狱门（主世界侧）" not in str(msg0.get("content") or "")

        # 2) 开局第 1 步尾部 [当前任务状态] 挂入紧凑 known_places，剥除匿名建筑与坐标
        step1_states = [
            str(m.get("content") or "") for m in llm.seen[0] if "[当前任务状态]" in str(m.get("content") or "")
        ]
        assert len(step1_states) == 1
        assert "known_places" in step1_states[0]
        assert "地狱门（主世界侧）" in step1_states[0]
        assert "自动冶炼站" in step1_states[0]
        assert "地狱门（下界侧）(the_nether)" in step1_states[0]
        assert "建筑@12,64,-8" not in step1_states[0]
        assert '"x"' not in step1_states[0]

        # 3) 第 2 步未变更设施：稳态零重发（[当前任务状态] 仍只有开局那 1 条）
        step2_states = [
            str(m.get("content") or "") for m in llm.seen[1] if "[当前任务状态]" in str(m.get("content") or "")
        ]
        assert len(step2_states) == 1

        # 4) 第 2 步 remember 成功后，第 3 步尾部自动刷新并带出新地标“东坡矿洞口”
        step3_states = [
            str(m.get("content") or "") for m in llm.seen[2] if "[当前任务状态]" in str(m.get("content") or "")
        ]
        assert len(step3_states) == 1  # 当前快照直接替换旧读数，不在历史叠加
        assert "河湾" in step3_states[-1] and "current_base" in step3_states[-1]
        assert "3000" in step3_states[-1] and "retired" in step3_states[-1]
        assert "自动冶炼站" not in step3_states[-1]
        assert "东坡矿洞口" in step3_states[-1]

        # 5) 切换到空设施新存档：旧存档设施目录被彻底清空，绝不串入新世界
        turns_before_switch = len(llm.seen)
        server.world_memory_view = {"places": [], "stations": [], "regions": [], "records": []}
        server.enter_world("save_kp_2", "空设施新存档")
        await _wait_until(lambda: len(llm.seen) > turns_before_switch and not agent.batch_active)

        after_switch_text = _texts(llm.seen[-1])
        assert llm.seen[-1][0] == msg0
        assert "地狱门（主世界侧）" not in after_switch_text
        assert "河湾" not in after_switch_text
        assert "东坡矿洞口" not in after_switch_text
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_opening_intent_triggers_passive_flash_with_exclude_texts_and_zero_bytes_on_miss(
    db_path: Path,
) -> None:
    """主控态开局按任务/环节意图触发 [脑中闪过] 并透传 exclude_texts 去重已有公共规矩；未命中时 0 字节不追加空块。"""
    clock = FakeClock(9_000_000)
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        # 先落两条真实游戏公屏证据行，再写入 2 条已核实公共规矩，进入开局 [当前存档公共规矩] 后须作为 exclude_texts 透传给被动检索去重
        old_sid = await db.sessions.insert_live_session(started_at_ms=clock.now_ms() - 3_600_000)
        await db.sessions.close_live_session(live_session_id=old_sid, ended_at_ms=clock.now_ms() - 1_800_000)
        with db.manager.transaction() as conn:
            gc_1 = int(
                conn.execute(
                    "INSERT INTO game_chat(live_session_id, game, direction, content, save_id, save_name, at_ms, message_id)"
                    " VALUES (?, 'minecraft', 'player', ?, 'save_intent_1', '意图测试档', ?, 'gc_intent_1')",
                    (old_sid, "营地公共熔炉烧完铁记得补煤", clock.now_ms() - 2_000_000),
                ).lastrowid
                or 0
            )
            gc_2 = int(
                conn.execute(
                    "INSERT INTO game_chat(live_session_id, game, direction, content, save_id, save_name, at_ms, message_id)"
                    " VALUES (?, 'minecraft', 'player', ?, 'save_intent_1', '意图测试档', ?, 'gc_intent_2')",
                    (old_sid, "河谷这边算公共区", clock.now_ms() - 1_900_000),
                ).lastrowid
                or 0
            )
        await db.social_facts.insert_fact(
            kind="sharing",
            text="营地公共熔炉烧完铁要归位煤炭",
            quote="营地公共熔炉烧完铁记得补煤",
            game="minecraft",
            save_id="save_intent_1",
            save_name="意图测试档",
            evidence_game_chat_id=gc_1,
            now_ms_value=clock.now_ms(),
        )
        await db.social_facts.insert_fact(
            kind="setting",
            text="出生点河谷为共享公共区",
            quote="河谷这边算公共区",
            game="minecraft",
            save_id="save_intent_1",
            save_name="意图测试档",
            evidence_game_chat_id=gc_2,
            now_ms_value=clock.now_ms(),
        )

        bus = EventBus(enable_stats=False)
        registry = ToolRegistry(event_bus=bus)
        manager = AgentManager(tool_registry=registry)
        manager.register(StreamerPlaceholder())
        coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

        cue_calls: List[Dict[str, Any]] = []
        cue_reply_mode = {"hit": True}

        async def _passive_provider(
            *,
            game: str,
            texts: Any = (),
            players: Any = (),
            situation: Any = None,
            arrived_places: Any = (),
            exclude_texts: Any = (),
            limit: int = 2,
        ) -> List[str]:
            cue_calls.append(
                {
                    "game": game,
                    "texts": tuple(texts),
                    "players": tuple(players),
                    "arrived_places": tuple(arrived_places),
                    "exclude_texts": tuple(exclude_texts),
                    "limit": limit,
                }
            )
            if cue_reply_mode["hit"] and any("下界门" in str(t) for t in texts):
                return ["记着的事：营地西边本来就有一座现成的下界门"]
            return []

        coord.set_passive_cue_provider(_passive_provider)

        server = FakeMaicraft()
        server.enter_world("save_intent_1", "意图测试档")

        agent, llm, _ = await make_minecraft_agent(
            server,
            lambda _msgs: _resp("明白，先核对现成下界门"),
            registry=registry,
            bus=bus,
            live=True,
            social_fact_repo=db.social_facts,
            lead_coordinator=coord,
            lead_idle_wakeup_s=0.0,
            chat_batch_window_ms=0,
            clock=lambda: clock.now_ms() / 1000.0,
        )
        manager.register(agent)
        try:
            # 1) 命中场景：开局按环节目标文本“凑钻石镐去砌下界门”触发 [脑中闪过] 且透传当前存档公共规矩作 exclude_texts
            assert (
                await coord.request_game_lead(
                    LeadHandoverContext(segment_title="下界探索", segment_goal="凑钻石镐去砌下界门"),
                    target="minecraft",
                )
                == "minecraft"
            )
            await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

            assert cue_calls
            first_call = cue_calls[0]
            assert any("凑钻石镐去砌下界门" in t for t in first_call["texts"])
            assert any("营地公共熔炉烧完铁要归位煤炭" in ex for ex in first_call["exclude_texts"])
            assert any("出生点河谷为共享公共区" in ex for ex in first_call["exclude_texts"])

            first_seen = llm.seen[0]
            msg0_snapshot = dict(first_seen[0])
            tail_text = str(history_messages(first_seen)[-1].get("content") or "")
            assert "[脑中闪过]" in tail_text
            assert "营地西边本来就有一座现成的下界门" in tail_text
            assert "营地西边本来就有一座现成的下界门" not in str(msg0_snapshot.get("content") or "")

            # 2) 游戏公屏触发同样透传 exclude_texts，避免重复闪出前 6 条已有规矩
            turns_before_chat = len(llm.seen)
            await bus.emit(
                CoreEvents.GAME_CHAT_RECEIVED,
                GameChatPayload(
                    game="minecraft",
                    kind="player",
                    sender="PlayerA",
                    sender_distance=4.0,
                    content="公共熔炉还能用吗",
                    timestamp_ms=clock.now_ms(),
                ),
                source="test",
            )
            await bus.wait_until_drained()
            await _wait_until(lambda: len(llm.seen) > turns_before_chat and not agent.batch_active)
            assert any("营地公共熔炉烧完铁要归位煤炭" in ex for ex in cue_calls[-1]["exclude_texts"])
            assert llm.seen[-1][0] == msg0_snapshot

            # 3) 未命中场景：退主控重开无命中任务，开局尾部 0 字节不追加任何空 [脑中闪过] 块
            cue_reply_mode["hit"] = False
            await coord.reclaim_streamer_lead(reason="reset_for_miss_case")
            turns_before_miss = len(llm.seen)
            assert (
                await coord.request_game_lead(
                    LeadHandoverContext(segment_title="日常整理", segment_goal="修整营地菜田"),
                    target="minecraft",
                )
                == "minecraft"
            )
            await _wait_until(lambda: len(llm.seen) > turns_before_miss and not agent.batch_active)
            miss_seen = llm.seen[-1]
            # 跳过 msg[0] 系统提示词本身，核对对话历史中未追加任何 [脑中闪过] 消息（未命中 0 字节）
            assert all("[脑中闪过]" not in str(m.get("content") or "") for m in miss_seen[1:])
        finally:
            await agent.stop()
            await bus.cleanup()
    finally:
        await db.close()


async def test_world_switch_cross_dimension_does_not_borrow_stale_dimension_and_refreshes_after_observe_self() -> None:
    """存档 A（the_nether）中途切到存档 B（overworld）：切档后不借用旧档维度，observe(self) 认出 overworld 后准确刷新 B 的 known_places。"""
    clock = FakeClock(10_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    server = FakeMaicraft()
    server.enter_world("save_dim_a", "存档A下界")
    server.self_view["position"] = {"x": 10.0, "y": 64.0, "z": 5.0, "dimension": "minecraft:the_nether"}
    server.world_memory_view = {
        "places": [
            {
                "name": "下界堡垒",
                "kind": "place",
                "position": {"dimension": "minecraft:the_nether", "x": 20, "y": 64, "z": 10},
            }
        ],
        "stations": [],
        "regions": [],
        "records": [],
    }

    observed_b = {"done": False}

    def script(messages: List[Dict[str, Any]]) -> Response:
        joined = _texts(messages)
        if "存档B主世界" in joined and not observed_b["done"]:
            observed_b["done"] = True
            return _resp(
                "切到新世界了，先 observe(self) 确认位置和维度",
                calls=[_call("maicraft_observe", {"what": "self"}, "c_obs_b")],
            )
        return _resp("明白，已核对当前维度设施目录")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert (
            await coord.request_game_lead(LeadHandoverContext(segment_title="跨档维度测试"), target="minecraft")
            == "minecraft"
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        msg0 = dict(llm.seen[0][0])
        assert "下界堡垒" in _texts(llm.seen[0])

        # 中途通过事件流从存档 A（the_nether）切换到存档 B（overworld）
        turns_before_switch = len(llm.seen)
        server.self_view["position"] = {"x": 0.0, "y": 64.0, "z": 0.0, "dimension": "minecraft:overworld"}
        server.world_memory_view = {
            "places": [
                {
                    "name": "主世界营地",
                    "kind": "place",
                    "position": {"dimension": "minecraft:overworld", "x": 12, "y": 64, "z": -6},
                },
                {
                    "name": "下界分站",
                    "kind": "place",
                    "position": {"dimension": "minecraft:the_nether", "x": 3, "y": 64, "z": 2},
                },
            ],
            "stations": [],
            "regions": [],
            "records": [],
        }
        server.enter_world("save_dim_b", "存档B主世界")
        await _wait_until(
            lambda: observed_b["done"] and len(llm.seen) >= turns_before_switch + 2 and not agent.batch_active
        )

        # 1) 切档后的首步（尚未 observe(self)）：绝不借用存档 A 的 the_nether 维度把“主世界营地”误归进 other_dimensions
        before_obs_seen = llm.seen[turns_before_switch]
        before_obs_text = _texts(before_obs_seen)
        assert "下界堡垒" not in before_obs_text
        assert "主世界营地(overworld)" not in before_obs_text

        # 2) observe(self) 认出 overworld 后的下一步：按 overworld 准确挂出存档 B 的 known_places
        after_obs_seen = llm.seen[turns_before_switch + 1]
        assert after_obs_seen[0] == msg0
        state_msgs = [
            str(m.get("content") or "") for m in after_obs_seen[1:] if "[当前任务状态]" in str(m.get("content") or "")
        ]
        assert state_msgs
        latest_state = state_msgs[-1]
        parsed_state = json.loads(latest_state.split("\n", 1)[1])
        assert parsed_state["known_places"] == {
            "places": ["主世界营地"],
            "other_dimensions": ["下界分站(the_nether)"],
        }
        assert "主世界营地(overworld)" not in latest_state
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_empty_handover_context_does_not_query_passive_cues_with_template_boilerplate() -> None:
    """交接简报的 segment_title / segment_goal / operator_notes 全为空时，不拿 [主控交接简报] 模板原文触发被动线索检索。"""
    clock = FakeClock(11_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)

    cue_calls: List[Dict[str, Any]] = []

    async def _passive_provider(
        *,
        game: str,
        texts: Any = (),
        players: Any = (),
        situation: Any = None,
        arrived_places: Any = (),
        exclude_texts: Any = (),
        limit: int = 2,
    ) -> List[str]:
        cue_calls.append({"game": game, "texts": tuple(texts)})
        return ["误命中模板的线索"]

    coord.set_passive_cue_provider(_passive_provider)

    server = FakeMaicraft()
    server.enter_world("save_empty_ctx", "空简报测试档")

    agent, llm, _ = await make_minecraft_agent(
        server,
        lambda _msgs: _resp("收到，先看看现场"),
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000.0,
    )
    manager.register(agent)
    try:
        assert await coord.request_game_lead(LeadHandoverContext(), target="minecraft") == "minecraft"
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        assert cue_calls == []
        assert all("[脑中闪过]" not in str(m.get("content") or "") for m in llm.seen[0][1:])
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_public_directions_survive_observation_history_and_short_followup(chars_as_tokens: None) -> None:
    """按接收次序投递玩家问答和大型观察，在原公屏消息退出操作历史后检查本次状态。"""
    clock = FakeClock(2_000_000)
    server = FakeMaicraft()
    server.scene_view["summary"] = "观测远处地形" + "草" * 2700
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(StreamerPlaceholder())
    coord = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)
    remaining = 0

    def script(messages: List[Dict[str, Any]]) -> Response:
        nonlocal remaining
        if remaining:
            remaining -= 1
            return _resp(calls=[_call("maicraft_observe", {"what": "scene"}, f"see-{remaining}")])
        return _resp("继续观察")

    config = offline_config().model_copy(update={"context": MinecraftContextConfig(max_tokens=40_000)})
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        registry=registry,
        bus=bus,
        live=True,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=0,
        clock=lambda: clock.now_ms() / 1000,
        config=config,
    )
    manager.register(agent)

    async def send(text: str) -> None:
        before = len(llm.seen)
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="minecraft",
                kind="player",
                sender="同伴",
                sender_distance=4.0,
                content=text,
                timestamp_ms=clock.now_ms(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        await _wait_until(lambda: len(llm.seen) > before and not agent.batch_active)

    try:
        assert (
            await coord.request_game_lead(
                LeadHandoverContext(segment_title="动力改造", memory_brief="昨日尚未找到动力源"), target="minecraft"
            )
            == "minecraft"
        )
        await _wait_until(lambda: bool(llm.seen) and not agent.batch_active)
        assert "昨日尚未找到动力源" in _texts(llm.seen[0])
        await send("从锅炉接动力")
        clock.tick(25_000)
        remaining = 22
        await send("-341 68 38 附近")
        clock.tick(1_800_000)
        await send("锅炉那边接过来了吗")
        clock.tick(12_000)
        await send("我来看看")
        latest = llm.seen[-1]
        assert "昨日尚未找到动力源" not in _texts(latest)
        assert "-341 68 38" not in _texts(history_messages(latest))
        assert "-341 68 38" in _texts(latest)
        assert "动力改造" in _texts(latest)
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_hot_restart_recovers_only_current_save_dialogue_without_speaking(store: SQLiteDatabase) -> None:
    sid = await store.sessions.insert_live_session(started_at_ms=1_000_000, kind="live")
    player = await store.game_players.meet_player(
        game="minecraft", uuid="other-a", name="同伴", live_session_id=sid, at_ms=1_001_000
    )
    for save, content, when in (
        ("home", "锅炉在北门", 1_100_000),
        ("away", "锅炉在海岛", 1_110_000),
        ("home", "锅炉在将来", 1_900_000),
    ):
        await store.game_players.add_game_chat(
            live_session_id=sid,
            game="minecraft",
            save_id=save,
            direction="player",
            player_id=player.id,
            content=content,
            at_ms=when,
        )
    await store.game_players.add_game_chat(
        live_session_id=sid,
        game="minecraft",
        save_id="home",
        direction="streamer",
        content="锅炉位置收到",
        at_ms=1_108_000,
    )
    server = FakeMaicraft()
    server.enter_world("home", "基地")
    bus = EventBus(enable_stats=False)
    clock = FakeClock(400_000)
    agent, llm, _ = await make_minecraft_agent(
        server,
        lambda msgs: _resp("等待"),
        bus=bus,
        live=False,
        game_player_repo=store.game_players,
        clock=lambda: clock.now_ms() / 1000,
        wall_clock_ms=lambda: 1_180_000,
    )
    try:
        await bus.emit(CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=sid, resumed=True), source="test")
        await bus.wait_until_drained()
        await _wait_until(lambda: agent._short_term_memory.entry_counts()["player_chat"] == 2)
        dialogue = agent._short_term_memory.dialogue_context("锅炉", now_ms=clock.now_ms())
        assert dialogue.index("锅炉在北门") < dialogue.index("锅炉位置收到")
        assert "海岛" not in dialogue and "将来" not in dialogue
        assert not llm.seen
        await bus.emit(CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=sid, resumed=True), source="test")
        await bus.wait_until_drained()
        assert agent._short_term_memory.dialogue_context("锅炉", now_ms=clock.now_ms()) == dialogue
    finally:
        await agent.stop()
        await bus.cleanup()
