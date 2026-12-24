"""明确送礼义务：识别、合并、到期、语义回应与普通动作不冒充致谢。"""

from __future__ import annotations

from typing import Any, Dict

from src.agents.minecraft.player_interactions import tossed_gift_fact
from src.agents.minecraft.social_gifts import GiftLedger


def _gift_event(message: str, name: str = "Alex", uuid: str = "uuid-alex") -> Dict[str, Any]:
    return {
        "kind": "player_body_language",
        "message": message,
        "player": {"name": name, "uuid": uuid, "id": "e4"},
    }


def test_explicit_gift_detection_excludes_plain_drop_and_display() -> None:
    assert tossed_gift_fact(
        _gift_event("玩家 Alex（e4）朝你扔了白色羽毛、绿色羽毛（e9），落在你左侧 1 格；他在你前方 3 格")
    ) == ("朝我扔了白色羽毛、绿色羽毛")
    assert tossed_gift_fact(_gift_event("玩家 Alex（e4）拿出面包（e9）；他在你前方 3 格")) == ""
    assert tossed_gift_fact(_gift_event("玩家 Alex（e4）看着你蹲起 2 下；他在你前方 3 格")) == ""


def test_gift_ledger_merges_items_and_requires_semantic_ack() -> None:
    now = [10_000]
    ledger = GiftLedger(clock=lambda: now[0], ttl_ms=120_000)
    first, created = ledger.observe(player_uuid="uuid-alex", player_name="Alex", fact="朝我扔了白色羽毛、绿色羽毛")
    assert created is True and first.player_name == "Alex"
    assert ledger.has_pending()

    # 同一玩家短时再扔一件：合并到同一义务，不新开一份
    merged, created_again = ledger.observe(player_uuid="uuid-alex", player_name="Alex", fact="朝我扔了面包")
    assert created_again is False and merged is first
    assert "白色羽毛" in merged.summary and "面包" in merged.summary

    # 只回普通动作（原地跳）不算致谢
    assert ledger.acknowledge("原地跳了一下") == []
    assert ledger.has_pending()
    # 只是提到玩家/物品但没有感谢或确认，也不算语义致谢
    assert ledger.acknowledge("Alex 的白色羽毛落在这边") == []
    assert ledger.has_pending()

    # 重提最多两次，之后丢弃不再打扰
    now[0] += 15_000
    first_reminder = ledger.retry_reminder()
    assert ledger.retry_reminder() is None, "两次重提之间有最小间隔，避免连续批次消耗完"
    now[0] += 15_000
    second_reminder = ledger.retry_reminder()
    assert first_reminder and "待回应" in first_reminder
    assert second_reminder and "待回应" in second_reminder
    now[0] += 15_000
    assert ledger.retry_reminder() is None
    assert not ledger.has_pending()


def test_gift_ledger_acknowledges_thanks_and_expires_stale_obligation() -> None:
    now = [20_000]
    ledger = GiftLedger(clock=lambda: now[0], ttl_ms=1_000)
    ledger.observe(player_uuid="uuid-alex", player_name="Alex", fact="朝我扔了白色羽毛、绿色羽毛")
    cleared = ledger.acknowledge("谢谢 Alex 送的白色羽毛和绿色羽毛")
    assert len(cleared) == 1 and not ledger.has_pending()

    ledger.observe(player_uuid="uuid-alex", player_name="Alex", fact="朝我扔了面包")
    now[0] += 1_001
    assert ledger.pending() == []
    assert ledger.retry_reminder() is None


def test_gift_acknowledgement_requires_thanks_and_can_target_one_of_two_players() -> None:
    ledger = GiftLedger(clock=lambda: 30_000, ttl_ms=120_000)
    ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了白色羽毛")
    ledger.observe(player_uuid="u2", player_name="Mia", fact="朝我扔了面包")
    assert ledger.acknowledge("Alex 的白色羽毛") == []
    cleared = ledger.acknowledge("谢谢 Alex 的白色羽毛")
    assert [item.player_name for item in cleared] == ["Alex"]
    assert [item.player_name for item in ledger.pending()] == ["Mia"]
    assert [item.player_name for item in ledger.acknowledge("谢谢 Mia 送的面包")] == ["Mia"]
    assert not ledger.has_pending()


def test_gift_acknowledgement_rejects_broad_filler_and_shared_item_false_clears() -> None:
    """“收到/喜欢/拿着”与共享物品词不能冒充语义回应；多玩家时只按名字结清对应义务。"""
    ledger = GiftLedger(clock=lambda: 40_000, ttl_ms=120_000)
    ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了面包")
    ledger.observe(player_uuid="u2", player_name="Mia", fact="朝我扔了面包")
    assert ledger.acknowledge("收到，我这就来") == []
    assert len(ledger.pending()) == 2
    assert ledger.acknowledge("谢谢 Alex 送的面包")[0].player_name == "Alex"
    assert [item.player_name for item in ledger.pending()] == ["Mia"]
    assert ledger.acknowledge("喜欢") == [], "单份义务也要有玩家/礼物指向或明确感谢"
    assert ledger.acknowledge("收到") == []
    assert ledger.acknowledge("谢谢")[0].player_name == "Mia"
    assert not ledger.has_pending()

    ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了羽毛")
    assert ledger.acknowledge("收到，我这就来") == []
    assert ledger.acknowledge("谢谢 Alex")[0].player_name == "Alex"


def test_gift_gesture_requires_prompted_context_and_matching_player() -> None:
    """点头/挥手只在已经提示过、且目标玩家匹配时结清，不能清空其他玩家义务。"""
    ledger = GiftLedger(clock=lambda: 50_000, ttl_ms=120_000)
    ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了面包")
    ledger.observe(player_uuid="u2", player_name="Mia", fact="朝我扔了羽毛")
    assert ledger.acknowledge_gesture("Alex") == [], "尚未提示过的义务不接受动作示意结清"
    ledger.mark_prompted()
    assert ledger.acknowledge_gesture("") == []
    assert ledger.acknowledge_gesture("Mia")[0].player_name == "Mia"
    assert [item.player_name for item in ledger.pending()] == ["Alex"]


def test_gift_merge_keeps_original_expiry_and_reminder_count() -> None:
    """并入新礼物不重置 TTL 与已用重提次数，避免持续投喂无限续命。"""
    now = [60_000]
    ledger = GiftLedger(clock=lambda: now[0], ttl_ms=100_000)
    ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了面包")
    now[0] += 15_000
    assert ledger.retry_reminder() is not None
    merged, created = ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了羽毛")
    assert created is False and merged.reminders_sent == 1 and merged.expires_at_ms == 160_000
    now[0] += 15_000
    assert ledger.retry_reminder() is not None
    now[0] += 15_000
    assert ledger.retry_reminder() is None
    assert not ledger.has_pending()


def test_gift_retry_skips_exhausted_entry_and_reaches_later_player() -> None:
    """前一份用尽重提次数后不能挡住后面还没回应的玩家。"""
    now = [70_000]
    ledger = GiftLedger(clock=lambda: now[0], ttl_ms=1_000_000)
    ledger.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了面包")
    ledger.observe(player_uuid="u2", player_name="Mia", fact="朝我扔了羽毛")
    notices = []
    for _ in range(4):
        now[0] += 15_000
        notice = ledger.retry_reminder()
        assert notice is not None
        notices.append(notice)
    assert any("Alex" in item for item in notices) and any("Mia" in item for item in notices)
    now[0] += 15_000
    assert ledger.retry_reminder() is None
    assert not ledger.has_pending()
