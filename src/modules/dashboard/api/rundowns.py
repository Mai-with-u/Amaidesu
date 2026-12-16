"""流程单库（Rundown Library）CRUD API

承载 Dashboard 编排页的流程单库管理端点：

- ``GET    /api/v1/rundowns``            — 库列表（完整定义）+ 当前配置指向
- ``GET    /api/v1/rundowns/template``   — 内置默认流程单（新建预填模板）
- ``POST   /api/v1/rundowns``            — upsert（新建与保存共用）
- ``DELETE /api/v1/rundowns/{id}``       — 删除
- ``POST   /api/v1/rundowns/{id}/duplicate`` — 复制
- ``POST   /api/v1/rundowns/{id}/activate``  — 设为当前（写配置 + 在线 Agent 热切运行态）

本模块只负责流程单定义的持久化管理；直播运行态的查询与手动控制见
rundown.py（``/api/v1/rundown``），两者职责不同。

数据来源与职责切分
------------------
- 存储读写 → ``RundownRepo``（组合根注入存储门面，``DashboardServer.repo("rundowns")`` 取）；
- 运行态直写持久化 → ``StreamerAgent.apply_rundown_definition`` 公开门面（保存的
  流程单正是直播运行中的那份时，经它同步运行态、进度按环节 id 对齐）；
- 配置指向 → ``config_service.main_config["agents"]["streamer"]["rundown_id"]``
  （activate 经 config PATCH 统一管线落盘）。

错误约定：不抛 HTTPException，一律 ``{success, message}`` 包络；定义完整性
校验（环节 id 唯一、时长下界等）转 success=false + 原因。
"""

from __future__ import annotations

from uuid import uuid4
from typing import TYPE_CHECKING, Annotated, Any, Dict, Optional, Protocol, cast

from fastapi import APIRouter, Depends

from src.modules.dashboard.api.common import resolve_streamer_agent
from src.modules.dashboard.dependencies import get_dashboard_server
from src.modules.dashboard.schemas.rundown import (
    RundownDefinition,
    RundownListResponse,
    RundownMutateResponse,
    RundownPresetItem,
    RundownPresetsResponse,
    RundownSegmentView,
    RundownTemplateResponse,
)
from src.modules.dashboard.services.config_adapter import apply_config_updates
from src.modules.dashboard.utils.component_helper import config_dir as resolve_config_dir
from src.modules.storage.models.rundown import DEFAULT_RUNDOWN, RUNDOWN_PRESETS, Rundown

if TYPE_CHECKING:
    from src.modules.dashboard.server import DashboardServer


router = APIRouter()

# 类型别名：FastAPI 依赖注入的 DashboardServer
ServerDep = Annotated["DashboardServer", Depends(get_dashboard_server)]


class _RundownApplyCallable(Protocol):
    """StreamerAgent.apply_rundown_definition 的鸭子接口（由 facade 实现）。

    Dashboard 只依赖这一最小契约，不 import Agent 本体。
    """

    async def __call__(
        self,
        definition: Dict[str, Any],
    ) -> tuple[bool, str, Optional[Dict[str, Any]]]: ...


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _read_config_rundown_id(server: "DashboardServer") -> str:
    """读 agents.streamer.rundown_id 配置（当前流程单指向；缺字段用空串）。"""
    main_config = server.config_service.main_config if server.config_service else {}
    streamer_cfg = ((main_config or {}).get("agents") or {}).get("streamer") or {}
    return str(streamer_cfg.get("rundown_id", "") or "")


def _definition_from_rundown(rundown: Any) -> RundownDefinition:
    """把存储层返回的 ``Rundown`` 模型转成 Dashboard 定义视图。"""
    return RundownDefinition(
        rundown_id=rundown.rundown_id,
        title=rundown.title,
        segments=[RundownSegmentView(**seg.model_dump()) for seg in rundown.segments],
    )


def _validate_definition(payload: RundownDefinition) -> Optional[str]:
    """用领域模型校验定义完整性，返回错误原因（None = 通过）。"""
    try:
        Rundown.model_validate(payload.model_dump())
    except Exception as exc:
        return str(exc)
    return None


async def _apply_to_runtime(
    server: "DashboardServer",
    definition: RundownDefinition,
) -> Optional[str]:
    """运行态直写持久化：保存的是直播运行中的那份流程单时同步 Agent 运行态。

    返回提示信息（None = 无需直写或直写成功）；Agent 缺席视为无需直写。
    """
    agent = resolve_streamer_agent(server)
    if agent is None:
        return None
    apply_raw = getattr(agent, "apply_rundown_definition", None)
    if not callable(apply_raw):
        return None
    apply = cast(_RundownApplyCallable, apply_raw)
    _, message, _ = await apply(definition.model_dump())
    return message


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


@router.get("", response_model=RundownListResponse)
async def list_rundowns(server: ServerDep) -> RundownListResponse:
    """流程单库列表（完整定义；每单 3-10 环节，全量返回无分页负担）。"""
    repo = server.repo("rundowns")
    if repo is None:
        return RundownListResponse(success=False, message="流程单存储未就绪")
    try:
        rows = await repo.list_rundowns()
    except Exception as exc:
        return RundownListResponse(success=False, message=f"读取流程单库失败: {exc}")
    return RundownListResponse(
        success=True,
        rundowns=[_definition_from_rundown(row) for row in rows],
        current_id=_read_config_rundown_id(server),
    )


@router.get("/template", response_model=RundownTemplateResponse)
async def get_rundown_template(server: ServerDep) -> RundownTemplateResponse:
    """内置默认流程单（新建预填模板；虚拟存在不写库）。"""
    del server  # 配置无关的静态模板，占位参数保持依赖注入形态一致
    return RundownTemplateResponse(success=True, definition=_definition_from_rundown(DEFAULT_RUNDOWN))


@router.get("/presets", response_model=RundownPresetsResponse)
async def list_rundown_presets(server: ServerDep) -> RundownPresetsResponse:
    """返回全部内置流程单预设（纯杂谈自我介绍出道回、带 5 分钟开场杂谈的游戏场）。"""
    del server
    return RundownPresetsResponse(
        success=True,
        presets=[
            RundownPresetItem(key=key, definition=_definition_from_rundown(preset))
            for key, preset in RUNDOWN_PRESETS.items()
        ],
    )


@router.post("", response_model=RundownMutateResponse)
async def upsert_rundown(definition: RundownDefinition, server: ServerDep) -> RundownMutateResponse:
    """新建或保存一份流程单（repo 落盘；运行中的同 id 单即时直写持久化）。

    - body 不带 id（空串/None）→ 新建：服务端生成 ``rundown_{uuid4().hex[:8]}``，
      主键撞号时重新生成重试（至多 3 次）再落库——ID 是机器标识，不进用户契约。
    - body 带 id → 视为"保存这份单"（id 不可变）：该 id 必须已存在，
      根治"改 ID 静默覆盖另一份单"的数据丢失路径。
    """
    repo = server.repo("rundowns")
    if repo is None:
        return RundownMutateResponse(success=False, message="流程单存储未就绪")

    body_id = (definition.rundown_id or "").strip()
    if body_id:
        try:
            existing = await repo.get_rundown(body_id)
        except Exception as exc:
            return RundownMutateResponse(success=False, message=f"读取流程单失败: {exc}", rundown_id=body_id)
        if existing is None:
            return RundownMutateResponse(success=False, message="流程单不存在，无法保存", rundown_id=body_id)
        rundown_id = body_id
    else:
        rundown_id = ""
        for _ in range(3):
            candidate = f"rundown_{uuid4().hex[:8]}"
            try:
                clash = await repo.get_rundown(candidate)
            except Exception as exc:
                return RundownMutateResponse(success=False, message=f"读取流程单失败: {exc}")
            if clash is None:
                rundown_id = candidate
                break
        if not rundown_id:
            return RundownMutateResponse(success=False, message="生成流程单 id 失败，请重试")

    resolved = definition.model_copy(update={"rundown_id": rundown_id})
    error = _validate_definition(resolved)
    if error is not None:
        return RundownMutateResponse(success=False, message=f"流程单定义不合法: {error}", rundown_id=rundown_id)

    try:
        await repo.upsert_rundown(Rundown.model_validate(resolved.model_dump()))
    except Exception as exc:
        return RundownMutateResponse(success=False, message=f"保存流程单失败: {exc}", rundown_id=rundown_id)

    runtime_message = await _apply_to_runtime(server, resolved)
    message = "流程单已保存" if runtime_message is None else f"流程单已保存（{runtime_message}）"
    return RundownMutateResponse(success=True, message=message, rundown_id=rundown_id)


@router.delete("/{rundown_id}", response_model=RundownMutateResponse)
async def delete_rundown(rundown_id: str, server: ServerDep) -> RundownMutateResponse:
    """删除流程单（运行态不动：Agent 内存副本继续用，重启后按回退语义走默认单）。"""
    repo = server.repo("rundowns")
    if repo is None:
        return RundownMutateResponse(success=False, message="流程单存储未就绪")
    try:
        deleted = await repo.delete_rundown(rundown_id)
    except Exception as exc:
        return RundownMutateResponse(success=False, message=f"删除流程单失败: {exc}", rundown_id=rundown_id)
    if not deleted:
        return RundownMutateResponse(success=False, message=f"流程单 '{rundown_id}' 不存在", rundown_id=rundown_id)

    message = "流程单已删除"
    if _read_config_rundown_id(server) == rundown_id:
        message += "（当前配置仍指向它；重启主播 Agent 后将回退内置默认流程单）"
    return RundownMutateResponse(success=True, message=message, rundown_id=rundown_id)


@router.post("/{rundown_id}/duplicate", response_model=RundownMutateResponse)
async def duplicate_rundown(rundown_id: str, server: ServerDep) -> RundownMutateResponse:
    """复制一份流程单（新 id 自动生成，标题追加"副本"）。"""
    repo = server.repo("rundowns")
    if repo is None:
        return RundownMutateResponse(success=False, message="流程单存储未就绪")
    try:
        source = await repo.get_rundown(rundown_id)
    except Exception as exc:
        return RundownMutateResponse(success=False, message=f"读取源流程单失败: {exc}", rundown_id=rundown_id)
    if source is None:
        return RundownMutateResponse(success=False, message=f"流程单 '{rundown_id}' 不存在", rundown_id=rundown_id)

    new_id = f"{rundown_id}_copy_{uuid4().hex[:8]}"
    source.rundown_id = new_id
    source.title = f"{source.title} 副本"
    try:
        await repo.upsert_rundown(source)
    except Exception as exc:
        return RundownMutateResponse(success=False, message=f"保存副本失败: {exc}", rundown_id=rundown_id)
    return RundownMutateResponse(success=True, message="副本已创建", rundown_id=new_id)


@router.post("/{rundown_id}/activate", response_model=RundownMutateResponse)
async def activate_rundown(rundown_id: str, server: ServerDep) -> RundownMutateResponse:
    """设为当前流程单：先写配置落盘，再对在线主播 Agent 热切运行态。

    顺序固定"先配置、后运行态"：热切失败不回滚配置，把不一致显式告知
    （配置已指向，重启主播 Agent 后生效）。Agent 未启用/无可切换门面时
    维持"只写配置"的降级语义。
    """
    repo = server.repo("rundowns")
    if repo is None:
        return RundownMutateResponse(success=False, message="流程单存储未就绪")
    try:
        exists = await repo.get_rundown(rundown_id)
    except Exception as exc:
        return RundownMutateResponse(success=False, message=f"读取流程单失败: {exc}", rundown_id=rundown_id)
    if exists is None:
        return RundownMutateResponse(success=False, message=f"流程单 '{rundown_id}' 不存在", rundown_id=rundown_id)

    if not server.config_service:
        return RundownMutateResponse(
            success=False, message="配置写入失败: Config service 不可用", rundown_id=rundown_id
        )
    outcome = await apply_config_updates(
        server.config_service,
        resolve_config_dir(server),
        [("agents.agents.streamer.rundown_id", rundown_id)],
    )
    if not outcome.success:
        return RundownMutateResponse(success=False, message=f"配置写入失败: {outcome.message}", rundown_id=rundown_id)

    agent = resolve_streamer_agent(server)
    switch_raw = getattr(agent, "switch_rundown", None) if agent is not None else None
    if not callable(switch_raw):
        return RundownMutateResponse(
            success=True, message="已设为当前流程单，主播 Agent 启动后生效", rundown_id=rundown_id
        )

    try:
        switched, switch_message, _ = await switch_raw(rundown_id)
    except Exception as exc:
        switched, switch_message = False, f"热切流程单异常: {exc}"
    if switched:
        return RundownMutateResponse(success=True, message=switch_message, rundown_id=rundown_id)
    return RundownMutateResponse(
        success=False,
        message=f"{switch_message}；配置已指向，重启主播 Agent 后生效",
        rundown_id=rundown_id,
    )
