"""名字匹配统一口径的回归测试：守卫链"找要点提到谁"与"判台词点没点名"用同一把尺子。

场景：要点与台词都用主播口头简称（如名册 "Player_abc" 被叫成 "Player"）时，
提取端要能从要点里认出这位同伴，台词端要判定已点到名——两端不报错叫。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.agents.streamer.enter_welcome import _extract_commentary_players
from src.agents.streamer.name_mentions import find_name_pos, mentions_name
from src.agents.streamer.replier import _find_misattributed_players


def test_mentions_name_matches_shortened_prefix() -> None:
    # 名册全名带后缀、口头只叫前半截：全名不命中，达标的字母数字主片段命中
    assert mentions_name("Player_abc", "Player 抢到了钻石") is True
    assert find_name_pos("Player_abc", "Player 抢到了钻石") == 0
    # 过短的片段不构成点名（单字母/双字符英文片段）
    assert mentions_name("Player_abc", "ab 在哪") is False


def test_guard_chain_prefix_name_ends_agree() -> None:
    player = SimpleNamespace(name="Player_abc")
    players_by_key = {"player_abc": [player]}
    summary = "Player 抢到了钻石，往洞口跑"
    speech = "Player 这波手速可以"

    reply_to, mentioned_names, _aliases = _extract_commentary_players(summary, "", players_by_key)
    # 提取端（宽松档）从要点里认出口头简称对应的同伴
    assert mentioned_names == ["Player_abc"]
    assert reply_to == "Player_abc"

    # 台词端（同一把尺子）判定台词已点到名，不产生错叫
    misattributed = _find_misattributed_players(speech, summary, mentioned_names, {}, players_by_key)
    assert misattributed == []


def test_guard_chain_still_flags_genuinely_wrong_name() -> None:
    target = SimpleNamespace(name="Player_abc")
    wrong = SimpleNamespace(name="观众甲")
    players_by_key = {"player_abc": [target], "观众甲": [wrong]}
    summary = "Player_abc 抢到了钻石"
    # 台词漏了要点里的 Player_abc，反而点了另一位观众甲
    speech = "观众甲 打得漂亮"

    _reply_to, mentioned_names, _aliases = _extract_commentary_players(summary, "", players_by_key)
    assert mentioned_names == ["Player_abc"]
    misattributed = _find_misattributed_players(speech, summary, mentioned_names, {}, players_by_key)
    assert misattributed == ["观众甲"]
