"""说明书类回执的豁免标记：查阅成功结果按调用参数打文档键，实时世界状态不打标，开局资料整块打标。"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from src.agents.minecraft.config import MinecraftContextConfig
from src.agents.minecraft.context import OPENING_DOC_KEY, OPENING_KEY, opening_message
from src.agents.minecraft.maicraft import EVENTS, EXECUTE, GOAL, LOOKUP, OBSERVE, doc_key_of
from src.modules.context import DOC_KEY


def test_lookup_success_gets_doc_key_from_arguments() -> None:
    """查阅成功回执按调用参数打文档键：带 id 是具体一篇，只有 topic 是整本目录，无参是能力清单。"""
    assert (
        doc_key_of(LOOKUP, {"topic": "knowledge", "id": "maicraft://knowledge/item/create/gearbox"}, {"ok": True})
        == "knowledge#maicraft://knowledge/item/create/gearbox"
    )
    assert doc_key_of(LOOKUP, {"topic": "knowledge"}, {"ok": True, "data": {}}) == "knowledge"
    assert doc_key_of(LOOKUP, {}, {"ok": True, "data": {}}) == "lookup"


@pytest.mark.parametrize(
    ("name", "arguments", "observation"),
    [
        (LOOKUP, {"topic": "knowledge", "id": "x"}, {"ok": False, "error": {"code": "not_found"}}),
        (OBSERVE, {"what": "scene"}, {"ok": True, "data": {}}),
        (EXECUTE, {"goal": {"ability": "mine"}}, {"ok": True, "data": {"goal_id": 1, "state": "running"}}),
        (GOAL, {"action": "list"}, {"ok": True, "data": {}}),
        (EVENTS, {"topic": "self"}, {"ok": True, "data": {"events": []}}),
    ],
)
def test_non_document_receipts_get_no_doc_key(
    name: str, arguments: Dict[str, Any], observation: Dict[str, Any]
) -> None:
    """失败回执与 observe / execute / goal / events 等实时世界状态不打文档键：照常参与折叠与收起。"""
    assert doc_key_of(name, arguments, observation) == ""


def test_opening_bundle_marked_as_single_exempt_document() -> None:
    """开局资料块整块带稳定文档键：预读文档与观察快照混装，按说明书豁免折叠与收起。"""
    reads = [("maicraft_observe", {"what": "self"}, {"ok": True, "data": {}})]
    message = opening_message(reads)
    assert message[OPENING_KEY] is True
    assert message[DOC_KEY] == OPENING_DOC_KEY


def test_doc_exempt_config_defaults() -> None:
    """豁免上限配置默认 10 万 token、允许 0（关闭豁免）。"""
    assert MinecraftContextConfig().doc_exempt_max_tokens == 100_000
    assert MinecraftContextConfig(doc_exempt_max_tokens=0).doc_exempt_max_tokens == 0
