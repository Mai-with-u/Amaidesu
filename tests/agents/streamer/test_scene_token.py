"""场景失效令牌：按游戏发放与作废、验牌查询、失效回调触发"""

from __future__ import annotations

import asyncio
from typing import List

from src.agents.streamer.scene_token import SceneToken, SceneTokenIssuer


async def test_issue_returns_same_token_until_invalidated() -> None:
    issuer = SceneTokenIssuer()
    first = issuer.issue("minecraft")
    assert issuer.issue("minecraft") is first
    assert not first.invalidated


async def test_invalidate_resolves_current_token_and_next_issue_is_fresh() -> None:
    issuer = SceneTokenIssuer()
    token = issuer.issue("minecraft")
    assert issuer.invalidate("minecraft") is True
    assert token.invalidated
    # 同一游戏的下一次反应拿到的是新场景周期的令牌
    fresh = issuer.issue("minecraft")
    assert fresh is not token
    assert not fresh.invalidated


async def test_invalidate_unknown_game_returns_false() -> None:
    issuer = SceneTokenIssuer()
    assert issuer.invalidate("minecraft") is False


async def test_tokens_are_isolated_per_game() -> None:
    issuer = SceneTokenIssuer()
    minecraft_token = issuer.issue("minecraft")
    issuer.issue("satisfactory")
    issuer.invalidate("satisfactory")
    assert not minecraft_token.invalidated


async def test_invalidate_all_resolves_every_outstanding_token() -> None:
    issuer = SceneTokenIssuer()
    first = issuer.issue("minecraft")
    second = issuer.issue("satisfactory")
    issuer.invalidate_all()
    assert first.invalidated
    assert second.invalidated
    assert issuer.invalidate("minecraft") is False


async def test_invalidation_callback_fires_once_token_invalidated() -> None:
    token = SceneToken()
    fired: List[object] = []

    def on_invalidated(observed: object) -> None:
        fired.append(observed)

    token.add_done_callback(on_invalidated)
    token.invalidate()
    assert fired == []
    # Future 语义：回调经事件循环异步触发，参数是内部信号（Future 同形观察接口）
    await _yield_once()
    assert len(fired) == 1
    token.invalidate()
    await _yield_once()
    # 重复作废不重复触发
    assert len(fired) == 1


async def test_removed_callback_does_not_fire() -> None:
    token = SceneToken()
    fired: List[object] = []

    def on_invalidated(observed: object) -> None:
        fired.append(observed)

    token.add_done_callback(on_invalidated)
    token.remove_done_callback(on_invalidated)
    token.invalidate()
    await _yield_once()
    assert fired == []


async def test_invalidate_is_idempotent() -> None:
    token = SceneToken()
    token.invalidate()
    token.invalidate()
    assert token.invalidated


async def _yield_once() -> None:
    await asyncio.sleep(0)
