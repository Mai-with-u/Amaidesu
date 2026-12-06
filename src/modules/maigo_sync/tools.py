"""MaiGO 播中跨端实时工具提供者（``maigo_update_note`` / ``maigo_post_to_group`` / ``maigo_check_messages``）。

将主播与当前主控游戏 Agent 视为同一个人在主屏与副屏间的自然动作：
- ``maigo_update_note``：更新或结案刚才在副屏 QQ 群答应办的事项，结案/暂缓后自动通知原群；
- ``maigo_post_to_group``：播中主动往副屏群聊说一句话（分享进展或求助，由副屏侧按白名单发声）；
- ``maigo_check_messages``：抽空看一眼副屏近期动态与未结案便条清单（只读，不打断主线）。
"""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Callable, ClassVar, Iterable, List, Optional, Sequence

from src.modules.logging import get_logger
from src.modules.maigo_sync.bridge import MaiGOBridge
from src.modules.maigo_sync.config_schema import GroupChannelConfig
from src.modules.maigo_sync.photo_buffer import format_photo_id
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider

__all__ = ["MAIGO_PROVIDER_NAME", "MaiGOToolProvider"]

logger = get_logger("MaiGOTools")

MAIGO_PROVIDER_NAME = "maigo"

_MAIGO_GUIDE = (
    "你此刻在主屏直播/玩游戏，同时副屏挂着 QQ 群，两边是同一个人。\n"
    "- 收到「[群里刚答应的事 #N]」提醒时，不必打断手上危险动作，腾出手尽快顺手办好；"
    "开始去办、办完或暂时办不了时调用 maigo_update_note 更新状态（填 done 或 deferred 会自动把结果回传给原群，必要时可附带 photo_id 一起发图交差）；\n"
    "- 收到「[群友提到的想法]」提醒时，属于远低于 SC 与「群里刚答应的事」的轻量点子，完全不必打断主线，也无需汇报结单，顺手觉得有趣再采纳；\n"
    "- 游戏里有值得晒给群友看的成果、建筑、载具或容器库存时，可先用 maicraft:photograph 拍一张干净无标注截图，"
    "看清画面构图满意后再带着返回的 photo_id 调用 maigo_post_to_group 发到群里（群里会先发图再紧跟配文；克制晒图，不刷屏）；\n"
    "- 想抽空瞄一眼副屏群聊近况或核对还有哪些未办便条时，调用 maigo_check_messages。"
)

_UPDATE_NOTE_SPEC = ToolSpec(
    name="update_note",
    description=(
        "更新你在副屏 QQ 群刚答应要办的实时事项进度（填 signal_id、status 与 result，可选附带 photo_id 发图交差）。"
        "status 取值：accepted（准备去办/正在办）、done（已经办完）、deferred（眼下办不了先延后）。"
        "填 done 或 deferred 后会自动顺手把结果（及附带的游戏截图）同步回原群告诉对方。"
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "signal_id": {
                "type": "integer",
                "description": "提醒里附带的便条编号（如 [群里刚答应的事 #12] 里的 12）",
            },
            "status": {
                "type": "string",
                "enum": ["accepted", "done", "deferred"],
                "description": "当前处置状态：accepted=正在去办，done=已办完，deferred=眼下办不了/暂缓",
            },
            "result": {
                "type": "string",
                "description": "一句真实简明的结果或原因（如「已经舀了一桶水放进营地 AE 终端」「现在在下界，回营地再放」）",
            },
            "photo_id": {
                "type": "string",
                "description": f"可选：刚用 maicraft:photograph 或无标注拍图获得的短编号（如 {format_photo_id(1)}），附带把这张干净游戏截图发回原群",
            },
        },
        "required": ["signal_id", "status"],
    },
    kind="sync",
    provider=MAIGO_PROVIDER_NAME,
)


def _build_post_to_group_spec(channels: Sequence[GroupChannelConfig]) -> ToolSpec:
    """按已登记的频道名录生成主动发群工具说明。

    名录里的真实群标识只在配置里，直播端看到的是别名与用途；名录为空时干脆不暴露
    ``group`` 参数，避免它以为还能挑群而传一个注定发不出去的群名。
    """
    properties: dict = {
        "content": {
            "type": "string",
            "description": "想跟群里说的内容要点或晒图配文（自然口语，不含私密信息或账号）",
        },
    }
    required_fields = ["content"]
    if channels:
        roster = "；".join(f"{c.id}（{c.purpose}）" if c.purpose else c.id for c in channels)
        multi = len(channels) > 1
        if multi:
            required_fields.append("group")
        properties["group"] = {
            "type": "string",
            "enum": [c.id for c in channels],
            "description": (
                f"{'必填' if multi else '可选'}：发往哪个频道，按内容性质挑，别名与用途如下：{roster}。"
                + (
                    "只能填上面列出的别名，不要写群名，禁止留空以免发错群"
                    if multi
                    else "只能填上面列出的别名，不要写群名；留空则发往已登记的唯一频道"
                )
            ),
        }
    properties["photo_id"] = {
        "type": "string",
        "description": f"可选：刚拍好且确认构图满意的干净截图短编号（如 {format_photo_id(1)}，来自 maicraft:photograph 或 unlabeled=true 的画面）",
    }
    return ToolSpec(
        name="post_to_group",
        description=(
            "直播或玩游戏期间主动往副屏 QQ 群说一句话（例如做出稀有物品跟群友显摆、"
            "遇到卡点向能帮忙的人求助、或晒刚拍好的游戏截图）。"
            "附带 photo_id 时会先把干净游戏截图发到群里，紧接着发自然配文。请克制使用，不要连续刷屏。"
        ),
        parameters_schema={
            "type": "object",
            "properties": properties,
            "required": required_fields,
        },
        kind="sync",
        provider=MAIGO_PROVIDER_NAME,
    )


_CHECK_MESSAGES_SPEC = ToolSpec(
    name="check_messages",
    description="抽空看一眼副屏 QQ 群/跨端最近半小时的动态，以及你刚答应还没结案的事项清单（只读）。",
    parameters_schema={
        "type": "object",
        "properties": {},
    },
    kind="sync",
    provider=MAIGO_PROVIDER_NAME,
)


def _ok_result(tool_name: str, payload: dict) -> ToolExecutionResult:
    """将结构化成功字典序列化为可读 JSON 文本并附带结构化字段。"""
    return ToolExecutionResult(
        tool_name=tool_name,
        success=True,
        content=json.dumps(payload, ensure_ascii=False),
        structured_content=payload,
    )


def _fail_result(tool_name: str, message: str, *, business: bool = True) -> ToolExecutionResult:
    """构造业务拒收或执行失败结果（业务拒收不计入工具健康剔除）。"""
    return ToolExecutionResult(
        tool_name=tool_name,
        success=False,
        error_message=message,
        failure_kind="business" if business else "execution",
    )


class MaiGOToolProvider(BaseToolProvider):
    """挂接在 ``MaiGOBridge`` 之上的播中跨端实时工具提供者（动态跟随当前主控 Agent）。"""

    category: ClassVar[str] = "memory"
    manages_own_lifecycle: ClassVar[bool] = True

    def __init__(
        self,
        bridge: MaiGOBridge,
        *,
        lead_agent_provider: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._bridge = bridge
        self._lead_agent_provider = lead_agent_provider
        # 频道名录在装配时定稿：播中改配置要重启才生效，这里不追动态刷新
        self._post_to_group_spec = _build_post_to_group_spec(bridge.group_channels)

    @property
    def name(self) -> str:
        return MAIGO_PROVIDER_NAME

    def _visible_agents(self) -> List[str]:
        """主播恒可见；处于游戏自主主控态时同步向当前领航游戏 Agent 开放，确保手头前线能直接结单或发群。"""
        agents = ["streamer"]
        if callable(self._lead_agent_provider):
            try:
                lead = (self._lead_agent_provider() or "").strip()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"查询当前主控 Agent 失败（MaiGO 工具仅对主播可见）: {exc}")
                lead = ""
            if lead and lead not in agents:
                agents.append(lead)
        return agents

    def list_tools(self) -> Iterable[ToolSpec]:
        visible = self._visible_agents()
        return [
            replace(_UPDATE_NOTE_SPEC, visible_to=list(visible)),
            replace(self._post_to_group_spec, visible_to=list(visible)),
            replace(_CHECK_MESSAGES_SPEC, visible_to=list(visible)),
        ]

    def guide_for(self, agent_name: str) -> str:
        if agent_name in self._visible_agents():
            return _MAIGO_GUIDE
        return ""

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        """分发执行跨端结单、主动发群与查看副屏动态，全路径异常兜底不抛异常。"""
        args = invocation.arguments if isinstance(invocation.arguments, dict) else {}
        tool_name = invocation.tool_name
        action_name = tool_name.removeprefix(f"{MAIGO_PROVIDER_NAME}_")
        try:
            if action_name == "update_note":
                raw_id = args.get("signal_id")
                try:
                    sig_id = int(raw_id)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return _fail_result(tool_name, "signal_id 必须是整数便条编号")
                status = str(args.get("status") or "").strip().lower()
                if status not in ("accepted", "done", "deferred"):
                    return _fail_result(tool_name, "status 仅支持 accepted / done / deferred")
                result_text = str(args.get("result") or "").strip()
                photo_id = str(args.get("photo_id") or "").strip()
                res = await self._bridge.update_live_signal(
                    sig_id, status=status, result=result_text, photo_id=photo_id
                )
                if not res.get("ok"):
                    return _fail_result(tool_name, str(res.get("error") or "更新跨端便条失败"), business=False)
                return _ok_result(tool_name, res)

            if action_name == "post_to_group":
                content = str(args.get("content") or "").strip()
                if not content:
                    return _fail_result(tool_name, "content 不能为空")
                photo_id = str(args.get("photo_id") or "").strip()
                channel_id = str(args.get("group") or "").strip()
                channels = self._bridge.group_channels
                group_target = ""
                if channel_id:
                    # 频道别名由名录换成真实群标识；查不到就当场拒收，不能让它以为发出去了
                    group_target = self._bridge.resolve_group_target(channel_id) or ""
                    if not group_target:
                        known = "、".join(c.id for c in channels) or "（未登记任何频道）"
                        return _fail_result(
                            tool_name,
                            f"没有名为 {channel_id} 的频道，已登记的频道：{known}",
                        )
                elif len(channels) > 1:
                    # 多频道配置下不允许省略 group，避免副屏误路由到开发群等非预期频道
                    known = "、".join(c.id for c in channels)
                    return _fail_result(
                        tool_name,
                        f"当前登记了多个群频道，请显式填写 group 别名（可选：{known}），不能留空",
                    )
                elif len(channels) == 1:
                    group_target = channels[0].target
                res = await self._bridge.post_to_group(content=content, group_target=group_target, photo_id=photo_id)
                if not res.get("ok"):
                    return _fail_result(
                        tool_name,
                        str(res.get("error") or "往副屏群聊发消息失败"),
                        business=bool(res.get("business", False)),
                    )
                return _ok_result(tool_name, res)

            if action_name == "check_messages":
                res = await self._bridge.check_cross_branch_messages()
                if not res.get("ok"):
                    return _fail_result(tool_name, str(res.get("error") or "查看副屏动态失败"), business=False)
                return _ok_result(tool_name, res)

            return _fail_result(tool_name, f"未知的 MaiGO 工具: {tool_name}")
        except Exception as exc:  # noqa: BLE001 - 工具执行严禁向 LLM 循环抛未捕获异常
            logger.warning(f"执行 MaiGO 工具 {tool_name} 异常: {exc}", exc_info=True)
            return _fail_result(tool_name, f"执行失败：{exc}", business=False)
