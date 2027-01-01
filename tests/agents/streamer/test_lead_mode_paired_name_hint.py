"""跨端便条回投的"名字(名字)"式括号并列判定与核对提示追加测试。"""

from __future__ import annotations

from typing import List, Tuple

import pytest

from src.agents.streamer.config import StreamerConfig
from src.agents.streamer.constructor_params import StreamerServices
from src.agents.streamer.lead_mode import _PAIRED_NAME_CHECK_HINT, has_paired_name_brackets
from src.agents.streamer.streamer_agent import StreamerAgent
from src.modules.maigo_sync import LiveSignalEntry
from src.modules.prompts import get_prompt_manager
from tests.modules.llm.fakes import FakeLLMManager


class _FakeLead:
    """捕获直达游戏前线投递的假协调器（与 test_maigo_integration 同款）。"""

    is_game_lead = True

    def __init__(self) -> None:
        self.captured: List[Tuple[str, str]] = []

    async def send_suggestion(self, content: str, *, source: str = "streamer") -> dict:
        self.captured.append((source, content))
        return {"accepted": True}


def _make_agent(lead_coordinator: object) -> StreamerAgent:
    return StreamerAgent(
        config=StreamerConfig(),
        services=StreamerServices(
            llm_manager=FakeLLMManager(),
            prompt_manager=get_prompt_manager(),
            lead_coordinator=lead_coordinator,  # type: ignore[arg-type]
        ),
    )


@pytest.mark.parametrize(
    ("content",),
    [
        ("晴猫(UneatenFish)",),
        ("晴猫（UneatenFish）",),
        ("晴猫(UneatenFish）",),
        ("晴猫 (UneatenFish)",),
        ("晴猫(春河晴)",),
        ("帮我把面包送给晴猫(UneatenFish)，她说饿了",),
        ("羊羊(HugeSadSheep)和晴猫(Harukawa_uwu)都在场",),
    ],
)
def test_paired_name_brackets_detects_bracket_juxtaposed_short_words(content: str) -> None:
    """全角/半角括号、同人别名并列与两人并列在形状判定里同形，一律命中。"""
    assert has_paired_name_brackets(content) is True


@pytest.mark.parametrize(
    ("content",),
    [
        ("把水桶放进终端",),
        ("晴猫在种小麦",),
        ("晴猫()",),
        ("晴猫（   ）",),
        ("(UneatenFish)在门口",),
        ("",),
    ],
)
def test_paired_name_brackets_ignores_missing_or_blank_side(content: str) -> None:
    """括号任一侧缺名字（空串或纯空白）不算括号并列。"""
    assert has_paired_name_brackets(content) is False


async def test_note_with_paired_names_appends_hint_on_direct_delivery() -> None:
    """便条正文含括号并列双名时，直达游戏前线的回投文本末尾追加核对提示，正文原样保留。"""
    lead = _FakeLead()
    agent = _make_agent(lead)
    ok = await agent._on_maigo_live_signal(
        LiveSignalEntry(
            id=61, kind="note", requester="晴猫", content="帮我看下晴猫(UneatenFish)在不在线", reply_back=True
        )
    )
    assert ok is True
    source, text = lead.captured[0]
    assert source == "self_note"
    assert text.startswith("便条 #61")
    assert "晴猫(UneatenFish)" in text, "只追加提示，不修改正文"
    assert text.endswith(_PAIRED_NAME_CHECK_HINT)


async def test_note_with_paired_names_appends_hint_on_reminder_fallback() -> None:
    """游戏前线不可用回落主播提醒队列时，回投文本同样带核对提示。"""
    agent = _make_agent(None)
    ok = await agent._on_maigo_live_signal(
        LiveSignalEntry(id=62, kind="action", requester="", content="把面包递给Real_Loxfei（派pua）", reply_back=False)
    )
    assert ok is True
    reminders = agent._drain_reminders()
    assert "便条 #62" in reminders
    assert _PAIRED_NAME_CHECK_HINT in reminders


@pytest.mark.parametrize("kind", ["action", "note"])
async def test_note_without_paired_names_stays_unhinted(kind: str) -> None:
    """正文没有括号并列双名的便条回投原文不动。"""
    lead = _FakeLead()
    agent = _make_agent(lead)
    ok = await agent._on_maigo_live_signal(
        LiveSignalEntry(id=63, kind=kind, requester="群友丙", content="把水桶放进终端", reply_back=False)
    )
    assert ok is True
    text = lead.captured[0][1]
    assert "QQ 端署名：群友丙" in text and "把水桶放进终端" in text
    if kind == "action":
        assert text.endswith("已按对方要求取消）")
    else:
        assert "[补充说明]" in text and "[待办]" not in text
    assert _PAIRED_NAME_CHECK_HINT not in lead.captured[0][1]


async def test_group_idea_with_paired_names_gets_no_hint() -> None:
    """群友轻想法是低权参考，不走便条回投，不加核对提示。"""
    lead = _FakeLead()
    agent = _make_agent(lead)
    ok = await agent._on_maigo_live_signal(
        LiveSignalEntry(
            id=64, kind="idea", requester="群友丁", content="晴猫(UneatenFish)好像卡在石头里", reply_back=False
        )
    )
    assert ok is True
    source, text = lead.captured[0]
    assert source == "group_idea"
    assert _PAIRED_NAME_CHECK_HINT not in text
