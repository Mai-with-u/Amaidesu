"""MaiGO 播中跨端实时工具提供者（``maigo_update_note`` / ``maigo_post_to_group`` / ``maigo_check_messages``）。

将主播与当前主控游戏 Agent 视为同一个人在主屏与副屏间的自然动作：
- ``maigo_update_note``：更新或结案刚才在副屏 QQ 群答应办的事项，结案/暂缓后自动通知原群；
- ``maigo_post_to_group``：播中主动往副屏群聊说一句话（分享进展或求助，由副屏侧按白名单发声）；
- ``maigo_check_messages``：抽空看一眼副屏近期动态与未结案便条清单（只读，不打断主线）。
"""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Callable, ClassVar, Iterable, List, Optional, Sequence, Tuple

from src.modules.logging import get_logger
from src.modules.maigo_sync.agent_view import MaiGOAgentView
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
    "用 maigo_update_note 按编号办理。向委托人追问、汇报、交图都用 reply 回原群，每张图各自附 photo_id；"
    "用 maigo_check_messages 核对每张图的发送结果，全部完成才填 done；"
    "同伴/群友在游戏里或群里明确撤回、叫停这件事时填 deferred 并写明已按对方要求取消，待办里保留便条编号 #N 以便同步；\n"
    "- 收到「[群友提到的想法]」提醒时，属于远低于 SC 与「群里刚答应的事」的轻量点子，完全不必打断主线，也无需汇报结单，顺手觉得有趣再采纳；\n"
    "- 想抽空瞄一眼副屏群聊近况或核对还有哪些未办便条时，调用 maigo_check_messages；\n"
    "- 想让别的端（副屏、B站运营等）在直播之外也知道一件事时，可在常驻的跨端留言板上贴一条留言"
    "（maigo_post_board_message）：留言只是提醒，对方看到后做不做由对方定，不要求回执；"
    "主动分享才按频道使用 maigo_post_to_group。"
)

_UPDATE_NOTE_SPEC = ToolSpec(
    name="update_note",
    description=(
        "更新你在副屏 QQ 群刚答应要办的实时事项进度（填 signal_id、status 与 result，可选附带 photo_id 发图交差）。"
        "status 取值：accepted（准备去办/正在进行）、done（便条里的全部要求都已确认办完）、"
        "deferred（眼下办不了/暂缓，或对方已撤回叫停——在 result 里写明已按对方要求取消）。"
        "核实便条对象或交付记录有误且仍需办理时，填 correct 并在 result 写明更正后的对象与剩余事项，"
        "这会将本场原便条重新置为办理中，不自动发群。"
        "done 和 deferred 结单后按便条设置通知原群。带图的办理请求先投递图片，以返回的状态为准。"
        "reply 直接将 result 和可选 photo_id 发往编号对应的原群，可多次回复，不结单。发图后查 maigo_check_messages，确认 sent 再结单；"
        "若把它记进本场待办，保留便条编号 #N，便于按编号同步。"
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
                "enum": ["accepted", "done", "deferred", "correct", "reply"],
                "description": "当前处置状态：reply=发回原群，correct=更正后继续办理，accepted=正在去办，done=全部要求已确认办完，deferred=暂缓/办不了/对方已撤回叫停（result 写明取消）",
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
    properties["share_photo"] = {
        "type": "boolean",
        "description": "尚未选用途的照片，确认是主动分享时填 true。委托照片按便条编号回复。",
    }
    properties["photo_id"] = {
        "type": "string",
        "description": f"可选：刚拍好且确认构图满意的干净截图短编号（如 {format_photo_id(1)}，来自 maicraft:photograph 或 unlabeled=true 的画面）",
    }
    return ToolSpec(
        name="post_to_group",
        description=(
            "直播或玩游戏期间主动往副屏 QQ 群说一句话：想分享的进展、趣事、想晒的画面或想求助的事都可以说。"
            "QQ 委托用 maigo_update_note 的 reply 回原群。主动分享带 photo_id 时，入队后用 maigo_check_messages 查发送结果。"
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
    description="抽空看一眼副屏 QQ 群/跨端最近半小时的动态，未结案事项和发群回执。pending 待确认，sent 表示 QQ 宿主已发图，accepted 仅表示文字请求已受理，failed 未发成。均不代表对方已读或已收到提醒。",
    parameters_schema={
        "type": "object",
        "properties": {},
    },
    kind="sync",
    provider=MAIGO_PROVIDER_NAME,
)


def _build_post_board_message_spec(roster: Sequence[Tuple[str, str]]) -> ToolSpec:
    """按已缓存的留言板端名册生成贴留言工具说明。

    名册非空时 ``to`` 限定为已登记端标识并附别名清单；名册未拉到时不带 enum，
    提示常见端标识，避免模型以为没有任何可提及的对象。
    """
    if roster:
        roster_text = "；".join(f"{branch_id}（{label}）" if label else branch_id for branch_id, label in roster)
        to_description = f"必填：这条留言指名留给哪些端（端标识数组），已登记的端如下：{roster_text}。只能填上面列出的端标识，不能提及自己"
        to_items: dict = {"type": "string", "enum": [branch_id for branch_id, _ in roster]}
    else:
        to_description = (
            "必填：这条留言指名留给哪些端（端标识数组），如副屏记忆端 maibot、B站运营端等；端标识用小写英文"
        )
        to_items = {"type": "string"}
    return ToolSpec(
        name="post_board_message",
        description=(
            "在常驻的跨端留言板上贴一条留言并指名留给别的端（如副屏、B站运营），"
            "让对方在下次上线或开播时看到。可选附一个链接或一张游戏截图。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "留言正文一句话（说清楚想让对方知道或留意什么）",
                },
                "to": {
                    "type": "array",
                    "items": to_items,
                    "description": to_description,
                },
                "link_url": {
                    "type": "string",
                    "description": "可选：随留言附上的链接地址",
                },
                "link_title": {
                    "type": "string",
                    "description": "可选：链接的标题说明",
                },
                "share_photo": {"type": "boolean", "description": "用途待选的照片，确认是主动分享时填 true。"},
                "photo_id": {
                    "type": "string",
                    "description": f"可选：刚拍好且确认构图满意的干净截图短编号（如 {format_photo_id(1)}，来自 maicraft:photograph 或 unlabeled=true 的画面）",
                },
            },
            "required": ["content", "to"],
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
    """挂接在 ``MaiGOAgentView``（播中视图）之上的播中跨端实时工具提供者（动态跟随当前主控 Agent）。"""

    category: ClassVar[str] = "memory"
    manages_own_lifecycle: ClassVar[bool] = True

    def __init__(
        self,
        agent_view: MaiGOAgentView,
        *,
        lead_agent_provider: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._agent_view = agent_view
        self._lead_agent_provider = lead_agent_provider
        # 频道名录在装配时定稿：播中改配置要重启才生效，这里不追动态刷新
        self._post_to_group_spec = _build_post_to_group_spec(agent_view.group_channels)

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
        # 留言板端名册在每次枚举时现读：启动后台拉到的名册能出现在下一次枚举里
        post_board_spec = _build_post_board_message_spec(self._agent_view.board_roster())
        return [
            replace(_UPDATE_NOTE_SPEC, visible_to=list(visible)),
            replace(self._post_to_group_spec, visible_to=list(visible)),
            replace(_CHECK_MESSAGES_SPEC, visible_to=list(visible)),
            replace(post_board_spec, visible_to=list(visible)),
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
                if status not in ("accepted", "done", "deferred", "correct", "reply"):
                    return _fail_result(tool_name, "status 仅支持 accepted / done / deferred / correct / reply")
                result_text = str(args.get("result") or "").strip()
                photo_id = str(args.get("photo_id") or "").strip()
                res = await self._agent_view.update_live_signal(
                    sig_id, status=status, result=result_text, photo_id=photo_id
                )
                if not res.get("ok"):
                    return _fail_result(
                        tool_name, str(res.get("error") or "更新跨端便条失败"), business=bool(res.get("business"))
                    )
                return _ok_result(tool_name, res)

            if action_name == "post_to_group":
                content = str(args.get("content") or "").strip()
                if not content:
                    return _fail_result(tool_name, "content 不能为空")
                photo_id = str(args.get("photo_id") or "").strip()
                channel_id = str(args.get("group") or "").strip()
                channels = self._agent_view.group_channels
                group_target = ""
                if channel_id:
                    # 频道别名由名录换成真实群标识；查不到就当场拒收，不能让它以为发出去了
                    group_target = self._agent_view.resolve_group_target(channel_id) or ""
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
                if photo_id and args.get("share_photo") is True:
                    self._agent_view.photo_buffer.bind(photo_id, 0)
                res = await self._agent_view.post_to_group(
                    content=content, group_target=group_target, photo_id=photo_id
                )
                if not res.get("ok"):
                    return _fail_result(
                        tool_name,
                        str(res.get("error") or "往副屏群聊发消息失败"),
                        business=bool(res.get("business", False)),
                    )
                return _ok_result(tool_name, res)

            if action_name == "check_messages":
                res = await self._agent_view.check_cross_branch_messages()
                if not res.get("ok"):
                    return _fail_result(tool_name, str(res.get("error") or "查看副屏动态失败"), business=False)
                return _ok_result(tool_name, res)

            if action_name == "post_board_message":
                content = str(args.get("content") or "").strip()
                if not content:
                    return _fail_result(tool_name, "content 不能为空")
                raw_to = args.get("to")
                to_list = [str(item).strip() for item in raw_to] if isinstance(raw_to, list) else []
                to_list = [item for item in to_list if item]
                if not to_list:
                    return _fail_result(tool_name, "to 必须是非空的端标识数组")
                own_branch = self._agent_view.branch_id
                if own_branch and any(item.lower() == own_branch for item in to_list):
                    return _fail_result(tool_name, "留言不能提及自己，请只填其他端的标识")
                roster = dict(self._agent_view.board_roster())
                if roster:
                    unknown = [item for item in to_list if item.lower() not in roster]
                    if unknown:
                        known = "、".join(roster.keys())
                        return _fail_result(
                            tool_name,
                            f"没有登记为 {('、'.join(unknown))} 的端，已登记的端：{known}",
                        )
                photo_id = str(args.get("photo_id") or "").strip()
                if photo_id and args.get("share_photo") is True:
                    self._agent_view.photo_buffer.bind(photo_id, 0)
                res = await self._agent_view.post_board_message(
                    content=content,
                    targets=to_list,
                    link_url=str(args.get("link_url") or "").strip(),
                    link_title=str(args.get("link_title") or "").strip(),
                    photo_id=photo_id,
                )
                if not res.get("ok"):
                    return _fail_result(
                        tool_name,
                        str(res.get("error") or "贴留言板留言失败"),
                        business=bool(res.get("business", False)),
                    )
                return _ok_result(tool_name, res)

            return _fail_result(tool_name, f"未知的 MaiGO 工具: {tool_name}")
        except Exception as exc:  # noqa: BLE001 - 工具执行严禁向 LLM 循环抛未捕获异常
            logger.warning(f"执行 MaiGO 工具 {tool_name} 异常: {exc}", exc_info=True)
            return _fail_result(tool_name, f"执行失败：{exc}", business=False)
