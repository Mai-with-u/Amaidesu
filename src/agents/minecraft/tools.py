"""MinecraftAgent 局部工具（minecraft_report / minecraft_todo /
minecraft_notebook / minecraft_get_work_log / minecraft_glance /
minecraft_chat_send / minecraft_context_recall）

工具归属约定（text_adv 同构）：
- 局部工具（minecraft_todo / minecraft_notebook）= Agent 自己 LLM 用，驱动 ReAct 循环
  ——全量读写文档，无 id
- 对外工作文档读取（minecraft_get_work_log）= 主播经 ToolRegistry 调，只读——叙事素材通道
- 主播看一眼（minecraft_glance）= 主播经 ToolRegistry 调，只读——你当前状态与周边的精简叙事视图，
  代替原始观察（原始观察的几何与证据是给游戏 Agent 规划用的）
- 主播直发游戏公屏（minecraft_chat_send）= 主播经 ToolRegistry 调——把主播拟好的一句话
  经本 Agent 的 chat 能力执行器直接发进游戏公屏（只执行动作，不进本 Agent 的
  ReAct 决策循环）；仅文本输出，永不扩展为游戏内动作
- 跨 Agent 派活走框架委派原语（framework_delegate；原 minecraft_send_prompt
  已退役，职能并入 Agent 的接收委派入口）——主播是玩家 Agent 的用户：
  派发/调整任务、回答问题、补充要求；系统不代写 todo（目标分解是 LLM 用
  minecraft_todo 自己做的事）
- 局部上报（minecraft_report）= 玩家 Agent LLM 用：向主播交付总结（delivery）/
  升级决策（escalation）——玩家→主播唯一发声出口
- 历史查询（minecraft_context_recall）供游戏 Agent 按编号或关键词取回原文。
- provider="minecraft"（来源溯源：提供者=游戏 Agent 名全称，禁缩写）

对外全名由 ``ToolSpec.full_name`` 派生（``minecraft_<工具名>``，provider 即模块名），
工具名里不手写前缀。

全量读写设计（对齐内部 todo 工具 todowrite / edit 模式）：
- read：返回当前文档全文
- write：提交新文档全文（覆盖），无 id、无增删改查逐条 API
- LLM 拿 read 全文 → 改 → write 覆盖 = 批量修改
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, ClassVar, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from src.modules.agents.game_tools import GameToolProvider, business_fail_result, run_dict_tool
from src.modules.llm.context_meter import SECTION_SKILLS
from src.modules.logging import get_logger
from src.modules.mcp.provider import McpToolProvider
from src.modules.skills import SKILL_TOOL_NAME
from src.modules.tools.models import (
    ToolExecutionResult,
    ToolSpec,
)
from src.modules.types.game_save import GameSave
from src.modules.types.game_situation import GameSituation

from .maicraft import GOAL, MaicraftReply, goal_ref_of_task, goal_run_of, goal_status_of
from .problem_feedback import INTENT_MAX_CHARS, OBSERVED_MAX_CHARS, VALID_KINDS
from .skill_support import (
    LEARNED_SKILL_MAX_CONTENT_CHARS,
    LEARNED_SKILL_MAX_PER_SCOPE,
    LEARNED_SKILL_MAX_TRIGGER_CHARS,
)
from .state import MAX_NOTEBOOK_CHARS, MAX_PINNED_RULES, MAX_RULE_CHARS, MinecraftAgentState
from .work_log_snapshot import RESTORED_TODOS_NOTICE, unavailable_snapshot

logger = get_logger("MinecraftTools")

# 提供者标识统一来源（ToolSpec.provider / 追溯用），避免字面量重复
PROVIDER_NAME = "minecraft"

# 工具清单使用说明（给主播的玩法）：Minecraft 是委派型游戏——主播交代目标，游戏里的
# 身体自己拆解动手、做完或卡住再上报；主播只拿两件只读工具看现场与工作文档。
STREAMER_GUIDE = (
    "Minecraft 是委派型游戏：交代一个目标（framework_delegate）就是安排主播在游戏里开始做一件事，"
    "游戏里的你自己拆解、动手，做完或卡住再以游戏记录上报；同一件事中途补要求用 framework_prompt，"
    "换做别的事或按短编号结单、搁下、撤单用 framework_delegate / framework_task_settle。"
    "想看一眼现场（自身状态、背包、身边的生物与设施）用 minecraft_glance；"
    "想看待办、笔记和近期上报用 minecraft_get_work_log。"
    "要在游戏公屏上以她的名义说一句话（回应游戏里的玩家、打招呼这类），"
    "用 minecraft_chat_send 直接发送，这句话直连发送、不占用她手上的活；"
    "要她在游戏里做什么仍走委派。"
    "工作文档里笔记正文后面带着一段现查的当前状态快照（位置、装备、背包、血量）："
    "背包存量、装备、位置以快照为准，笔记正文里的同类数字只是当时记下的历史，别当现状念。"
    "速览里的 creatures 记着同伴（自己的生物、起过名的生物）此刻怎样：写着已死的就是死了，"
    "别再跟她说话、别再说她在身后；墓碑写着谁的就是谁的，不是陌生人。"
    "速览里的 self_account 是你在游戏里的账号名：聊天、死亡播报、玩家列表里出现这个名字说的就是你自己，不是另一个玩家。"
    # 记地点：观众或玩家说"记一下传送门坐标" -> 交给游戏里用 remember 记成命名地点 -> 当场先答应 ->
    # 看到"已把「名字」记在"的回报才说记好了。这一笔按存档写进游戏存盘，她自己的记忆留不住一串坐标。
    "观众或游戏里的玩家让你记一下某个地方在哪、记下坐标时，交给游戏里去记："
    "手上没事用 framework_delegate；手上的事没做完就用 framework_prompt 补一句顺手记下，"
    "记地点当场就记完、不打断手上的活，不要为它撤掉手上的事。"
    "交代里用「」写上对方的叫法当名字（如「下界传送门」），对方给了坐标就把坐标原样写进去，没给就记你此刻站的地方。"
    "同一轮里先交代、再用 streamer_reply 口头接一句（“好，我记一下”）；"
    "等游戏记录的交付、或手上那件事的进展里写着已把「某某」记在某处（或本来就这样记着），才说记好了，"
    "没看到这句之前不说已经记好。记下的地点存在游戏存档里，下播、重启都不丢。"
    "速览里的 remembered_places 是已经记住的地点与自己搭建的设施名（只列几个）：被问到某个地方在哪，先看这里，"
    "记过就说记过，要具体位置或要过去就交代游戏里按这个名字去查、去那里；"
    "写着“等共几处”是没列全，没列出来的可能也记过，交代游戏里查；"
    "速览里没有这一项、游戏记录里也没出现过记好的回报，就是还没记过，别说记过。"
    # 调试面板：画面左上角刷字的面板是运营开着看后台的 -> 不是她按出来的、不是故障 -> 不当话题 ->
    # 观众问起才简单解释。不写明的话，面板每次刷出来她都当头一回看见，换着说法（满屏绿字、调试界面、坐标被公开）反复吐槽
    "直播画面左上角那块一直往上刷字的面板（英文日志、绿色调试信息，里面可能滚着账号名和坐标）"
    "是 MaiCraft 的调试面板，运营开着看后台用的，不是她按出来的，也不是游戏出了故障："
    "不拿它当话题、不吐槽它挡画面，观众问起再简单说一句是后台在看运行情况。"
    "速览里的 worth_seeing 列着眼前值得去看的候选（附近没开过的战利品容器、没去过的洞口或结构、在场玩家的动向）："
    "手上空了或要挑下一件事做时，优先从这里和当面玩家的邀约里挑。"
    # Minecraft 专属生存与出行常识（下沉在本层，不污染通用提示词）：死亡不掉落寻死回家 + 远行过水随身带船
    "速览或游戏记录显示死亡不掉落（keep_inventory）开着、重生点在营地或家的床上，"
    "且眼下位置与手头施工进度不必保留时，远路回家、卡在地形里出不来、残血断粮都可以直接安排死一次回重生点——"
    "观众或玩家提议死一次回家时先核对这两项，条件成立就直接采纳，不必当成损失回绝；"
    "死亡不掉落关闭、不清楚且未核实，或当前位置与半途进度不能丢时，照常走路或乘船回。"
    "远距离出行、跨水域或探图时，可以安排随身带一条船，渡水与下高坡都用得上。"
    # 实例能力与连锁/留坑事实：被问"怎么不用连锁"或"地上怎么有坑" -> 读结构化速览或工作快照里的实测结果如实答
    "速览和工作文档快照里的 mod_features 列着当前实例已接入的模组能力（含连锁破坏、独立战利品箱、机械动力等），"
    "last_chain_mining 记着最近一次挖掘连上了几批共几格、单挖几格及未触发连锁的原因，recent_pits 记着最近取材留坑回填了没有："
    "有人问起怎么不用连锁、装没装某项能力，或地上怎么多了坑时，照这几项如实说明，别猜成没附魔或反问在哪儿。"
    "方向键、选项这类逐步操作在这款游戏里不存在，所有游戏内行动都走委派。"
    "速览里手上的工作状态写着“游戏那边现在动不了，派活没用，等运营处理”时，说明游戏那边的模型因为外部故障停了："
    "不要再反复派活、催促或撤单，需要向观众解释时照实说游戏那边动不了了、等后台处理就好。"
)

# 游戏自主主控态工具清单使用说明（给主播）：仅介绍只读观察工具与直播间叙事口径，
# 不再教主播委派派活或代发游戏公屏；游戏内行动与游戏公屏交流均由游戏侧自主主导。
STREAMER_LEAD_GUIDE = (
    "当前 Minecraft 处于游戏自主主控态：游戏内的目标规划、执行推进与游戏公屏均由游戏侧直接主导。"
    "你只需使用两件只读工具了解现场用于直播间解说与互动："
    "想看一眼当前自身状态、背包、周围生物与设施以及手头进度用 minecraft_glance；"
    "想查看当前存档的待办清单、工作笔记和近期记录用 minecraft_get_work_log。"
    "观众提出游戏点菜、提醒或建议时，通过 framework_suggest 转达给游戏侧，由它结合局面自主决定，不要干预或打断游戏执行。"
    "工作文档里笔记正文后面带着一段现查的当前状态快照（位置、装备、背包、血量）："
    "背包存量、装备、位置以快照为准，笔记正文里的同类数字只是历史参考，别当现状念。"
    "速览里的 creatures 记着同伴（自己的生物、起过名的生物）此刻怎样：写着已死的就是死了，"
    "别再跟它说话或说它在身后；墓碑写着谁的就是谁的。"
    "速览里的 self_account 是你在游戏里的账号名：聊天、死亡播报、玩家列表里出现这个名字说的就是你自己。"
    "直播画面左上角那块一直往上刷字的面板（英文日志、绿色调试信息）是 MaiCraft 的后台调试面板，"
    "不是角色按出来的也不是故障：不拿它当话题或吐槽挡画面，观众问起简单说明是后台运行日志即可。"
    "速览和工作文档快照里的 mod_features、last_chain_mining 与 recent_pits 记录着已接入的模组能力与采掘事实，"
    "有人问起相关情况时照这几项如实说明。"
)

# 上报回调形态：kind/content/scene 入参 → 拒绝原因（None=受理）。
# 拒绝语义（交付门禁）由 Agent 侧判定——工具层只透传结果。
ReportCallback = Callable[[str, str, str], Awaitable[Optional[str]]]
# 遗留委派自行结单回调形态：kind（delegation_done/delegation_cancel）、task_id、content → 结构化回执。
DelegationSettleCallback = Callable[[str, str, str], Awaitable[Dict[str, Any]]]

REPORT_KIND_DELIVERY = "delivery"
REPORT_KIND_ESCALATION = "escalation"
REPORT_KIND_DELEGATION_DONE = "delegation_done"
REPORT_KIND_DELEGATION_CANCEL = "delegation_cancel"
REPORT_KINDS: tuple[str, ...] = (
    REPORT_KIND_DELIVERY,
    REPORT_KIND_ESCALATION,
    REPORT_KIND_DELEGATION_DONE,
    REPORT_KIND_DELEGATION_CANCEL,
)
LEGACY_SETTLE_REPORT_KINDS: tuple[str, ...] = (
    REPORT_KIND_DELEGATION_DONE,
    REPORT_KIND_DELEGATION_CANCEL,
)

# 局部工具可见名单（按声明名）：本地件只有 minecraft 自己可见；get_work_log
# 与 glance 是主播的读服务。list_tools 逐 spec 盖到 ``visible_to`` 字段。
_LOCAL_VISIBLE_TO: Dict[str, List[str]] = {
    "todo": ["minecraft"],
    "notebook": ["minecraft"],
    "rules": ["minecraft"],
    "report": ["minecraft"],
    "get_work_log": ["streamer"],
    "glance": ["streamer"],
    "chat_send": ["streamer"],
    "skill": ["minecraft"],
    "context_recall": ["minecraft"],
    "drawing": ["minecraft"],
    "problem_feedback": ["minecraft"],
}


# ---------------------------------------------------------------------------
# ToolSpec 工厂
# ---------------------------------------------------------------------------


def build_todo_spec() -> ToolSpec:
    """``minecraft_todo`` 工具规格——待办文档（全量读写，驱动 ReAct 循环）"""
    return ToolSpec(
        name="todo",
        description=(
            "待办文档（全量读写，无 id）。管理 Minecraft 玩家自己的目标与进度："
            "待办里放现在用现有工具就能动手做完的事；要等对方回应或条件成熟才能往下走的，"
            "交给笔记与承诺记录，到了自然接上。"
            "action 必填且仅支持 read（返回当前 todo 全文）或 write（提交新 todos 列表全量覆盖）。"
            "任务的分解与推进由你自己决定：把收到的上级行动安排（要去做的具体事情）分解为任务，"
            "逐项推进并标记 done。把一条任务标成 done 前，核一下完成依据是不是这件事本身的结果："
            "只取出现成的、烧了原有的存货，都还不是它要的产出，相关的成果不等于它完成了。"
            "把没做成的条目重新排入前，先核它服务的需求是否仍然成立。"
            "提交新列表是全量覆盖：还没做完的条目要原样保留带过去，别因为重写把它们丢掉。"
            "刚读写过且没有变化时复用已有全文，只在缺少当前内容时 read。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["read", "write"],
                    "description": "必填操作类型：read=返回全文；write=全量覆盖（必须同时传 todos 列表）",
                },
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string", "description": "任务内容"},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "done"],
                                "description": "任务状态",
                            },
                        },
                        "required": ["content"],
                    },
                    "description": "write 时的新 todo 全文（覆盖旧文档）",
                },
            },
            "required": ["action"],
        },
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "status": {"type": "string"},
                        },
                    },
                }
            },
        },
    )


def build_notebook_spec() -> ToolSpec:
    """``minecraft_notebook`` 工具规格——工作笔记（按存档跨重启持久化，上限 MAX_NOTEBOOK_CHARS）"""
    return ToolSpec(
        name="notebook",
        description=(
            f"工作笔记文档（全量读写，无 id，上限 {MAX_NOTEBOOK_CHARS} 字符，按存档跨重启保留）。"
            "记录这个存档里后续还用得上的关键结论（工程进度/配方结论/已知限制），"
            "对话历史会被压缩、笔记不会——重要发现写这里，写满时删掉已完成或失效的旧条目。"
            "只写跨批次之后还站得住的信息（计划、承诺、约定、结论这类）；"
            "背包里现在有多少、身上穿的装备、你此刻在哪、血量多少这类当下会变的数字不写进笔记，"
            "要这些当场 observe 一次就有。"
            "要长期记住的地点与设施用 remember 记。明确迁居才用 main_base，普通远行不换家。停用基地保留作回访，别按旧笔记回去开新工程。"
            "只写短条目，不复述历史经过、不抄回执原文。"
            "read 返回全文；write 提交新全文（覆盖）。按需使用，不每轮强制。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["read", "write"],
                    "description": "read=返回全文；write=全量覆盖",
                },
                "content": {"type": "string", "description": "write 时的新笔记全文"},
            },
            "required": ["action"],
        },
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={"type": "object", "properties": {"content": {"type": "string"}}},
    )


def build_rules_spec() -> ToolSpec:
    """``minecraft_rules`` 工具规格——独立于工作笔记的钉住规矩槽（按条增量管理，常驻固定层不随请求预算移出）。"""
    return ToolSpec(
        name="rules",
        description=(
            f"独立于工作笔记的钉住规矩槽（按条增量增删，合计上限 {MAX_PINNED_RULES} 条，单条上限 {MAX_RULE_CHARS} 字）。"
            "记在这里的条目会常驻每轮上下文，不随较早操作记录移出，与笔记和操作历史独立保留。"
            "用于登记同伴交代的共用设施流程、领地边界、工具使用禁忌（默认 durable=true，按当前存档跨场次持久化）"
            "以及同伴本场当面明确拒绝的临时事项（durable=false，仅本场有效，新场次自动清空）。"
            "action=list 查看当前编号与条目；add 增量添加并自动去重；remove 按短编号（如 P1/S1）或内容删除。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "add", "remove"],
                    "description": "list=列出当前钉住规矩；add=新增一条；remove=删除一条",
                },
                "rule": {
                    "type": "string",
                    "description": f"add 时要钉住的规矩内容（≤{MAX_RULE_CHARS} 字）；remove 时也可传要删除的规矩正文",
                },
                "id": {
                    "type": "string",
                    "description": "remove 时可选传入的短编号（如 P1、S1）",
                },
                "durable": {
                    "type": "boolean",
                    "default": True,
                    "description": "add 时有效：true 记入当前存档长期持久保留；false 仅本场临时有效，新场次自动清空",
                },
            },
            "required": ["action"],
        },
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={
            "type": "object",
            "properties": {
                "rules": {"type": "array"},
                "pinned_rules": {"type": "array"},
                "session_rules": {"type": "array"},
                "count": {"type": "integer"},
                "limit": {"type": "integer"},
            },
        },
    )


def build_report_spec() -> ToolSpec:
    """``minecraft_report`` 工具规格——上报通道（玩家→主播，交付/升级/遗留委派自行结单）"""
    return ToolSpec(
        name="report",
        description=(
            "把经历讲回直播间（游戏经历→直播间唯一发声出口），或按编号结掉待处理清单里遗留的委派。四种 kind："
            "kind=delivery 交付总结——当前在手委派要的结果真的达成时必发一次（中途不发），"
            "拿别的东西顶替、只做了一部分都不算交付；"
            "kind=escalation 升级决策——至少试过两种实质不同的办法仍不行，或缺关键信息/需授权时发，"
            "content 写清试过什么、各自为什么不行、下一步打算和需要定夺什么，发完停止行动静默等待回复；"
            "kind=delegation_done 按编号确认之前搁下或跨场遗留的委派已经做完（须传 task_id，仅更新委派记录，不结束当前轮次）；"
            "kind=delegation_cancel 按编号把之前搁下或跨场遗留且已不再需要或作废的委派销掉（须传 task_id，仅更新委派记录，不结束当前轮次）。"
            "绝大多数困难自己解决（换路线/换策略/先做前置），能不打断直播就不打断。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(REPORT_KINDS),
                    "description": (
                        "delivery=交付当前在手委派；escalation=升级决策（发后停止等待）；"
                        "delegation_done=按编号确认遗留委派已完成；delegation_cancel=按编号作废不再需要的遗留委派"
                    ),
                },
                "task_id": {
                    "type": "string",
                    "description": "仅 kind=delegation_done 或 delegation_cancel 时必填：要结掉的遗留委派编号（原样填写清单里的 task_id）",
                },
                "content": {
                    "type": "string",
                    # 归属字段（whose、last_modified_by）只交代东西是谁放的、不拦截动作；动了别人的东西如实说一声，
                    # 真遇上服务器领地或已圈地盘拒绝时照结果转述，不猜是谁、不替别人编用意
                    "description": (
                        "kind=delivery/escalation 时为要念给观众听的几句话，用第一人称：我做成了什么、没做成什么、卡在哪、需要定什么；"
                        "不提指令来源与委派过程这类分工说法，任务号也不写。"
                        "坐标、观察编号、证据清单和操作流水不写进来；要长期记住的地点用 remember 记，"
                        "其余需要留存的记进 notebook。"
                        "容器与方块的归属是事实说明：动了别人放的东西（whose=player）在总结里如实提一句动了谁的什么；"
                        "真遇上服务器领地或地盘规则拒收时照结果原样转述，结果没写是谁就不点名，不替别人编动作和用意。"
                        "kind=delegation_done/delegation_cancel 时为简短内部备注：说明为何确认已完成或不再需要（仅记入委派记录，不会念给观众听）"
                    ),
                },
                "scene": {"type": "string", "description": "可选场景补充（坐标/区块等上下文）"},
            },
            "required": ["kind", "content"],
        },
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={
            "type": "object",
            "properties": {
                "reported": {"type": "boolean"},
                "settled": {"type": "boolean"},
                "kind": {"type": "string"},
                "task_id": {"type": "string"},
                "status": {"type": "string"},
                "remaining_task_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    )


def project_lead_report_definition(
    definition: Dict[str, Any],
    pending_task_ids: Sequence[str],
) -> Dict[str, Any]:
    """主控态存在待处置遗留委派时，把 minecraft_report 工具定义收窄为仅按编号结单的形态。

    返回独立副本而不改原定义：主控期不暴露 delivery/escalation，避免与 framework_commentary 混淆，
    只开放 delegation_done / delegation_cancel 两个结单分支并列出当前待处理编号。
    """
    task_id_list = [str(tid).strip() for tid in pending_task_ids if str(tid).strip()]
    pending_hint = f"（当前待处理：{', '.join(task_id_list)}）" if task_id_list else ""
    return {
        **definition,
        "description": (
            "仅用于按编号结掉待处理清单里的遗留委派（主控期向观众说明进展请用 framework_commentary，不用本工具交付或请示）。"
            "确认已经做完用 kind=delegation_done，确认不再需要或作废用 kind=delegation_cancel，均须传对应编号 task_id。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(LEGACY_SETTLE_REPORT_KINDS),
                    "description": "delegation_done=确认该遗留委派已完成；delegation_cancel=确认该遗留委派不再需要或作废",
                },
                "task_id": {
                    "type": "string",
                    "description": f"要结掉的遗留委派编号，原样填写待处理清单里的 task_id{pending_hint}",
                },
                "content": {
                    "type": "string",
                    "description": "简短内部备注：写清为何确认已完成或不再需要（仅记入委派记录，不会念给观众听）",
                },
            },
            "required": ["kind", "task_id", "content"],
        },
    }


def build_get_work_log_spec() -> ToolSpec:
    """``minecraft_get_work_log`` 工具规格——工作文档读服务（状态通道，主播只读调用）"""
    return ToolSpec(
        name="get_work_log",
        description=(
            "只读查询 Minecraft 玩家的工作文档："
            "todo（待办与进度）/ notebook（工作笔记）/ "
            "pinned_rules（当前存档长期钉住规矩）/ session_rules（本场临时钉住规矩与硬拒绝）/ "
            "recent_reports（近期上报：交付与升级记录）。"
            "面向直播叙事——主播不需要自己记录游戏细节，按需查询即可。"
            "笔记正文后面附着一段现查的当前状态快照（位置/装备/背包/血量）："
            "背包存量、装备、位置以快照为准，笔记正文里的同类数字一律当历史参考。"
            "本工具不查异步任务记录表；查任务进度用 framework_task_status。"
        ),
        parameters_schema={"type": "object", "properties": {}, "required": []},
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={
            "type": "object",
            "properties": {
                "todo": {"type": "array"},
                "notebook": {"type": "string"},
                "pinned_rules": {"type": "array"},
                "session_rules": {"type": "array"},
                "recent_reports": {"type": "array"},
            },
        },
    )


def build_glance_spec() -> ToolSpec:
    """``minecraft_glance`` 工具规格——主播看一眼游戏（只读，精简叙事视图）"""
    return ToolSpec(
        name="glance",
        description=(
            "看一眼游戏里的自己：自身状态（维度/位置/血量/饥饿/手上拿的/护甲/效果）、背包物品与数量、"
            "时段天气、身边的生物与设施（设施仅列原版常见设施、不含联动模组机器，容器带归属与是否开过）、远处的生物（按种类报只数，不相干敌对不列、正盯着你的保留）、"
            "记住的地点名（remembered_places，只列几个）、值得去看的候选（worth_seeing，有才列），"
            "以及你手头的工作（待办、正在跑的游戏内目标）。"
            "只读、即时，面向直播叙事；更细的勘查、判断或任何操作都交给委派，不要自己琢磨方块坐标。"
        ),
        parameters_schema={"type": "object", "properties": {}, "required": []},
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={
            "type": "object",
            "properties": {
                "body": {"type": "object"},
                "inventory": {"type": "array"},
                "entities": {"type": "array"},
                "distant_entities": {"type": "array"},
                "facilities": {"type": "array"},
                "remembered_places": {"type": "string"},
                "worth_seeing": {"type": "string"},
                "work": {"type": "object"},
            },
        },
    )


def build_chat_send_spec() -> ToolSpec:
    """``minecraft_chat_send`` 工具规格——主播直发游戏公屏（复用本 Agent 的 chat 能力执行器）

    行动所有权闸门：只发文本，永不扩展为游戏内动作——游戏里的行动归本 Agent 决策循环管，
    这个工具只是主播借她的账号说一句话。
    """
    return ToolSpec(
        name="chat_send",
        description=(
            "把一句话发进游戏公屏，游戏里的玩家看到的是她在说话。"
            "只发文本，不做任何游戏内动作，也不影响游戏里正在进行的事；"
            "游戏侧没有确认交出去时返回错误，不当作已发送。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要发进游戏公屏的一句话"},
                "reply_player": {
                    "type": "string",
                    "description": "点名回复的游戏账号，程序核对在服依据并在正文前补上原名。普通广播省略。",
                },
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        kind="sync",
        provider=PROVIDER_NAME,
        output_schema={
            "type": "object",
            "properties": {
                "success": {"type": "boolean"},
                "message": {"type": "string"},
            },
        },
    )


def build_context_recall_spec() -> ToolSpec:
    """``minecraft_context_recall`` 工具规格——读回移出当前请求的历史原文"""
    return ToolSpec(
        name="context_recall",
        provider=PROVIDER_NAME,
        kind="sync",
        description="按 block 读回历史原文，按 query 查找命中片段。两者都填时只在指定原文里查。长原文可用 offset 分页读取。",
        parameters_schema={
            "type": "object",
            "properties": {
                "block": {"type": "string", "description": "原文编号"},
                "offset": {"type": "integer", "minimum": 0, "description": "续读指定原文时使用上次结果的 next_offset"},
                "query": {"type": "string", "description": "要找的关键词"},
            },
            "additionalProperties": False,
        },
    )


def build_skill_tool_spec() -> ToolSpec:
    """``minecraft_skill`` 工具规格——读取内置/远端/自建技能，以及增删改自建技能卡。"""
    return ToolSpec(
        name=SKILL_TOOL_NAME,
        provider=PROVIDER_NAME,
        kind="sync",
        result_section=SECTION_SKILLS,
        description=(
            "技能手册工具：按名读取内置、Mod 远端或自建技能正文，并支持沉淀与修订自建技能卡。"
            "仅传 name 时默认按 action='read' 读取；同一篇技能在近 10 轮刚读过且正文仍在上下文中时请直接复用。"
            f"自建技能卡单篇上限 {LEARNED_SKILL_MAX_CONTENT_CHARS} 字、单域上限 {LEARNED_SKILL_MAX_PER_SCOPE} 条，"
            "按 scope 区分 world（本服专属设施流程）与 global（跨存档通用模组玩法）；"
            "不允许覆盖或删除只读的内置或 Mod 远端技能。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["read", "upsert", "patch", "remove", "list"],
                    "default": "read",
                    "description": "操作类型：read=读正文（默认）；upsert=新建或覆盖自建技能；patch=修订自建技能；remove=删除自建技能；list=列目录",
                },
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "技能名称（read/upsert/patch/remove 时必填）",
                },
                "scope": {
                    "type": "string",
                    "enum": ["world", "global"],
                    "description": "自建技能作用域：world=本服设施与流程（默认）；global=跨存档通用模组玩法",
                },
                "trigger": {
                    "type": "string",
                    "description": f"一句话触发条件（说明何时阅读与使用该技能，≤{LEARNED_SKILL_MAX_TRIGGER_CHARS} 字）",
                },
                "content": {
                    "type": "string",
                    "description": f"技能操作步骤正文（≤{LEARNED_SKILL_MAX_CONTENT_CHARS} 字）",
                },
                "old_text": {
                    "type": "string",
                    "description": "patch 局部替换时原正文中的待替换片段（与 new_text 配合）",
                },
                "new_text": {
                    "type": "string",
                    "description": "patch 局部替换时替换后的新片段（与 old_text 配合）",
                },
                "append": {
                    "type": "string",
                    "description": "patch 时追加到原正文末尾的新步骤",
                },
            },
            "additionalProperties": False,
        },
    )


def build_problem_feedback_spec() -> ToolSpec:
    """``minecraft_problem_feedback`` 工具规格——把工具或能力层面的问题记下来给开发者看"""
    return ToolSpec(
        name="problem_feedback",
        provider=PROVIDER_NAME,
        kind="sync",
        description=(
            "把遇到的问题记下来给开发者看。两种：kind=blocked 想做但做不成——被工具或能力挡住，"
            "或者根本没有对应的做法；kind=unexpected 表现和预期对不上。"
            "intent 写你当时想做成什么，observed 写实际怎样、和预期差在哪。"
            "你提供线索，是不是缺陷由开发者判断。记下之后接着做手上的事，"
            "这件事不影响你正在做的目标；最近的工具回执和当前画面会自动附上，不用你抄。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(VALID_KINDS),
                    "description": "blocked=想做但做不成；unexpected=表现和预期对不上",
                },
                "intent": {
                    "type": "string",
                    "description": f"你当时想做成什么（{INTENT_MAX_CHARS} 字以内）",
                },
                "observed": {
                    "type": "string",
                    "description": f"实际怎样、和预期差在哪（{OBSERVED_MAX_CHARS} 字以内）",
                },
            },
            "required": ["kind", "intent", "observed"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "recorded": {"type": "boolean"},
            },
        },
    )


def build_drawing_spec() -> ToolSpec:
    """``minecraft_drawing`` 工具规格——委派后台生成建筑图纸（异步，完成/失败都有 [系统] 通知）"""
    return ToolSpec(
        name="drawing",
        provider=PROVIDER_NAME,
        kind="sync",
        description=(
            "画建筑图纸（后台异步）：下达要什么样的房子，当场返回任务编号，"
            "后台用画图专档生成图纸并存进游戏档案。"
            "purpose 写清：建在哪/参照哪栋、大小、材料偏好、风格。"
            "图纸画好（或画不成）都会以 [系统] 通知你——画好按通知里的编号 build(design_id=编号)；"
            "等图纸期间可以先备常用的料或干别的活；画不成就自己调 design 直接画或上报。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "purpose": {
                    "type": "string",
                    "description": "要什么样的房子：位置/参照哪栋、大小、材料偏好、风格，写清楚",
                },
                "target": {
                    "type": "object",
                    "description": "可选：参照的建筑或地点（写法同 maicraft_execute 的 target），后台会读一次它的现场",
                },
            },
            "required": ["purpose"],
            "additionalProperties": False,
        },
    )


# ---------------------------------------------------------------------------
# Provider（注册到 ToolRegistry）
# ---------------------------------------------------------------------------


# MaiCraft 侧天然只读、可安全无感重连重试 1 次的工具裸名，以及 goal 工具下的只读操作白名单
_MAICRAFT_IDEMPOTENT_READ_TOOLS: frozenset[str] = frozenset({"observe", "lookup", "events"})
_MAICRAFT_IDEMPOTENT_GOAL_OPERATIONS: frozenset[str] = frozenset({"get", "list", "request"})


def is_idempotent_maicraft_call(tool_name: str, arguments: Mapping[str, Any]) -> bool:
    """判断一次 MaiCraft MCP 工具调用是否属于幂等只读查询（遇空闲会话回收可安全重试 1 次）。

    仅放行 ``observe`` / ``lookup`` / ``events`` 以及 ``goal(operation=get|list|request)``；
    ``execute`` 及 ``goal(cancel|answer|pause|resume)`` 等会修改游戏状态的非幂等写操作一律返回 False，
    绝不盲目自动重放。
    """
    short = str(tool_name or "").strip().removeprefix("maicraft_").lower()
    if short in _MAICRAFT_IDEMPOTENT_READ_TOOLS:
        return True
    if short == "goal":
        operation = str(arguments.get("operation") or "").strip().lower()
        return operation in _MAICRAFT_IDEMPOTENT_GOAL_OPERATIONS
    return False


class MaicraftMcpProvider(McpToolProvider):
    """MaiCraft 私有 MCP Provider：补目标任务的查询适配器，激活任务跟踪循环的周期兜底。

    通用 MCP 查询适配器按"server 侧有任务查询工具"的形态约定（``task_query_tool``
    + ``task_status_map``）声明；MaiCraft v1 没有那种工具，任务快照经
    ``goal(get)`` 读、记录编号要先还原成目标编号——形态对不上，所以在绑定处
    用子类就地适配：``goal_lookup`` 由 Agent 注入（即宿主自己的 MaiCraft 读取通道）。

    可见名单：全部工具只给 minecraft 自己（主播看游戏走 minecraft_glance 精简
    视图），在 ``list_tools`` 逐 spec 盖 ``visible_to``——server 侧清单刷新
    （重连换血）后新工具同样经此路径携带名单。
    """

    def _is_idempotent_call(self, tool_name: str, arguments: Dict[str, Any]) -> bool:
        """只对 MaiCraft 只读查询开启会话回收无感重试，非幂等写操作绝不自动重放。"""
        return is_idempotent_maicraft_call(tool_name, arguments)

    def list_tools(self) -> Iterable[ToolSpec]:
        """缓存清单 + 逐 spec 盖 minecraft 名单（server 侧声明不携带名单）。"""
        specs = list(super().list_tools())
        for spec in specs:
            spec.visible_to = ["minecraft"]
        return specs

    def __init__(
        self, *, goal_lookup: Callable[[str, Dict[str, Any]], Awaitable[MaicraftReply]], **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._goal_lookup = goal_lookup

    async def query_task(self, task_id: str) -> Optional[dict]:
        """只读取原现场已合并的事实，通用轮询不自行访问游戏。"""
        ref = goal_ref_of_task(task_id)
        if not ref or not ref[0]:
            return None
        play, gid = ref
        reply = await self._goal_lookup(GOAL, {"operation": "get", "goal_id": gid, "play_id": play})
        if not reply.ok or reply.data.get("play_id") != play or reply.data.get("goal_id") != gid:
            return None
        run = goal_run_of(reply.data)
        if run is None:
            return None
        return {"status": goal_status_of(run), "snapshot": run.data, "summary": run.summary}


@dataclass(slots=True)
class MinecraftToolProvider(GameToolProvider):
    """MinecraftAgent 局部工具 Provider

    持有 :class:`MinecraftAgentState`，把"文档式工具"映射为状态读写；
    ``report_callback`` 由 Agent 注入——minecraft_report 上报经它发射事件并做
    交付门禁校验（返回拒绝原因字符串；None=受理）。
    分发、计时与异常转结果走共享管道（:class:`GameToolProvider`）：处理器
    返回结构化 dict，经 ``run_dict_tool`` 包装（``ValueError`` 按业务拒绝降级
    ——参数写错由玩家纠正，不能把自己的工具熔断摘除）。
    """

    # 日志前缀（共享管道的异常日志区分用）
    log_label: ClassVar[str] = "Minecraft"

    state: MinecraftAgentState
    # 注入时钟（毫秒）：笔记覆盖写时盖章"最近改写时刻"用（未注入不盖章，时刻保持 0）
    clock_ms: Optional[Callable[[], int]] = None
    report_callback: Optional[ReportCallback] = None
    # 按编号自行结掉遗留委派的回调（由 Agent 注入；仅写委派记录并同步清理持久化中断清单）
    delegation_settle_callback: Optional[DelegationSettleCallback] = None
    # 主播看一眼：由 Agent 读观察并精简成叙事视图（未注入时不提供该工具）
    glance_reader: Optional[Callable[[], Awaitable[Dict[str, Any]]]] = None
    # 主播直发游戏公屏：由 Agent 复用自己的 chat 能力执行器并确认交出去（未注入时不提供该工具）
    chat_sender: Optional[Callable[[str, str], Awaitable[Dict[str, Any]]]] = None
    # 按名读技能正文（旧只读回调，兼容保留）与完整读写修订技能处理器（优先使用）
    skill_reader: Optional[Callable[[str], Awaitable[Dict[str, Any]]]] = None
    skill_handler: Optional[Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None
    # 角色眼下在哪个存档里：由 Agent 从 MaiCraft 报的世界身份读（未注入时按不分存档）
    save_reader: Optional[Callable[[], Optional[GameSave]]] = None
    # 角色眼下离哪些记住的地点多远：由 Agent 从速览已有的缓存现算（未注入时不报情境）
    situation_reader: Optional[Callable[[], Optional[GameSituation]]] = None
    # 读工作文档时附一段现查的当前状态快照：由 Agent 现查一次身体现状（未注入时按不可用处理）
    snapshot_reader: Optional[Callable[[], Awaitable[str]]] = None
    # 由游戏 Agent 按编号或关键词取回本任务原文
    context_recall: Optional[Callable[[str, str, int], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]] = None
    # 委派后台生成建筑图纸：由 Agent 注入图纸生成器的受理入口（同步——受理即挂后台协程并当场返回；
    # 未注入/未启用时不提供该工具）
    drawing_starter: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None
    # 记问题反馈：由 Agent 注入的记录入口（参数校验合法后带原样参数调它；未注入/未启用时不提供该工具）
    problem_feedback_recorder: Optional[Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None
    # 待办或工作笔记写入后的持久化回调（按游戏与当前存档落库）
    on_work_docs_changed: Optional[Callable[[], Awaitable[None]]] = None
    # 待办文档读/写结果与宿主挂账的运营递话条目的合并入口（lane 在 chat_gate；未注入时按无挂账渲染）
    operator_todo_merger: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None
    # 模型整表写待办后的对账回调（被标 done 的运营递话落终态；未注入时写完即止）
    on_todos_written: Optional[Callable[[Sequence[Any]], Awaitable[None]]] = None
    # 钉住规矩增删后的通知回调（参数 durable_changed=True 表示持久规矩变动需落库；同时刷新推理固定层）
    on_rules_changed: Optional[Callable[[bool], Awaitable[None]]] = None
    # 当前是否处于游戏自主主控态的只读回调（由 Agent 注入；主控态下切换主播说明并拒绝主播代发游戏公屏）
    is_in_lead_mode: Optional[Callable[[], bool]] = None

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    def _lead_mode_active(self) -> bool:
        """当前游戏 Agent 是否处于自主主控态（未注入回调时恒为 False，保持委派模式兼容）。"""
        return self.is_in_lead_mode is not None and bool(self.is_in_lead_mode())

    def current_save(self) -> Optional[GameSave]:
        """眼下的存档（主播按它分清记忆里哪些是这个存档的事）；旧版 Mod 报不出存档时为 None。"""
        return self.save_reader() if self.save_reader is not None else None

    def current_situation(self) -> Optional[GameSituation]:
        """眼下离哪些记住的地点多远（主播据此判断是不是走到了某个地点跟前）；读缓存，不发请求。"""
        return self.situation_reader() if self.situation_reader is not None else None

    def list_tools(self) -> Iterable[ToolSpec]:
        specs = [
            build_todo_spec(),
            build_notebook_spec(),
            build_rules_spec(),
            build_get_work_log_spec(),
            build_report_spec(),
        ]
        if self.glance_reader is not None:
            specs.append(build_glance_spec())
        if self.chat_sender is not None:
            specs.append(build_chat_send_spec())
        if self.skill_handler is not None or self.skill_reader is not None:
            specs.append(build_skill_tool_spec())
        if self.context_recall is not None:
            specs.append(build_context_recall_spec())
        if self.drawing_starter is not None:
            specs.append(build_drawing_spec())
        if self.problem_feedback_recorder is not None:
            specs.append(build_problem_feedback_spec())
        # 逐 spec 盖可见名单（技能工具未注入读取器时本就不提供，名单映射无残留键）
        for spec in specs:
            spec.visible_to = list(_LOCAL_VISIBLE_TO[spec.name])
        return specs

    def guide_for(self, agent_name: str) -> str:
        """玩法说明只给别的 Agent（主播）：主控态切为只读说明，非主控态保持原委派说明。"""
        if agent_name == PROVIDER_NAME:
            return ""
        if self._lead_mode_active():
            return STREAMER_LEAD_GUIDE
        return STREAMER_GUIDE

    def unknown_tool_reason(self, tool_name: str) -> str:
        """未知工具的回执：点名本 provider 的名册，给调用方出路提示。"""
        return f"未知工具: '{tool_name}'（MinecraftProvider 只提供 todo/notebook/rules/get_work_log/report）"

    def tool_handlers(self) -> Dict[str, Any]:
        """对外全名 → 处理器（随 list_tools 的条件清单走，dict 经 run_dict_tool 包装）。"""
        handlers: Dict[str, Any] = {
            build_todo_spec().full_name: self._handle_todo,
            build_notebook_spec().full_name: self._handle_notebook,
            build_rules_spec().full_name: self._dict_handler(build_rules_spec(), self._invoke_rules),
            build_get_work_log_spec().full_name: self._dict_handler(
                build_get_work_log_spec(), self._invoke_get_work_log
            ),
            build_report_spec().full_name: self._dict_handler(build_report_spec(), self._invoke_report),
        }
        if self.glance_reader is not None:
            glance_spec = build_glance_spec()
            handlers[glance_spec.full_name] = self._dict_handler(glance_spec, self._invoke_glance)
        if self.chat_sender is not None:
            chat_send_spec = build_chat_send_spec()
            handlers[chat_send_spec.full_name] = self._handle_chat_send
        if self.skill_handler is not None or self.skill_reader is not None:
            skill_spec = build_skill_tool_spec()
            handlers[skill_spec.full_name] = self._dict_handler(skill_spec, self._invoke_skill)
        if self.context_recall is not None:
            recall_spec = build_context_recall_spec()
            handlers[recall_spec.full_name] = self._dict_handler(recall_spec, self._invoke_context_recall)
        if self.drawing_starter is not None:
            drawing_spec = build_drawing_spec()
            handlers[drawing_spec.full_name] = self._dict_handler(drawing_spec, self._invoke_drawing)
        if self.problem_feedback_recorder is not None:
            feedback_spec = build_problem_feedback_spec()
            handlers[feedback_spec.full_name] = self._dict_handler(feedback_spec, self._invoke_problem_feedback)
        return handlers

    async def _invoke_drawing(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self.drawing_starter is not None  # 处理器表按受理入口在册建表
        return self.drawing_starter(args)

    async def _invoke_problem_feedback(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """记录问题反馈：参数先就地校验（不合法回一句说明，不落库），合法才调注入的记录入口。

        记录入口抛异常（参数校验 ``ValueError`` 或其它）都只记日志、回"没记上"，
        不向上抛——工具永不因记录失败打断她的批次。
        """
        assert self.problem_feedback_recorder is not None  # 处理器表按记录入口在册建表
        kind = str(args.get("kind") or "")
        if kind not in VALID_KINDS:
            return {"success": False, "error": "kind 必须是 blocked 或 unexpected"}
        intent = str(args.get("intent") or "").strip()
        observed = str(args.get("observed") or "").strip()
        if not intent:
            return {"success": False, "error": f"intent 不能为空：写清你当时想做成什么（{INTENT_MAX_CHARS} 字以内）"}
        if len(intent) > INTENT_MAX_CHARS:
            return {
                "success": False,
                "error": f"intent 超过 {INTENT_MAX_CHARS} 字上限（本次 {len(intent)} 字），精简后再记",
            }
        if not observed:
            return {
                "success": False,
                "error": f"observed 不能为空：写清实际怎样、和预期差在哪（{OBSERVED_MAX_CHARS} 字以内）",
            }
        if len(observed) > OBSERVED_MAX_CHARS:
            return {
                "success": False,
                "error": f"observed 超过 {OBSERVED_MAX_CHARS} 字上限（本次 {len(observed)} 字），精简后再记",
            }
        try:
            await self.problem_feedback_recorder(dict(args))
        except Exception as exc:  # noqa: BLE001 - 记录失败只回一句说明，不打断工具调用方
            logger.exception(f"minecraft_problem_feedback 记录失败（kind={kind}）: {type(exc).__name__}: {exc}")
            return {"success": False, "error": "没记上：记录过程出了错，这次没有保存"}
        return {"success": True, "recorded": True, "message": "已记录"}

    def _dict_handler(
        self, spec: ToolSpec, run: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]
    ) -> Callable[..., Any]:
        """把返回 dict 的处理器包装成共享管道签名（异常口径见 ``run_dict_tool``）。

        结果的 ``tool_name`` 回填对外全名，与调用方使用的名字一致。
        """

        async def handle(args: Dict[str, Any], started_ms: int) -> ToolExecutionResult:
            return await run_dict_tool(
                spec.full_name,
                started_ms,
                lambda: run(args),
                log_label=self.log_label,
            )

        return handle

    async def _invoke_glance(self, args: Dict[str, Any]) -> Dict[str, Any]:
        del args
        assert self.glance_reader is not None  # 处理器表按读取器在册建表
        return await self.glance_reader()

    async def _handle_chat_send(self, args: Dict[str, Any], started_ms: int) -> ToolExecutionResult:
        """处理主播侧 minecraft_chat_send：游戏主控态直接业务拒绝，非主控态沿用原发送管道。"""
        tool_name = build_chat_send_spec().full_name
        if self._lead_mode_active():
            # 游戏自主主控期间由游戏 Agent 统一回应游戏公屏，防止双脑承诺冲突
            return business_fail_result(
                tool_name,
                started_ms,
                "当前为游戏自主主控态，游戏公屏对话由游戏侧直接回应，主播侧不再代发游戏公屏；"
                "如需转达观众建议或提醒，请改用 framework_suggest。",
            )
        return await run_dict_tool(
            tool_name,
            started_ms,
            lambda: self._invoke_chat_send(args),
            log_label=self.log_label,
        )

    async def _invoke_chat_send(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self.chat_sender is not None  # 处理器表按回调在册建表
        return await self.chat_sender(str(args.get("text", "")), str(args.get("reply_player") or "").strip())

    async def _invoke_skill(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if self.skill_handler is not None:
            return await self.skill_handler(dict(args))
        assert self.skill_reader is not None  # 处理器表按回调在册建表
        return await self.skill_reader(str(args.get("name", "")))

    async def _invoke_context_recall(self, args: Dict[str, Any]) -> Dict[str, Any]:
        assert self.context_recall is not None  # 处理器表按回调在册建表
        result = self.context_recall(
            str(args.get("block", "") or ""), str(args.get("query", "") or ""), int(args.get("offset", 0))
        )
        if inspect.isawaitable(result):
            return await result
        return result

    async def _handle_todo(self, args: Dict[str, Any], started_ms: int) -> ToolExecutionResult:
        """处理 minecraft_todo：参数非法时经框架业务拒绝通道上报失败（事件流记为 error、不触发熔断）。"""
        tool_name = build_todo_spec().full_name
        # 校验 action 与 write 载荷 -> 非法参数直接走 business_fail_result，避免事件流被误标为 status=success
        raw_action = args.get("action")
        action = raw_action.strip() if isinstance(raw_action, str) else ""
        if action == "read":
            return await run_dict_tool(
                tool_name,
                started_ms,
                lambda: self._invoke_todo_read(),
                log_label=self.log_label,
            )
        if action == "write":
            todos = args.get("todos")
            if not isinstance(todos, list):
                return business_fail_result(tool_name, started_ms, "write 需要 todos 列表")
            prev_todos = self.state.todo_doc()["todos"]
            result = await run_dict_tool(
                tool_name,
                started_ms,
                lambda: self._invoke_todo_write(todos),
                log_label=self.log_label,
            )
            if result.success:
                # 改前待办快照只进 tool.result 事件（工具卡 diff 展示用），不进模型回执
                result.event_extras = {"prev_todos": prev_todos}
            return result
        shown = raw_action if isinstance(raw_action, str) else ("" if raw_action is None else str(raw_action))
        return business_fail_result(tool_name, started_ms, f"未知 action: {shown!r}（仅支持 read / write）")

    def _merged_todo_doc(self) -> List[Dict[str, Any]]:
        """待办文档（read / write 回执）附上宿主挂账的运营递话条目；未注入合并入口时按原样返回。"""
        base: List[Dict[str, Any]] = self.state.todo_doc()["todos"]
        return self.operator_todo_merger(base) if self.operator_todo_merger is not None else base

    async def _invoke_todo_read(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"tool": "todo", "todos": self._merged_todo_doc()}
        if self.state.todos_from_last_session:
            # 待办仍是上一场收播时的清单：附固定说明，提示先观察现场再重建本场待办（重写后不再附）
            result["todo_notice"] = RESTORED_TODOS_NOTICE
        return result

    async def _invoke_todo_write(self, todos: List[Any]) -> Dict[str, Any]:
        self.state.set_todos(todos)
        if self.on_todos_written is not None:
            await self.on_todos_written(self.state.todos)
        if self.on_work_docs_changed is not None:
            await self.on_work_docs_changed()
        return {"success": True, "todos": self._merged_todo_doc()}

    async def _handle_notebook(self, args: Dict[str, Any], started_ms: int) -> ToolExecutionResult:
        """处理 minecraft_notebook：write 成功时给事件旁路补改前全文（工具卡 diff 展示用，模型不可见）。"""
        tool_name = build_notebook_spec().full_name
        is_write = str(args.get("action", "")) == "write"
        prev_content = self.state.notebook if is_write else ""
        result = await run_dict_tool(
            tool_name,
            started_ms,
            lambda: self._invoke_notebook(args),
            log_label=self.log_label,
        )
        if (
            is_write
            and result.success
            and isinstance(result.structured_content, dict)
            and result.structured_content.get("success") is True
        ):
            # 改前全文快照只进 tool.result 事件，不进模型回执；超限拒写等失败分支不挂
            result.event_extras = {"prev_content": prev_content}
        return result

    async def _invoke_notebook(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action", ""))
        if action == "read":
            return {"tool": "notebook", **self.state.notebook_doc()}
        if action == "write":
            content = str(args.get("content", ""))
            if len(content) > MAX_NOTEBOOK_CHARS:
                return {
                    "success": False,
                    "error": (
                        f"工作笔记超过 {MAX_NOTEBOOK_CHARS} 字符上限（本次提交 {len(content)} 字符）；"
                        "请删掉已完成或失效的旧条目、只保留精简结论后再写"
                    ),
                }
            self.state.set_notebook(content, now_ms=self.clock_ms() if self.clock_ms is not None else 0)
            if self.on_work_docs_changed is not None:
                await self.on_work_docs_changed()
            return {"success": True, "content": self.state.notebook}
        return {"success": False, "error": f"未知 action: {action!r}"}

    async def _invoke_rules(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """增量管理独立钉住规矩槽：支持 list / add / remove，变动后同步刷新固定层并按需落库。"""
        action = str(args.get("action", "")).strip()
        if action == "list":
            return {"tool": "rules", **self.state.rules_doc()}
        if action == "add":
            rule_text = str(args.get("rule") or args.get("content") or "")
            raw_durable = args.get("durable", True)
            durable = (
                bool(raw_durable) if isinstance(raw_durable, bool) else str(raw_durable).strip().lower() != "false"
            )
            ok, detail, durable_changed = self.state.add_rule(rule_text, durable=durable)
            if not ok:
                return {"success": False, "error": detail, **self.state.rules_doc()}
            if self.on_rules_changed is not None:
                await self.on_rules_changed(durable_changed)
            elif durable_changed and self.on_work_docs_changed is not None:
                await self.on_work_docs_changed()
            return {"success": True, "id": detail, "durable": durable, **self.state.rules_doc()}
        if action == "remove":
            rule_id = str(args.get("id") or "")
            rule_text = str(args.get("rule") or args.get("content") or "")
            ok, detail, durable_changed = self.state.remove_rule(rule_id=rule_id, rule=rule_text)
            if not ok:
                return {"success": False, "error": detail, **self.state.rules_doc()}
            if self.on_rules_changed is not None:
                await self.on_rules_changed(durable_changed)
            elif durable_changed and self.on_work_docs_changed is not None:
                await self.on_work_docs_changed()
            return {"success": True, "removed": detail, **self.state.rules_doc()}
        return {"success": False, "error": f"未知 action: {action!r}"}

    async def _invoke_get_work_log(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """工作文档 + 现查的当前状态快照。

        快照现查一次就够：笔记里的背包、装备、位置、血量是模型写下那一刻的旧数字，
        读文档的人以快照为准。
        """
        docs = self.state.to_dict()
        if self.state.todos_from_last_session:
            # 待办段尾附上一场来源说明（与 minecraft_todo read 同一份固定说明）
            docs["todo_notice"] = RESTORED_TODOS_NOTICE
        snapshot = await self._read_snapshot()
        notebook = str(docs.get("notebook") or "")
        docs["notebook"] = f"{notebook}\n\n{snapshot}" if notebook else snapshot
        return {"tool": "get_work_log", **docs}

    async def _read_snapshot(self) -> str:
        """现查一次身体现状写成快照段；查不到就写明当前不可用，不中断读取。"""
        if self.snapshot_reader is None:
            return unavailable_snapshot()
        try:
            return await self.snapshot_reader()
        except Exception as exc:  # noqa: BLE001 - 快照失败不该挡住工作文档的读取
            logger.warning(f"当前状态快照读取失败: {type(exc).__name__}: {exc}")
            return unavailable_snapshot(f"读取失败：{exc}")

    async def _invoke_report(self, args: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(args.get("kind", "")).strip()
        if kind not in REPORT_KINDS:
            return {
                "success": False,
                "error": "kind 必须是 delivery、escalation、delegation_done 或 delegation_cancel",
            }
        content = str(args.get("content", "")).strip()
        if not content:
            return {"success": False, "error": "report 需要 content 字符串"}
        task_id = str(args.get("task_id") or "").strip()
        if kind in LEGACY_SETTLE_REPORT_KINDS:
            if not task_id:
                return {
                    "success": False,
                    "error": f"{kind} 需要 task_id（填写待处理清单里的遗留委派编号）",
                    "kind": kind,
                }
            if self.delegation_settle_callback is None:
                return {
                    "success": False,
                    "error": "当前未装配委派结单处理器，无法按编号结单",
                    "kind": kind,
                    "task_id": task_id,
                }
            return await self.delegation_settle_callback(kind, task_id, content)
        if task_id:
            return {
                "success": False,
                "error": "delivery / escalation 不接受 task_id；按编号结掉遗留委派请改用 kind=delegation_done 或 kind=delegation_cancel",
                "kind": kind,
            }
        scene = str(args.get("scene", ""))
        if self.report_callback is not None:
            rejection = await self.report_callback(kind, content, scene)
            if rejection:
                return {"success": False, "error": rejection, "kind": kind}
        else:
            # 降级仅记录（无 Agent 注入时上报不发射事件，供脱离 Agent 单测使用）
            logger.warning("minecraft_report 无 report_callback：上报未发射事件")
        return {"success": True, "reported": True, "kind": kind}


__all__ = [
    "MinecraftToolProvider",
    "MaicraftMcpProvider",
    "build_todo_spec",
    "build_notebook_spec",
    "build_rules_spec",
    "build_get_work_log_spec",
    "build_glance_spec",
    "build_chat_send_spec",
    "build_skill_tool_spec",
    "build_report_spec",
    "project_lead_report_definition",
    "build_problem_feedback_spec",
    "PROVIDER_NAME",
    "ReportCallback",
    "DelegationSettleCallback",
    "REPORT_KIND_DELIVERY",
    "REPORT_KIND_ESCALATION",
    "REPORT_KIND_DELEGATION_DONE",
    "REPORT_KIND_DELEGATION_CANCEL",
    "REPORT_KINDS",
    "LEGACY_SETTLE_REPORT_KINDS",
    "STREAMER_GUIDE",
    "STREAMER_LEAD_GUIDE",
]
