"""送礼义务按实际交付结清：TTS 完播、公屏提交成功、动作目标匹配，未完成/失败保留。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Dict

from tests.agents.minecraft_v1_fakes import FakeMaicraft, _resp, make_minecraft_agent


def _chat_run(*, status: str = "done", details: Dict[str, Any]) -> Any:
    return SimpleNamespace(
        finished=True,
        result_status=status,
        ability="maicraft:chat",
        result={"details": details},
    )


def _gesture_run(*, status: str = "done", details: Dict[str, Any]) -> Any:
    return SimpleNamespace(
        finished=True,
        result_status=status,
        ability="maicraft:body_language",
        result={"details": details},
    )


def _noop_script(messages: List[Dict[str, Any]]) -> Any:
    del messages
    return _resp("等目标事件通知")


async def test_gift_commentary_waits_for_tts_finish_and_keeps_on_failure() -> None:
    server = FakeMaicraft()
    agent, _llm, _bus = await make_minecraft_agent(server, _noop_script)
    try:
        agent._social_gifts.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了面包")
        assert agent.observation()["pending_gifts"] == 1

        # 模型生成但 spoken=False / TTS 尚未完播都不能结清
        agent._note_gift_acknowledgement(
            "framework_commentary",
            {"summary": "谢谢 Alex 送的面包"},
            {"accepted": True, "spoken": False, "utterance_id": "u0", "delivery_pending": True},
        )
        assert agent.observation()["pending_gifts"] == 1
        agent._note_gift_acknowledgement(
            "framework_commentary",
            {"summary": "谢谢 Alex 送的面包"},
            {"accepted": True, "spoken": True, "utterance_id": "u1", "delivery_pending": True},
        )
        assert agent.observation()["pending_gifts"] == 1
        agent._note_tts_utterance_status("u1", "failed")
        assert agent.observation()["pending_gifts"] == 1
        agent._note_tts_utterance_status("u1", "finished")
        assert agent.observation()["pending_gifts"] == 1, "已失败作废的语音后来不能再结清"

        agent._note_gift_acknowledgement(
            "framework_commentary",
            {"summary": "谢谢 Alex 送的面包"},
            {"accepted": True, "spoken": True, "utterance_id": "u2", "delivery_pending": True},
        )
        agent._note_tts_utterance_status("u2", "finished")
        assert agent.observation()["pending_gifts"] == 0
    finally:
        await agent.stop()


async def test_gift_ack_from_goal_requires_done_submitted_target_and_gesture_context() -> None:
    server = FakeMaicraft()
    agent, _llm, _bus = await make_minecraft_agent(server, _noop_script)
    try:
        agent._social_gifts.observe(player_uuid="u1", player_name="Alex", fact="朝我扔了面包")
        agent._note_gift_ack_from_run(_chat_run(details={"submitted": False, "message": "谢谢 Alex 送的面包"}))
        assert agent.observation()["pending_gifts"] == 1
        agent._note_gift_ack_from_run(_chat_run(status="failed", details={"submitted": True, "message": "谢谢 Alex"}))
        assert agent.observation()["pending_gifts"] == 1
        agent._note_gift_ack_from_run(
            _chat_run(details={"submitted": True, "to": "Alex", "message": "谢谢 Alex 送的面包"})
        )
        assert agent.observation()["pending_gifts"] == 1, "私聊不算公屏回应"
        agent._note_gift_ack_from_run(_chat_run(details={"submitted": True, "message": "谢谢 Alex 送的面包"}))
        assert agent.observation()["pending_gifts"] == 0

        agent._social_gifts.observe(player_uuid="u2", player_name="Mia", fact="朝我扔了羽毛")
        agent._social_gifts.mark_prompted()
        agent._note_gift_ack_from_run(_gesture_run(details={"to": "Mia", "done": "朝 Mia 点头", "skipped": "被打断"}))
        assert agent.observation()["pending_gifts"] == 1
        agent._note_gift_ack_from_run(_gesture_run(details={"to": "Alex", "done": "朝 Alex 挥手"}))
        assert agent.observation()["pending_gifts"] == 1, "动作目标不是赠礼者不能清空 Mia 的义务"
        agent._note_gift_ack_from_run(_gesture_run(status="failed", details={"to": "Mia", "done": "朝 Mia 点头"}))
        assert agent.observation()["pending_gifts"] == 1
        agent._note_gift_ack_from_run(_gesture_run(details={"to": "Mia", "done": "朝 Mia 挥手"}))
        assert agent.observation()["pending_gifts"] == 0
    finally:
        await agent.stop()
