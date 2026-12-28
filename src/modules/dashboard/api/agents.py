"""
Agent 控制 API（运行态观测 + 框架级控制端点）

- GET  /api/v1/agents                  -> 已注册 Agent 列表（运行态 + enabled 配置态）
- GET  /api/v1/agents/lead             -> 动态主从当前状态快照
- POST /api/v1/agents/lead             -> 动态主从人工切换（auto / streamer / 候选游戏名）
- POST /api/v1/agents/lead/suggest     -> 建议通道（向主控方转达非强杀建议，不建委派记录不打断）
- GET  /api/v1/agents/{name}/state     -> 单个 Agent 运行状态
- GET  /api/v1/agents/{name}/memo      -> Agent 备忘录/待办快照（纯只读观测）
- POST /api/v1/agents/{name}/control   -> 框架级控制（pause/resume/shutdown/restart）
- POST /api/v1/agents/{name}/prompt    -> 递话（运营提醒/插话：纯文本留言，不派新任务）
- POST /api/v1/agents/{name}/delegate  -> 运营直派（派新任务，登记委派记录，任务卡可见）
- POST /api/v1/agents/{name}/tasks/{task_id}/cancel -> 硬取消（先停手 + 强制清理 + 通知停手）
- POST /api/v1/agents/{name}/stop   -> 急停（停掉所有在跑目标 + 注入叫停理由，默认不撤委派单）

数据源：``DashboardServer.agent_control``（AgentControl 直调接口，构造时由
agent_manager 生成）。enabled 标记读 agents.toml ``[agents].enabled`` 名单
（与组件管理 API 同源）。

动作语义：pause/resume 即时生效且不要求确认；shutdown（停机）与 restart
（停用后经 enable_agent 同一构造路径重建并启动）属高风险动作，缺
``confirm=true`` 时以 400 拒绝并附中文风险说明。未知动作 400，未知
Agent 404。
"""

from typing import TYPE_CHECKING, Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from src.modules.dashboard.dependencies import get_dashboard_server, server_component
from src.modules.dashboard.schemas.agent import (
    AgentCancelTaskRequest,
    AgentCancelTaskResponse,
    AgentControlAction,
    AgentControlRequest,
    AgentControlResponse,
    AgentDelegateRequest,
    AgentDelegateResponse,
    AgentListResponse,
    AgentMemoResponse,
    AgentPromptRequest,
    AgentPromptResponse,
    AgentStateResponse,
    AgentStopRequest,
    AgentStopResponse,
    AgentSummary,
    LeadStateResponse,
    LeadSuggestRequest,
    LeadSuggestResponse,
    LeadSwitchRequest,
    MemoTodoItem,
)
from src.modules.dashboard.utils.component_helper import config_dir, read_toml_dict
from src.modules.logging import get_logger

if TYPE_CHECKING:
    from src.modules.agents.control import AgentControl
    from src.modules.agents.lead import LeadCoordinator
    from src.modules.agents.manager import AgentManager
    from src.modules.dashboard.server import DashboardServer

logger = get_logger("DashboardAgentsAPI")

router = APIRouter()

# 类型别名，用于依赖注入
ServerDep = Annotated["DashboardServer", Depends(get_dashboard_server)]

# 高风险动作（停机 / 重建）：缺显式确认时拒绝执行。
_RISKY_ACTIONS = (AgentControlAction.SHUTDOWN, AgentControlAction.RESTART)

# 组件访问声明：控制接口必需 AgentControl；AgentManager 仅备忘录/重建需要
# （descriptions 与 rebuild 数据源），名册列表缺失时按空描述降级
AgentControlDep = Annotated[
    "AgentControl",
    Depends(server_component("agent_control", missing_detail="AgentManager 未注入，Agent 控制 API 不可用")),
]
AgentManagerDep = Annotated[Optional["AgentManager"], Depends(server_component("agent_manager", required=False))]
LeadCoordinatorDep = Annotated[
    "LeadCoordinator",
    Depends(server_component("lead_coordinator", missing_detail="LeadCoordinator 未注入，动态主从控制接口不可用")),
]


def _read_enabled_names(server: "DashboardServer") -> List[str]:
    """读 agents.toml ``[agents].enabled`` 名单（不可用时按空名单兜底）。"""
    try:
        doc = read_toml_dict(config_dir(server) / "agents.toml")
        agents_section = doc.get("agents")
        raw = agents_section.get("enabled") if isinstance(agents_section, dict) else None
        if isinstance(raw, list):
            return [n for n in raw if isinstance(n, str)]
    except Exception as exc:  # noqa: BLE001 - 只读边界：配置不可用按空名单
        logger.debug(f"读取 agents.toml enabled 名单失败，按空名单处理: {exc}")
    return []


@router.get("", response_model=AgentListResponse, summary="列出已注册 Agent（运行态 + enabled 配置态）")
async def list_agents(server: ServerDep, control: AgentControlDep, manager: AgentManagerDep) -> AgentListResponse:
    """Agent 运行名册全量视图：每项含状态、心跳、存活、重启计数与 enabled 标记。"""
    enabled_names = set(_read_enabled_names(server))
    descriptions = manager.descriptions if manager is not None else {}
    items: List[AgentSummary] = []
    for name in control.list_agents():
        info = control.state_of(name)
        if info is None:
            continue
        items.append(
            AgentSummary(
                name=name,
                description=descriptions.get(name, ""),
                state=str(info["state"]),
                heartbeat_ms=int(info["heartbeat_ms"]),
                is_alive=bool(info["is_alive"]),
                restart_count=int(info["restart_count"]),
                enabled=name in enabled_names,
            )
        )
    return AgentListResponse(agents=items)


@router.get("/lead", response_model=LeadStateResponse, summary="查询动态主从当前状态")
async def get_lead_state(coordinator: LeadCoordinatorDep) -> LeadStateResponse:
    """返回当前主控模式、主控者、人工覆盖策略与自主领航候选列表。"""
    snap = coordinator.snapshot()
    return LeadStateResponse(**snap.model_dump())


@router.post("/lead", response_model=LeadStateResponse, summary="切换动态主从模式（auto / streamer / 候选游戏名）")
async def switch_lead_state(request: LeadSwitchRequest, coordinator: LeadCoordinatorDep) -> LeadStateResponse:
    """设置人工覆盖目标并立即执行对应交权或收权，返回最新主从状态快照。

    - 无效目标（不在 auto / streamer / 自主候选名单）返回 400；
    - 目标暂未就绪、拒收或动态主从未启用返回 409；
    - LeadCoordinator 未注入返回 503。
    """
    reason = (request.reason or "").strip() or "manual_override"
    try:
        snap = await coordinator.set_override(request.target, reason=reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return LeadStateResponse(**snap.model_dump())


@router.post("/lead/suggest", response_model=LeadSuggestResponse, summary="建议通道：向主控方转达一条非强杀建议")
async def suggest_to_lead(request: LeadSuggestRequest, coordinator: LeadCoordinatorDep) -> LeadSuggestResponse:
    """转达一条非强杀建议给当前主控方（不建委派记录、不打断在跑目标）。

    与 ``POST /{name}/delegate`` 的区别：委派是派新任务并登记委派记录；建议只把内容
    转达给当前主控方自行取舍，不强杀、不干预其执行。``target`` 缺省时转给当前
    主控游戏 Agent。业务结果（含 accepted=false 的拒收）一律 200 返回，由前端
    拿回执渲染；LeadCoordinator 未注入 503。
    """
    result = await coordinator.send_suggestion(
        request.content,
        target=request.target or None,
        source="operator",
    )
    return LeadSuggestResponse(
        accepted=bool(result.get("accepted", False)),
        target=str(result.get("target", "")),
        lead_agent=str(result.get("lead_agent", "")),
        reason=str(result.get("reason", "")),
    )


@router.get("/{name}/state", response_model=AgentStateResponse, summary="查询单个 Agent 运行状态")
async def get_agent_state(
    name: str, server: ServerDep, control: AgentControlDep, manager: AgentManagerDep
) -> AgentStateResponse:
    """单个 Agent 的 state / heartbeat_ms / is_alive / restart_count。"""
    info = control.state_of(name)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Agent 不存在: {name}")
    descriptions = manager.descriptions if manager is not None else {}
    return AgentStateResponse(
        name=name,
        description=descriptions.get(name, ""),
        state=str(info["state"]),
        heartbeat_ms=int(info["heartbeat_ms"]),
        is_alive=bool(info["is_alive"]),
        restart_count=int(info["restart_count"]),
    )


@router.get("/{name}/memo", response_model=AgentMemoResponse, summary="查询 Agent 备忘录/待办快照（只读）")
async def get_agent_memo(
    name: str,
    server: ServerDep,
    manager: Annotated[
        "AgentManager",
        Depends(server_component("agent_manager", missing_detail="AgentManager 未注入，备忘录快照不可用")),
    ],  # noqa: B008
) -> AgentMemoResponse:
    """Agent 的工作笔记快照（纯观测，无任何写端点）。

    - minecraft：待办/工作笔记/近期上报三元组（``{notebook, todos, reports}``）

    AgentManager 未注入 503；Agent 不存在或该 Agent 不提供备忘录快照 404
    （主播的记忆已改为数据库记忆表，不提供本快照）。
    """
    agent = manager.get_agent_by_name(name)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent 不存在: {name}")
    snapshot_fn = getattr(agent, "memo_snapshot", None)
    if not callable(snapshot_fn):
        raise HTTPException(status_code=404, detail=f"Agent {name} 不提供备忘录快照")
    data = snapshot_fn()
    todos = data.get("todos")
    reports = data.get("reports")
    return AgentMemoResponse(
        name=name,
        notebook=str(data.get("notebook", "")),
        todos=[MemoTodoItem(**t) for t in todos] if todos is not None else None,
        reports=list(reports) if reports is not None else None,
        notebook_from_last_session=bool(data.get("notebook_from_last_session", False)),
        notebook_write_count=int(data.get("notebook_write_count", 0)),
        notebook_updated_at_ms=int(data.get("notebook_updated_at_ms", 0)),
        pinned_rules=[str(rule) for rule in data.get("pinned_rules") or []],
        session_rules=[str(rule) for rule in data.get("session_rules") or []],
        pending_escalation=data.get("pending_escalation"),
    )


@router.post(
    "/{name}/control", response_model=AgentControlResponse, summary="框架级控制（pause/resume/shutdown/restart）"
)
async def control_agent(
    name: str,
    request: AgentControlRequest,
    server: ServerDep,
    control: AgentControlDep,
    manager: AgentManagerDep,
) -> AgentControlResponse:
    """对指定 Agent 执行框架级控制动作。

    - pause / resume：即时生效，不要求 confirm
    - shutdown / restart：高风险（停机 / 停用后经统一构造路径重建），缺
      ``confirm=true`` 时 400 并附中文风险说明，确认受理返回 202
    - restart 走 ``AgentManager.rebuild``（与守护自愈同一重建路径，重启
      计数跨实例继承 +1）

    未知动作 400；Agent 不在名册 404；动作执行失败 500。
    """
    try:
        action = AgentControlAction(request.action)
    except ValueError as exc:
        valid = "/".join(a.value for a in AgentControlAction)
        raise HTTPException(status_code=400, detail=f"未知控制动作: {request.action}（可选: {valid}）") from exc
    if control.state_of(name) is None:
        raise HTTPException(status_code=404, detail=f"Agent 不存在: {name}")
    if action in _RISKY_ACTIONS and not request.confirm:
        risk = (
            "停机后该 Agent 不再响应（需重新启用才能恢复）"
            if action is AgentControlAction.SHUTDOWN
            else "重建会停止当前实例并按启用配置重新构造启动"
        )
        raise HTTPException(
            status_code=400,
            detail=f"{action.value} 是高风险动作（{risk}）。如确认执行，请携带 confirm: true 重新提交。",
        )

    if action is AgentControlAction.PAUSE:
        ok = await control.pause(name)
        action_text = "已暂停"
    elif action is AgentControlAction.RESUME:
        ok = await control.resume(name)
        action_text = "已恢复"
    elif action is AgentControlAction.SHUTDOWN:
        ok = await control.shutdown(name)
        action_text = "已停机"
    else:
        if manager is None:
            raise HTTPException(status_code=503, detail="AgentManager 未注入，restart 不可用")
        ok = await manager.rebuild(name)
        action_text = "已重建并启动"

    if not ok:
        raise HTTPException(status_code=500, detail=f"Agent {name} 执行 {action.value} 失败")
    info = control.state_of(name)
    payload = AgentControlResponse(
        success=True,
        action=action.value,
        name=name,
        message=f"Agent {name} {action_text}",
        state=str(info["state"]) if info else None,
    )
    if action in _RISKY_ACTIONS:
        # 破坏性动作为受理语义（停机/重建异步落地），返回 202；响应体与 200 同形
        return JSONResponse(status_code=202, content=payload.model_dump(mode="json"))
    return payload


@router.post("/{name}/prompt", response_model=AgentPromptResponse, summary="向 Agent 递话（运营提醒/插话）")
async def prompt_agent(
    name: str, request: AgentPromptRequest, server: ServerDep, control: AgentControlDep
) -> AgentPromptResponse:
    """给指定 Agent 发纯文本留言（不派新任务、不进委派记录）。

    source 固定记 "operator"（运营通道）。目标执行中的任务下一步吸收，
    挂起中的被唤醒重新判断。Agent 不在名册 404；目标拒收（未实现消化
    通道或留言队列已满）409。
    """
    result = await control.prompt(name, request.content, source="operator")
    if not result["ok"]:
        code = 404 if result["error"] == "not_found" else 409
        raise HTTPException(status_code=code, detail=result["message"])
    return AgentPromptResponse(delivered=bool(result["delivered"]))


@router.post(
    "/{name}/tasks/{task_id}/cancel",
    response_model=AgentCancelTaskResponse,
    summary="硬取消 Agent 的任务（先停手 + 强制清理 + 通知停手）",
)
async def cancel_agent_task(
    name: str,
    task_id: str,
    server: ServerDep,
    control: AgentControlDep,
    request: Optional[AgentCancelTaskRequest] = None,
) -> AgentCancelTaskResponse:
    """强制取消指定任务：先让执行 Agent 直连停手，再清委派追踪 + 记录写 cancelled + 注入停手通知。

    取消经执行 Agent 写记录（单写者规则）。``reason`` 非空时原文附进停手通知。
    source 固定记 "operator"。Agent 不在名册、任务未知或已终态 → 404。
    """
    reason = request.reason if request is not None else ""
    result = await control.cancel_task(name, task_id, source="operator", reason=reason)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result["message"])
    return AgentCancelTaskResponse(cancelled=True)


@router.post("/{name}/resume-actions", summary="解除急停，重新查看现场后继续")
async def resume_agent_actions(name: str, control: AgentControlDep) -> dict:
    if not await control.resume_actions(name):
        raise HTTPException(status_code=409, detail="没有可以解除的急停")
    return {"resumed": True}


@router.post(
    "/{name}/stop",
    response_model=AgentStopResponse,
    response_model_exclude_none=True,
    summary="急停 Agent（停掉所有在跑目标 + 注入叫停理由，默认不撤委派单）",
)
async def stop_agent(
    name: str, request: AgentStopRequest, server: ServerDep, control: AgentControlDep
) -> AgentStopResponse:
    """急停指定 Agent：停掉当前所有在跑目标并注入叫停理由（理由原文转给执行 Agent）。

    默认只停手不撤委派单；``cancel_delegations`` 为真时连委派单一起撤。
    Agent 不在名册 404；目标不支持急停 409。
    """
    result = await control.stop_actions(name, request.reason, cancel_delegations=request.cancel_delegations)
    if not result["ok"]:
        code = 404 if result["error"] == "agent_not_found" else 409
        raise HTTPException(status_code=code, detail=result["message"])
    return AgentStopResponse(**{k: v for k, v in result.items() if k != "ok"})


@router.post(
    "/{name}/delegate",
    response_model=AgentDelegateResponse,
    summary="运营直派任务（派新活，登记委派记录）",
)
async def delegate_to_agent(
    name: str, request: AgentDelegateRequest, server: ServerDep, control: AgentControlDep
) -> AgentDelegateResponse:
    """给指定 Agent 派一项新工作（与 LLM 工具委派同一份委派记录，任务卡可见）。

    发起方记 "operator"、source 记 "agent"（执行 Agent 是记录的唯一写入点）。
    受理回执 200 {accepted, task_id, executor, queued, queue_position}（目标忙时排进
    委派队列，queued 为真）；Agent 不在名册 404；目标拒收或队列满员 409；任务基建未装配 503。
    """
    result = await control.delegate(name, request.instruction)
    if not result["ok"]:
        code = {"not_found": 404, "refused": 409, "no_task_records": 503, "game_in_lead": 409}.get(result["error"], 500)
        raise HTTPException(status_code=code, detail=result["message"])
    return AgentDelegateResponse(
        accepted=bool(result["accepted"]),
        task_id=str(result["task_id"]),
        executor=str(result["executor"]),
        queued=bool(result.get("queued", False)),
        queue_position=int(result.get("queue_position", 0)),
    )
