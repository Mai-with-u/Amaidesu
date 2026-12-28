"""本文件测 SkillSupport（MaiCraft 技能世界映射进 Agent 上下文的支撑件）的核心行为：
能力清单按连接只读一次、开局代读资料包、技能目录段与技能正文的读取判定。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from src.agents.minecraft.skill_support import SkillSupport
from src.agents.minecraft.state import MinecraftAgentState
from src.modules.logging import get_logger
from src.modules.mcp.client import McpClient
from src.modules.skills import RemoteSkill, SkillLibrary


def _support(
    skills: Optional[SkillLibrary],
    ready: bool = True,
    client: Optional[Any] = None,
    ready_fn: Optional[Any] = None,
) -> Tuple[
    SkillSupport,
    List[Tuple[str, Dict[str, Any]]],
    List[Tuple[str, Dict[str, Any], Dict[str, Any]]],
    List[bool],
]:
    """搭一个最小支撑件：工具执行、回复吸收与自发公屏冲刷都记进列表，返回 (支撑件, 执行记录, 吸收记录, 冲刷记录)。

    ``ready_fn`` 给出时优先生效（连接就绪判定可在测试中途翻转），否则用固定 ``ready``。
    """
    executed: List[Tuple[str, Dict[str, Any]]] = []
    absorbed: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    flushed: List[bool] = []

    async def execute_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        executed.append((name, arguments))
        if name == "maicraft_lookup":
            return {"ok": True, "data": {"abilities": [{"ability": "maicraft:gather"}]}}
        return {"ok": True, "data": {"echo": name}}

    async def flush_self_chats() -> None:
        flushed.append(True)

    support = SkillSupport(
        skills=skills,
        agent_name="minecraft",
        state=MinecraftAgentState(),
        logger=get_logger("test_skill_support"),
        maicraft_ready=ready_fn if ready_fn is not None else (lambda: ready),
        mcp_client=lambda: client,
        execute_tool=execute_tool,
        absorb_reply=lambda name, arguments, observation: absorbed.append((name, arguments, observation)),
        flush_self_chats=flush_self_chats,
    )
    return support, executed, absorbed, flushed


async def test_ability_listing_is_read_once_per_connection() -> None:
    """能力清单每次连接只读一次：读到了就缓存复用，未连接不读，读失败下次再试。"""
    support, executed, _absorbed, _flushed = _support(None)

    await support.ensure_ability_listing()
    await support.ensure_ability_listing()
    assert len(executed) == 1, "第二次开批复用缓存，不再读"

    support.reset_connection_cache()
    support_not_ready, executed_not_ready, _absorbed2, _flushed2 = _support(None, ready=False)
    await support_not_ready.ensure_ability_listing()
    assert executed_not_ready == [], "没连上不读"
    await support.ensure_ability_listing()
    assert len(executed) == 2, "作废缓存后重读"


async def test_opening_bundle_reads_self_scene_abilities_and_goals_and_is_absorbed() -> None:
    """开局代读：自己、周围、能力清单、手上的目标各读一项并逐项吸收，拼成一条宿主消息放在末尾。"""
    support, executed, absorbed, flushed = _support(None)
    messages: List[Dict[str, Any]] = [{"role": "user", "content": "去砍点木头"}]

    await support.append_opening_bundle(messages)

    assert [name for name, _arguments in executed] == [
        "maicraft_observe",
        "maicraft_observe",
        "maicraft_lookup",
        "maicraft_goal",
    ]
    assert len(absorbed) == 4, "每项读完先吸收进目标跟踪状态"
    assert len(flushed) == len(absorbed), "每处吸收后紧跟一次自发公屏冲刷"
    opening = messages[-1]
    assert opening["role"] == "user" and len(messages) == 2, "开局资料是一条紧跟任务指令的宿主消息"


async def test_opening_bundle_is_skipped_while_disconnected_but_notebook_still_read() -> None:
    """没连上时代读的现场四项不读；有工作笔记时笔记这一项照常带上。"""
    support, executed, _absorbed, flushed = _support(None, ready=False)
    support._state.notebook = "家门口有条河"
    messages: List[Dict[str, Any]] = [{"role": "user", "content": "去砍点木头"}]

    await support.append_opening_bundle(messages)

    assert [name for name, _arguments in executed] == ["minecraft_notebook"], "只读笔记，现场四项跳过"
    assert len(flushed) == 1, "笔记吸收后同样紧跟一次冲刷"


def test_catalog_section_is_omitted_without_a_skill_library() -> None:
    """没有技能库时目录段整段省略，系统提示词不留空段。"""
    support, _executed, _absorbed, _flushed = _support(None)
    assert support.catalog_section() == ""


async def test_read_skill_serves_local_skills_from_the_library(tmp_path: Path) -> None:
    """minecraft_skill 读本地技能：按名读正文（去掉 frontmatter），环境里带 v1 与能力清单。"""
    (tmp_path / "chop_trees.md").write_text(
        "---\nname: chop_trees\ndescription: chop guide\nagents: [minecraft]\ncategory: survival\n---\nbody-of-chop_trees\n",
        encoding="utf-8",
    )
    library = SkillLibrary()
    library.register_scan_root(tmp_path)
    library.load_all()
    support, _executed, _absorbed, _flushed = _support(library)
    await support.ensure_ability_listing()

    result = await support.read_skill("chop_trees")

    assert result["success"] is True
    assert result["content"] == "body-of-chop_trees"
    missing = await support.read_skill("no_such_skill")
    assert missing["success"] is False, "目录里没有的技能如实报不可用"


async def test_remote_skills_are_registered_from_the_client_and_dropped_when_disconnected() -> None:
    """远端玩法技能：目录里只收 skill:// 地址的 SKILL.md，按地址能读到正文；连接断了就撤下。"""
    library = SkillLibrary()

    async def list_resources() -> List[Any]:
        return [
            SimpleNamespace(
                uri="skill://survival/survival-opening/SKILL.md",
                name="survival-opening",
                description="生存开局",
                mimeType="text/markdown",
            )
        ]

    async def read_resource(uri: str) -> Any:
        # 与 fastmcp 的 Client.read_resource 同形：直接回内容项列表，不是带 contents 的整包结果
        return [
            SimpleNamespace(uri=uri, mimeType="text/markdown", text="---\nname: survival-opening\n---\nremote-body")
        ]

    client = SimpleNamespace(list_resources=list_resources, read_resource=read_resource)
    ready = {"connected": True}
    support, _executed, _absorbed, _flushed = _support(library, client=client, ready_fn=lambda: ready["connected"])

    assert support.remote_skills_loaded is False, "还没读过服务端目录"
    await support.ensure_remote_skills()
    assert support.remote_skills_loaded is True, "读过一次就标记已读（读到空目录也算）"
    catalog = [entry.name for entry in library.catalog("minecraft")]
    assert catalog == ["survival-opening"], "远端技能进了目录"

    read = await support.read_skill("survival-opening")
    assert read["success"] is True and read["content"] == "remote-body" and read["source"] == "MaiCraft"

    support.drop_remote_if_disconnected()
    assert [entry.name for entry in library.catalog("minecraft")] == ["survival-opening"], "连接还就绪时不撤下"

    ready["connected"] = False
    support.drop_remote_if_disconnected()
    assert [entry.name for entry in library.catalog("minecraft")] == [], "连接断了远端技能撤下"
    assert support.remote_skills_loaded is False, "撤下后回到未读状态，下次连接重读"

    support.reset_connection_cache()
    assert support.remote_skills_loaded is False


async def test_remote_skill_body_is_read_through_the_real_mcp_sdk(loguru_capture: Any) -> None:
    """进程内真 FastMCP 服务走一遍 resources/list → resources/read：正文要能读出来，只有二进制内容时说清原因。

    SDK 的 read_resource 回的是内容项列表；替身若按"带 contents 的整包结果"造数据，
    测试会一直是绿的而实机每次都报读不到正文，所以这里不经替身，用真 SDK 客户端。
    """
    from fastmcp import FastMCP  # 可选 SDK，服务在进程内运行，不连接游戏或调用模型

    service = FastMCP("maicraft-skills")

    @service.resource(
        "skill://touhoulittlemaid/maid-getting-started/SKILL.md",
        name="maid-getting-started",
        description="女仆入门",
        mime_type="text/markdown",
    )
    def maid_getting_started() -> str:
        return "---\nname: maid-getting-started\n---\n\n# 女仆入门\nbody-of-maid-getting-started"

    @service.resource("skill://building/packed-notes/SKILL.md", name="packed-notes", mime_type="text/markdown")
    def packed_notes() -> bytes:
        return b"packed"

    client = McpClient(
        "maicraft",
        # 进程内服务正常毫秒级响应，期限只为防挂死；给足冷启动余量（首次导入 SDK 依赖可能明显慢于 1 秒）
        SimpleNamespace(timeout_seconds=10, request_timeout_ms=10000, transport="http"),
        transport_factory=lambda: service,  # fastmcp 直接接受进程内 server 对象作为传输
    )
    library = SkillLibrary()
    support, _executed, _absorbed, _flushed = _support(library, client=client)
    try:
        assert await client.connect()
        await support.ensure_remote_skills()
        assert sorted(entry.name for entry in library.catalog("minecraft")) == ["maid-getting-started", "packed-notes"]

        read = await support.read_skill("maid-getting-started")
        assert read["success"] is True, read
        assert read["content"] == "# 女仆入门\nbody-of-maid-getting-started", "去掉 frontmatter 后的正文"

        packed = await support.read_skill("packed-notes")
        assert packed["success"] is False and "没有文本正文" in packed["error"]
        assert "BlobResourceContents" in packed["error"], "说清回来的是哪种内容"
    finally:
        await client.close()
    warnings = [record["message"] for record in loguru_capture.records if record["level"] == "WARNING"]
    assert any("packed-notes" in message and "没有文本正文" in message for message in warnings), (
        "读失败留下带原因的日志"
    )


@pytest.mark.parametrize(
    ("ready", "contents", "reason"),
    [
        (False, [], "没连上"),
        (True, None, "读取出错"),
        (True, [], "内容是空的"),
    ],
)
async def test_remote_skill_read_failures_tell_the_reason_to_model_and_log(
    loguru_capture: Any, ready: bool, contents: Optional[List[Any]], reason: str
) -> None:
    """远端技能读不到正文的每条路径：给模型的错误与日志都带上是哪种读不到。"""
    reads: List[str] = []

    async def read_resource(uri: str) -> Optional[List[Any]]:
        reads.append(uri)
        return contents

    library = SkillLibrary()
    uri = "skill://touhoulittlemaid/maid-getting-started/SKILL.md"
    library.replace_remote(
        "MaiCraft",
        [RemoteSkill(name="maid-getting-started", description="", category="touhoulittlemaid", uri=uri)],
    )
    support, _executed, _absorbed, _flushed = _support(
        library, ready=ready, client=SimpleNamespace(read_resource=read_resource)
    )

    result = await support.read_skill("maid-getting-started")

    assert result["success"] is False and reason in result["error"]
    assert reads == ([uri] if ready else []), "没连上时不发读取请求"
    warnings = [record["message"] for record in loguru_capture.records if record["level"] == "WARNING"]
    assert any(uri in message and reason in message for message in warnings), "每条失败路径都留下带原因的日志"
