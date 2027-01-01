"""Minecraft 游戏公屏门控单测：事实标签、2 秒合并窗、优先级截留、刷屏冷却、远处旁听与近期原话滚动窗。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

from src.agents.minecraft.chat_gate import MinecraftChatGate
from src.agents.minecraft.short_term_memory import SessionShortTermMemory
from src.modules.events.payloads.game_chat import GameChatMention, GameChatPayload
from tests.helpers import FakeClock


def _chat(
    sender: str,
    content: str,
    *,
    sender_id: str = "",
    private: bool = False,
    self_mention: bool = False,
    note: str = "",
    distance: Optional[float] = None,
    suppressed: int = 0,
) -> GameChatPayload:
    """构造测试用玩家游戏公屏载荷，直接透传正式的 ``sender_distance`` 可选字段。"""
    mentions = [GameChatMention(name="麦麦", type="self", id="")] if self_mention else []
    return GameChatPayload(
        game="minecraft",
        kind="player",
        sender=sender,
        sender_id=sender_id,
        sender_distance=distance,
        content=content,
        private=private,
        note=note,
        mentions=mentions,
        suppressed=suppressed,
    )


def test_fact_tags_format_private_mention_distance_nearby_fallback_far_and_note() -> None:
    """事实标签按私聊/点名/身边距离/降级身边/远处准确格式化，并完整保留未核验 note 说明。"""
    clock = FakeClock(10_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    r_private = gate.ingest(_chat("同伴甲", "箱子密码在屋后", private=True, note="来源未核验"))
    r_mention = gate.ingest(_chat("同伴乙", "麦麦来帮忙看下熔炉", self_mention=True))
    r_dist = gate.ingest(_chat("同伴丙", "这边缺圆石", distance=11.6))
    # 无 sender_distance 属性时优雅降级参考 nearby_players
    r_nearby_fallback = gate.ingest(_chat("同伴丁", "我刚放到你脚边了"), nearby_players={"同伴丁"})
    r_far = gate.ingest(_chat("远方路人", "主城今天真热闹", distance=80.0))

    assert r_private.formatted_line == "[游戏公屏·私聊] 同伴甲（来源未核验）：箱子密码在屋后"
    assert r_mention.formatted_line == "[游戏公屏·点名你] 同伴乙：麦麦来帮忙看下熔炉"
    assert r_dist.formatted_line == "[游戏公屏·身边12格] 同伴丙：这边缺圆石"
    assert r_nearby_fallback.formatted_line == "[游戏公屏·身边] 同伴丁：我刚放到你脚边了"
    assert r_far.formatted_line == "[游戏公屏·远处] 远方路人：主城今天真热闹"


def test_far_unmentioned_chat_goes_to_eavesdrop_and_never_wakes_while_partner_wakes_within_2min() -> None:
    """远处非点名游戏公屏仅进旁听滑窗绝不唤醒；近 2 分钟互动同伴可唤醒，超过 2 分钟后退回旁听。"""
    clock = FakeClock(50_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    res = gate.ingest(_chat("路人甲", "谁有附魔书", distance=100.0))
    assert res.accepted is True and res.routed_to == "eavesdrop" and res.should_schedule_flush is False
    assert gate.next_flush_delay_ms() is None

    clock.tick(10_000)
    assert gate.flush_due() is None, "纯远处非点名游戏公屏绝不触发主动唤醒"

    eavesdrop = gate.drain_eavesdrop()
    assert eavesdrop is not None
    assert eavesdrop.should_wake is False
    assert "[游戏公屏旁听]" in eavesdrop.text
    assert "[游戏公屏·远处] 路人甲：谁有附魔书" in eavesdrop.text
    assert gate.drain_eavesdrop() is None

    # 登记近期互动同伴：2 分钟内即便距离超过 24 格仍走唤醒合并窗
    gate.note_partner_interaction("同伴甲")
    clock.tick(60_000)
    partner_res = gate.ingest(_chat("同伴甲", "我把铁锭放进公共箱了", distance=40.0))
    assert partner_res.routed_to == "wake_window" and partner_res.should_schedule_flush is True
    assert gate.flush_due() is None
    clock.tick(2_000)
    batch = gate.flush_due()
    assert batch is not None and batch.should_wake is True
    assert "[游戏公屏合批]" in batch.text and "同伴甲：我把铁锭放进公共箱了" in batch.text

    # 跨过 2 分钟互动窗后，同一人远处非点名游戏公屏退回旁听滑窗
    clock.tick(130_000)
    expired_res = gate.ingest(_chat("同伴甲", "远处闲聊一句", distance=60.0))
    assert expired_res.routed_to == "eavesdrop"
    assert gate.flush_due(force=True) is None


def test_two_second_batch_window_caps_at_8_by_priority_and_collapses_repeats_and_bursts() -> None:
    """2 秒短合并窗单窗上限 8 条按优先级截留，同时折叠同人同内容与单人高频连发。"""
    clock = FakeClock(100_000)
    gate = MinecraftChatGate(clock=clock.now_ms, batch_window_ms=2_000, max_batch_items=8)

    # 先发一条身边消息打开 2 秒合并窗
    first = gate.ingest(_chat("身边1", "身边消息1", distance=8.0))
    assert first.should_schedule_flush is True and first.due_in_ms == 2_000

    # 同人同内容连发 3 次应折叠成 1 条带 ×3 计数
    gate.ingest(_chat("身边1", "身边消息1", distance=8.0))
    gate.ingest(_chat("身边1", "身边消息1", distance=8.0))

    # 再灌入不同优先级的 10 条消息：2 条私聊、2 条点名、3 条身边、3 条远处抽样
    gate.ingest(_chat("远处1", "远处闲聊1", distance=90.0))
    gate.ingest(_chat("远处2", "远处闲聊2", distance=95.0))
    gate.ingest(_chat("远处3", "远处闲聊3", distance=99.0))
    gate.ingest(_chat("身边2", "身边消息2", distance=10.0))
    gate.ingest(_chat("身边3", "身边消息3", distance=12.0))
    gate.ingest(_chat("身边4", "身边消息4", distance=14.0))
    gate.ingest(_chat("点名1", "麦麦看这边1", self_mention=True))
    gate.ingest(_chat("点名2", "麦麦看这边2", self_mention=True))
    gate.ingest(_chat("私聊1", "悄悄话1", private=True))
    gate.ingest(_chat("私聊2", "悄悄话2", private=True))

    # 未满 2 秒不到窗
    clock.tick(1_999)
    assert gate.flush_due() is None
    assert gate.next_flush_delay_ms() == 1

    # 满 2 秒到窗：总计 11 条去重后候选截留至 8 条，保留 2 私聊 + 2 点名 + 4 身边，3 条远处被省略
    clock.tick(1)
    batch = gate.flush_due()
    assert batch is not None and batch.should_wake is True
    assert batch.count == 8 and batch.dropped_count == 3
    assert batch.has_private is True and batch.has_self_mention is True
    assert any("连发 ×3" in line for line in batch.lines)
    assert all("远处闲聊" not in line for line in batch.lines)
    assert "另有 3 条低优先级消息已省略" in batch.text

    # 单人单窗高频发 5 条不同内容时，只占 3 条名额并折叠另发 2 条计数
    clock.tick(20_000)
    for idx in range(5):
        gate.ingest(_chat("刷屏侠", f"第 {idx} 句不同刷屏", self_mention=True))
    clock.tick(2_000)
    burst_batch = gate.flush_due()
    assert burst_batch is not None and burst_batch.count == 3
    assert any("同人另发 2 条已折叠" in line for line in burst_batch.lines)


def test_sustained_spam_enables_6s_wake_cooldown_and_recovers_after_quiet_period() -> None:
    """持续刷屏时启用 6000ms 最小唤醒冷却，静默超过两倍冷却期后恢复 2000ms 正常短窗。"""
    clock = FakeClock(200_000)
    gate = MinecraftChatGate(clock=clock.now_ms, batch_window_ms=2_000, wake_cooldown_ms=6_000, spam_burst_threshold=3)

    # 连续触发 3 次常规 2 秒唤醒进入持续刷屏保护态
    for round_idx in range(3):
        res = gate.ingest(_chat("同伴甲", f"连续喊话 {round_idx}", self_mention=True))
        assert res.due_in_ms == 2_000
        clock.tick(2_000)
        assert gate.flush_due() is not None
        clock.tick(500)

    assert gate.in_spam_cooldown is True
    # 冷却期内立刻再来新喊话：距上次唤醒已过 500ms，还需再等 5500ms 才满 6000ms 冷却
    throttled = gate.ingest(_chat("同伴甲", "刷屏期间又喊了一句", self_mention=True))
    assert throttled.due_in_ms == 5_500

    clock.tick(2_000)
    assert gate.flush_due() is None, "刷屏冷却期内不到 6000ms 不得提前唤醒"

    clock.tick(3_500)
    cooled_batch = gate.flush_due()
    assert cooled_batch is not None and cooled_batch.should_wake is True

    # 静默超过两倍冷却期（12000ms）后，恢复正常 2000ms 短窗
    clock.tick(13_000)
    assert gate.in_spam_cooldown is False
    recovered = gate.ingest(_chat("同伴甲", "平静后的正常喊话", self_mention=True))
    assert recovered.due_in_ms == 2_000


def test_recent_human_lines_rolling_window_keeps_8_chats_and_4_suggestions() -> None:
    """近期人类原话滚动窗最多保留最近 8 条游戏公屏与 4 条补充原话，并可格式化与导出纯文本用于去重。"""
    clock = FakeClock(300_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    for idx in range(10):
        gate.ingest(_chat("同伴甲", f"游戏公屏第 {idx} 句", distance=5.0))
    for idx in range(6):
        gate.record_streamer_suggestion(f"补充第 {idx} 条")
    # 相邻重复建议不重复占位
    gate.record_streamer_suggestion("补充第 5 条")

    assert len(gate.recent_player_chats()) == 8
    assert all("游戏公屏第 0 句" not in line and "游戏公屏第 1 句" not in line for line in gate.recent_player_chats())
    assert gate.recent_streamer_suggestions() == (
        "补充第 2 条",
        "补充第 3 条",
        "补充第 4 条",
        "补充第 5 条",
    )

    rendered = gate.format_recent_human_lines()
    assert "[近期人类原话]" in rendered
    assert "近期补充：" in rendered and "近期玩家游戏公屏：" in rendered
    assert "补充第 5 条" in rendered and "游戏公屏第 9 句" in rendered

    dedup_texts = gate.recent_human_texts()
    assert "游戏公屏第 9 句" in dedup_texts and "补充第 5 条" in dedup_texts


def test_recent_suggestions_render_with_source_identity_labels() -> None:
    """补充原话按记录时的来源标注身份：运营递话标运营交代，直播间建议标直播间建议，未知来源中性呈现。"""
    clock = FakeClock(400_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    gate.record_streamer_suggestion("别往这里跑了，你困在死循环里了", source="operator")
    gate.record_streamer_suggestion("去东边河谷看看地形", source="streamer")
    gate.record_streamer_suggestion("随手记的一条补充", source="")
    gate.record_streamer_suggestion("修好桥再过河", source="未知渠道")

    rendered = gate.format_recent_human_lines()
    # 渲染带相对年龄（刚记录=刚刚），模型据此刻分辨刚交代与早已办完的旧话
    assert "- [运营交代·刚刚] 别往这里跑了，你困在死循环里了" in rendered
    assert "- [直播间建议·刚刚] 去东边河谷看看地形" in rendered
    assert "- 随手记的一条补充（刚刚）" in rendered
    assert "- 修好桥再过河（刚刚）" in rendered
    # 旧标题不再冒充主播口吻
    assert "主播建议" not in rendered

    # 去重导出仍返回纯文本原文，不带来源标注
    assert gate.recent_human_texts() == (
        "别往这里跑了，你困在死循环里了",
        "去东边河谷看看地形",
        "随手记的一条补充",
        "修好桥再过河",
    )


def test_expired_non_operator_suggestions_leave_context_while_operator_todo_remains() -> None:
    """过期的主播/未知来源补充不再注入；带待办编号的运营交代保留到办结，避免旧话长期占上下文。"""
    clock = FakeClock(500_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    gate.record_streamer_suggestion("旧的直播间建议", source="streamer")
    gate.record_streamer_suggestion("运营交代要办的事", source="operator")
    clock.tick(600_001)
    rendered = gate.format_recent_human_lines()
    assert "旧的直播间建议" not in rendered
    assert "运营交代要办的事" in rendered
    assert gate.recent_streamer_suggestions() == ("运营交代要办的事",)


def test_legacy_payload_without_sender_distance_attribute_falls_back_to_nearby_players() -> None:
    """兼容旧载荷对象（完全没有 sender_distance 属性）：优雅降级参考 nearby_players。"""
    clock = FakeClock(310_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    legacy_payload: Any = SimpleNamespace(
        kind="player",
        sender="旧版同伴",
        content="我就在你身后",
        private=False,
        note="",
        mentions=[],
        suppressed=0,
    )

    res = gate.ingest(legacy_payload, nearby_players={"旧版同伴"})
    assert res.accepted is True and res.routed_to == "wake_window"
    assert res.formatted_line == "[游戏公屏·身边] 旧版同伴：我就在你身后"


def test_clear_pending_windows_drops_stale_batches_and_eavesdrop_while_keeping_recent_lines() -> None:
    """切出/重进主控态调 clear_pending_windows：清空待发窗、旁听窗与冷却，但保留近期人话与互动同伴。"""
    clock = FakeClock(320_000)
    gate = MinecraftChatGate(clock=clock.now_ms, spam_burst_threshold=1, wake_cooldown_ms=6_000)
    gate.note_partner_interaction("同伴甲")
    gate.record_streamer_suggestion("先修桥再过河")
    gate.ingest(_chat("路人远", "远处闲聊", distance=90.0))
    gate.ingest(_chat("同伴甲", "立刻看这边", self_mention=True))
    clock.tick(2_000)
    assert gate.flush_due() is not None
    assert gate.in_spam_cooldown is True

    # 再塞一条待发唤醒消息与一条旁听消息，随后切主控清空待发窗
    gate.ingest(_chat("同伴甲", "滞留的旧消息", self_mention=True))
    assert gate.next_flush_delay_ms() is not None
    gate.clear_pending_windows()

    assert gate.next_flush_delay_ms() is None
    assert gate.flush_due(force=True) is None
    assert gate.drain_eavesdrop() is None
    assert gate.in_spam_cooldown is False
    # 近期人话滚动窗与近期互动同伴保留完好
    assert gate.is_recent_partner("同伴甲") is True
    assert gate.recent_streamer_suggestions() == ("先修桥再过河",)
    assert any("滞留的旧消息" in line for line in gate.recent_player_chats())
    # 清窗后再来远处非点名消息走旁听滑窗，不会被旧过期窗误唤醒
    after_far = gate.ingest(_chat("路人甲", "新环节的远处闲聊", distance=80.0))
    assert after_far.routed_to == "eavesdrop"


def test_high_priority_private_or_mention_is_never_dropped_or_mislabeled_after_3_public_bursts() -> None:
    """单人 2 秒内连发 3 条公开消息后再发私聊或点名：保留高优原文、绝不误改公开条目标签、仅淘汰低优公开条。"""
    clock = FakeClock(350_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    # 先发 3 条普通身边游戏公屏
    for idx in range(3):
        gate.ingest(_chat("同伴甲", f"公开消息{idx}", distance=6.0))
    # 第 4 条发高优私聊：不得丢弃原文，也不得把"公开消息2"误改标为 [游戏公屏·私聊]
    gate.ingest(_chat("同伴甲", "私下告诉你密室在树下", private=True))
    clock.tick(2_000)
    batch = gate.flush_due()
    assert batch is not None and batch.has_private is True
    assert batch.count == 3
    assert any("[游戏公屏·私聊] 同伴甲：私下告诉你密室在树下" in line for line in batch.lines)
    assert all(not ("[游戏公屏·私聊]" in line and "公开消息" in line) for line in batch.lines)
    assert any("同人另发 1 条已折叠" in line for line in batch.lines)

    # 同人同内容先公开后私聊：绝不混并成一条把公开话改成私聊
    clock.tick(20_000)
    gate.ingest(_chat("同伴乙", "去东边", distance=5.0))
    gate.ingest(_chat("同伴乙", "去东边", private=True))
    clock.tick(2_000)
    mixed = gate.flush_due()
    assert mixed is not None and mixed.count == 2
    assert any("[游戏公屏·身边5格] 同伴乙：去东边" == line for line in mixed.lines)
    assert any("[游戏公屏·私聊] 同伴乙：去东边" == line for line in mixed.lines)


async def test_recent_human_texts_dedups_short_chat_with_unverified_note_in_short_term_memory() -> None:
    """带 note 且短正文（<6 字）的近期游戏公屏在 recent_human_texts 中带发言人原形，能精准与短期记忆去重。"""
    clock = FakeClock(400_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    memory = SessionShortTermMemory(clock=clock.now_ms)

    payload = _chat("同伴甲", "别碰", note="来源未核验", distance=5.0)
    gate.ingest(payload)
    memory.record_player_chat("同伴甲", "别碰")

    assert "同伴甲：别碰" in gate.recent_human_texts()
    hits = await memory.search_entries("别碰", exclude_texts=set(gate.recent_human_texts()), wait_vector_ms=0)
    assert hits == []


def test_recent_chats_render_bidirectional_dialogue_with_relative_age_and_expire_by_ttl() -> None:
    """近期游戏公屏记录玩家与己方双向对话对并附带相对时间，超过 TTL（默认 10 分钟）自动过期淘汰。"""
    clock = FakeClock(1_000_000)
    gate = MinecraftChatGate(clock=clock.now_ms, recent_chat_ttl_ms=600_000)

    # 玩家送羊肉 -> 10 秒后己方回话
    gate.ingest(_chat("PlayerA", "给你羊肉", distance=5.0))
    clock.tick(10_000)
    gate.record_self_chat("羊肉收下啦")
    # 相同己方回复紧邻不重复占两条
    gate.record_self_chat("羊肉收下啦")

    # 3 分钟后渲染：双向对话均带相对时间，且保留原事实标签
    clock.tick(180_000)
    rendered = gate.format_recent_human_lines()
    assert "[游戏公屏·身边5格·3分钟前] PlayerA：给你羊肉" in rendered
    assert "[你回过·3分钟前] 羊肉收下啦" in rendered
    assert "你回过：羊肉收下啦" in gate.recent_human_texts()
    assert len(gate.recent_chat_dialogues()) == 2
    assert len(gate.recent_player_chats()) == 1

    # 推进至总计 25 分钟（超过 10 分钟 TTL）：陈旧双向对话彻底淘汰，不再挂在任务状态里
    clock.tick(22 * 60_000)
    assert gate.recent_chat_dialogues() == ()
    assert gate.recent_player_chats() == ()
    assert gate.format_recent_human_lines() == ""
    assert "羊肉收下啦" not in gate.recent_human_texts()

    # 再来新对话正常记入且只含新对话
    gate.ingest(_chat("PlayerA", "现在去下矿吗", distance=4.0))
    fresh_rendered = gate.format_recent_human_lines()
    assert "[游戏公屏·身边4格·刚刚] PlayerA：现在去下矿吗" in fresh_rendered
    assert "给你羊肉" not in fresh_rendered


def test_chat_gate_formats_sender_with_aliases_and_merges_note_cleanly() -> None:
    """游戏公屏门控接通别名索引：UUID 优先、唯一名回落、附 note 合并单对括号、无别名平滑退回原名。"""
    clock = FakeClock(1_200_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    by_uuid = {"uuid-alpha": ("阿甲",)}
    by_name = {"playeralpha": ("阿甲",), "playerbeta": ("阿乙",)}

    # 1) UUID 命中：合批行与近期对话均带常用称呼，recent_human_texts 仍保留原始账号名形态供短期记忆去重
    res_near = gate.ingest(
        _chat("PlayerAlpha", "仓库木板够了", sender_id="UUID-ALPHA", distance=6.0),
        aliases_by_uuid=by_uuid,
        aliases_by_name=by_name,
    )
    assert res_near.formatted_line == "[游戏公屏·身边6格] PlayerAlpha（常叫：阿甲）：仓库木板够了"
    assert "PlayerAlpha：仓库木板够了" in gate.recent_human_texts()
    assert "PlayerAlpha（常叫：阿甲）：仓库木板够了" in gate.format_recent_human_lines()

    # 2) 带未核验 note 且命中别名：与归属层同源，合并到同一对中文括号内避免双括号
    res_note = gate.ingest(
        _chat("PlayerBeta", "密码在桥洞下", private=True, note="来源未核验"),
        aliases_by_uuid=by_uuid,
        aliases_by_name=by_name,
    )
    assert res_note.formatted_line == "[游戏公屏·私聊] PlayerBeta（常叫：阿乙；来源未核验）：密码在桥洞下"

    # 3) 未登记别名或未传索引：平滑退回原名
    res_plain = gate.ingest(
        _chat("PlayerPlain", "我先去砍树", distance=5.0),
        aliases_by_uuid=by_uuid,
        aliases_by_name=by_name,
    )
    assert res_plain.formatted_line == "[游戏公屏·身边5格] PlayerPlain：我先去砍树"

    clock.tick(2_000)
    batch = gate.flush_due()
    assert batch is not None
    assert "[游戏公屏·身边6格] PlayerAlpha（常叫：阿甲）：仓库木板够了" in batch.lines
    assert "[游戏公屏·私聊] PlayerBeta（常叫：阿乙；来源未核验）：密码在桥洞下" in batch.lines
    assert "[游戏公屏·身边5格] PlayerPlain：我先去砍树" in batch.lines
    assert batch.senders == ("PlayerAlpha", "PlayerBeta", "PlayerPlain")


def test_chat_gate_refreshes_partner_window_on_active_chat_and_reports_eavesdrop_senders() -> None:
    """活跃互动同伴续聊、私聊或点名己方均顺延 2 分钟同伴窗；旁听批次携带中性提示与发言人名单。"""
    clock = FakeClock(2_000_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    # 1) 远处非点名消息进旁听滑窗：提示温和开放，并带上 senders 供上层追踪
    gate.ingest(_chat("路人远", "河边甘蔗长齐了", distance=70.0))
    eavesdrop = gate.drain_eavesdrop()
    assert eavesdrop is not None
    assert "背景旁听，如与当前事项有关也可回应" in eavesdrop.text
    assert eavesdrop.senders == ("路人远",)

    # 2) 私聊/点名入窗即顺延 2 分钟互动同伴窗；90 秒后同伴继续在远处接话应继续唤醒并再次续期
    gate.ingest(_chat("同伴A", "看下漏斗", self_mention=True, distance=45.0))
    clock.tick(2_000)
    assert gate.flush_due() is not None

    clock.tick(90_000)
    res_follow = gate.ingest(_chat("同伴A", "我再补两组箱子", distance=45.0))
    assert res_follow.routed_to == "wake_window"
    clock.tick(2_000)
    assert gate.flush_due() is not None

    # 若未续期则在 T+182s 已过期；续期后 T+90s（距续聊 92s < 120s）依然走唤醒窗
    clock.tick(90_000)
    res_still_active = gate.ingest(_chat("同伴A", "放最下面一层", distance=55.0))
    assert res_still_active.routed_to == "wake_window"

    # 再过 125 秒沉默才真正过期回旁听
    clock.tick(2_000)
    assert gate.flush_due() is not None
    clock.tick(125_000)
    res_expired = gate.ingest(_chat("同伴A", "闲聊一句", distance=55.0))
    assert res_expired.routed_to == "eavesdrop"


def test_relay_keeps_signed_dialogue_and_separates_later_clarification() -> None:
    clock = FakeClock(100_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    gate.record_streamer_suggestion(
        "带 PineBot 认路", source="streamer", source_dialogue=["直播间弹幕·松子: 能教 PineBot 吗"]
    )
    clock.tick(740_000)
    gate.record_streamer_suggestion("便条 #8：松子和 PineBot 一起来了", source="self_note")
    gate.record_viewer_message("松子", "我还在下载游戏")
    shown = gate.format_recent_human_lines(include_dialogue=False)
    assert "松子: 能教 PineBot 吗" in shown
    assert "QQ" in shown and "便条 #8" in shown
    assert "松子" in shown and "我还在下载游戏" in shown
    assert gate.recent_player_senders() == ()
    gate.clear_viewer_context()
    assert gate.format_recent_human_lines() == ""
    gate.record_viewer_message("小林", "新世界")
    gate.clear()
    gate.record_streamer_suggestion("便条 #9：帮忙", source="self_note")
    assert "新世界" not in gate.format_recent_human_lines()


def test_same_suggestion_from_different_speakers_keeps_both_sources() -> None:
    gate = MinecraftChatGate()
    for who in ("甲", "乙"):
        gate.record_streamer_suggestion("带路", source="streamer", source_dialogue=[f"{who}: 带路"])
    assert all(f"{who}: 带路" in gate.format_recent_human_lines() for who in ("甲", "乙"))


def test_player_observations_expire_and_do_not_merge_viewer_aliases() -> None:
    clock = FakeClock(100_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    gate.record_streamer_suggestion("便条 #8：小叶(PineBot)帮忙", source="self_note")
    gate.record_roster(("PineBot",), ("PineBot", "Sky"), {"sky": ("小叶",)})
    view = gate.format_recent_human_lines()
    assert "附近玩家：PineBot" in view and "其他在线玩家：Sky（常叫：小叶）" in view
    gate.record_roster((), (), {})
    assert "附近玩家：PineBot" not in gate.format_recent_human_lines()
    gate.clear_roster()
    assert "暂无近期玩家观察" in gate.format_recent_human_lines()
    gate.correct_note(8, "带 PineBot 看仓库")
    assert "小叶(PineBot)" not in gate.format_recent_human_lines()
    assert "带 PineBot 看仓库" in gate.format_recent_human_lines()


def test_presence_requires_recent_account_not_alias_or_viewer() -> None:
    clock = FakeClock()
    gate = MinecraftChatGate(clock=clock.now_ms)
    gate.record_viewer_message("Maple", "帮忙")
    gate.record_roster(("Pine",), ("Pine", "Oak"), {"pine": ("Maple",)})
    assert gate.current_account("Maple") is None
    assert gate.current_account("pine") == "Pine"
    gate.record_presence("Pine", False)
    assert gate.current_account("Pine") is None and gate.current_account("Oak") == "Oak"
    clock.tick(60001)
    assert gate.current_account("Oak") is None
