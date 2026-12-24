"""别的玩家用了一下机器与机关：Mod 那句话改成给主播的一句话。

覆盖：
- 括号里的观察编号与方位距离去掉，谁、对哪个方块、连着几下照说
- 一分钟溢出的合并条（只有总次数）照说，不做进一步改写
- 口径写明是对机器与机关的正常玩法、不是打她
- 原话缺了也有一句能接的话
"""

from __future__ import annotations

import pytest

from src.agents.minecraft.player_block_use import block_use_of, spoken_line


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "玩家 Alex（e4）使用了箱子（你右侧 3 格）",
            "玩家 Alex 使用了箱子",
        ),
        (
            "玩家 Alex（e4）拿着铁剑，使用了拉杆（你前方 2 格），连着 4 下",
            "玩家 Alex 拿着铁剑，使用了拉杆，连着 4 下",
        ),
        # 一分钟溢出的合并条没有括号：照原样说，次数是观众听得懂的
        (
            "玩家 Alex 这一分钟又对机器操作了 12 次",
            "玩家 Alex 这一分钟又对机器操作了 12 次",
        ),
    ],
)
def test_spoken_line_keeps_the_operation_and_drops_where_it_is(message: str, expected: str) -> None:
    assert spoken_line(message).startswith(f"{expected}。")


def test_spoken_line_tells_the_streamer_it_is_curiosity_not_an_attack() -> None:
    """动机器在主播嘴里不是威胁：口径说清是对机器与机关的正常玩法。"""
    line = spoken_line("玩家 Steve（e2）使用了拉杆（你前方 1 格）")
    assert "不是打我" in line
    assert "格" not in line.split("。", 1)[0], "方位距离不进主播的话"


def test_spoken_line_without_the_mod_message_still_has_something_to_say() -> None:
    assert spoken_line("").startswith("有玩家动了周围的机器与机关。")


def test_block_use_of_copies_the_structured_facts() -> None:
    event = {
        "kind": "player_block_use",
        "player_block_use": {"name": "Alex", "uuid": "uuid-alex", "id": "e4", "block": "minecraft:lever", "count": 2},
    }
    facts = block_use_of(event)
    assert facts["name"] == "Alex" and facts["block"] == "minecraft:lever"
    facts["count"] = 99
    assert event["player_block_use"]["count"] == 2, "返回的是副本，改它不动原事件"
    assert block_use_of({"kind": "player_block_use"}) == {}
