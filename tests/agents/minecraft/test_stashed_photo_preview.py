"""发群配文前的待分享照片预览：用途未定的最新截图随请求重挂，绑定用途或过期后停挂（假时钟、零真实 sleep）。"""

from __future__ import annotations

from typing import Any, Dict, List

from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    ScriptLlm,
    _call,
    _resp,
    _texts,
    _wait_until,
    make_minecraft_agent,
)

# 最小合法 PNG：魔数过缓存池的 sniff_image_mime 即可（只认 JPEG/PNG 魔数，不入真解码）
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


async def test_stashed_photo_preview_rides_each_request_until_consumed_or_expired(fake_clock: Any) -> None:
    """用途未定的照片每个请求尾部都带预览；发群绑定用途后停挂；换新照片挂新张；过期按缓存池 TTL 停挂。"""
    server = FakeMaicraft()
    buffer = SharedPhotoBuffer(clock_ms=fake_clock.now_ms)

    def script(messages: List[Dict[str, Any]]) -> Any:
        del messages
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过了"})])

    llm = ScriptLlm(script, visual=True)
    agent, _llm, bus = await make_minecraft_agent(
        server,
        script,
        llm=llm,
        photo_buffer=buffer,
        clock=lambda: fake_clock.now_ms() / 1000.0,
    )
    try:
        # 用途未定：请求尾部带这张照片的预览与看图口径
        photo_id = buffer.stash(_PNG_BYTES, mime_type="image/png", summary="营地合影")
        assert photo_id == "photo_1"
        agent.receive_delegation(instruction="看看现场", task_id="d-1")
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)
        woken = _texts(llm.seen[-1])
        assert "缓存池里用途未定的待分享照片 photo_1（营地合影）" in woken
        assert "发群配文前以这张画面为准" in woken

        # 绑定用途（发群 share_photo 走 bind(photo_id, 0)，回便条走 bind(note_id)）后不再挂
        assert buffer.bind(photo_id, 0) is True
        agent.receive_delegation(instruction="再看一眼", task_id="d-2")
        await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)
        assert "待分享照片" not in _texts(llm.seen[-1])

        # 新拍一张用途未定的照片又挂（推进 400 秒越过 TTL，旧照片已淘汰）
        fake_clock.tick(400_000)
        assert buffer.stash(_PNG_BYTES, mime_type="image/png", summary="第二张") == "photo_2"
        agent.receive_delegation(instruction="继续看", task_id="d-3")
        await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)
        assert "待分享照片 photo_2（第二张）" in _texts(llm.seen[-1])

        # 第二张也过期（再推进 400 秒）后不挂
        fake_clock.tick(400_000)
        agent.receive_delegation(instruction="最后看一眼", task_id="d-4")
        await _wait_until(lambda: len(llm.seen) >= 4 and not agent.batch_active)
        assert "待分享照片" not in _texts(llm.seen[-1])
        # 照片全部离开缓存池后缩图缓存同步清空（长跑不积 data URL）
        assert agent._photo_preview_refs == {}
    finally:
        await agent.stop()
