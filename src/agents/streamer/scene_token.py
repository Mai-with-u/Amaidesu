"""场景失效令牌：一句话在途语音所属的场景是否仍然有效。

「这句语音说出口之前，它描述的现场还在不在」是贯穿发声链路的不变量：
场景突变（死亡、重生、换维度等）到达后，正在生成的即时反应要撤回、
已入队未播的句子要随之作废。过去这个不变量靠一个裸 ``asyncio.Future``
作为参数跨 Mouth → SpeechDispatcher → UtteranceQueue 三层逐参穿线，
失效信号的产生与作废（按游戏记一个 Future、失效到达时 ``set_result``）
散在 Mouth 内部。本模块把发令牌与验令牌收拢在一处：

- :class:`SceneTokenIssuer` 按游戏持有一个当前令牌：失效到达时
  :meth:`SceneTokenIssuer.invalidate` 作废当前令牌，下一次 :meth:`SceneTokenIssuer.issue`
  发出代表新场景周期的新令牌。
- :class:`SceneToken` 是验牌面：``invalidated`` 查询是否已作废，并按
  :class:`InvalidationSignal` 的观察接口供播放队列在失效时撤回尚未开播的合成。

失效信号的来源（哪些事件触发失效）不在本模块：上游按现状调用
``Mouth.end_danger``，由 Mouth 委托发放器作废令牌。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, Protocol

__all__ = [
    "InvalidationSignal",
    "SceneToken",
    "SceneTokenIssuer",
]


class InvalidationSignal(Protocol):
    """场景失效信号的最小观察接口：查是否已失效、失效时收回调。

    与 ``asyncio.Future`` 的观察接口同形——历史调用方直接传裸 ``Future``
    仍然可用，消费方对两者一视同仁。
    """

    def done(self) -> bool:
        """信号是否已置为失效。"""
        ...

    def add_done_callback(self, callback: Callable[[Any], None]) -> None:
        """失效时调用 ``callback``（已失效时异步补调一次）。"""
        ...

    def remove_done_callback(self, callback: Callable[[Any], None]) -> None:
        """摘掉之前注册的回调；未注册过时无副作用。"""
        ...


class SceneToken:
    """一个场景周期的失效令牌：发下时代表"现场未变"，作废后代表"现场已变"。"""

    def __init__(self) -> None:
        self._future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()

    @property
    def invalidated(self) -> bool:
        """场景是否已失效。"""
        return self._future.done()

    def invalidate(self) -> None:
        """宣布这个场景周期失效；重复宣布无副作用。"""
        if not self._future.done():
            self._future.set_result(None)

    # 以下三个方法是 InvalidationSignal 观察接口的实现：作废回调与失效查询
    # 委托给内部 Future，回调触发时机与裸 Future 完全一致。

    def done(self) -> bool:
        """信号是否已置为失效。"""
        return self._future.done()

    def add_done_callback(self, callback: Callable[[Any], None]) -> None:
        """失效时调用 ``callback``（已失效时异步补调一次）。"""
        self._future.add_done_callback(callback)

    def remove_done_callback(self, callback: Callable[[Any], None]) -> None:
        """摘掉之前注册的回调；未注册过时无副作用。"""
        self._future.remove_done_callback(callback)


class SceneTokenIssuer:
    """按游戏发放场景失效令牌，并在失效事件到达时作废在途令牌。"""

    def __init__(self) -> None:
        self._current: Dict[str, SceneToken] = {}

    def issue(self, game: str) -> SceneToken:
        """取该游戏当前场景周期的令牌；还没有就发一个新的。"""
        token = self._current.get(game)
        if token is None:
            token = SceneToken()
            self._current[game] = token
        return token

    def invalidate(self, game: str) -> bool:
        """作废该游戏当前的令牌（场景已变）；没有在途令牌时返回 False。"""
        token = self._current.pop(game, None)
        if token is None:
            return False
        token.invalidate()
        return True

    def invalidate_all(self) -> None:
        """作废所有游戏的在途令牌（场次边界：上一场的语音一律不作数）。"""
        for game in list(self._current):
            self.invalidate(game)
