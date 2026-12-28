"""身体事件通知路由：每类事件走哪条通道、对模型说什么话，一处定义。

MinecraftAgent 把 Mod 的身体事件（生存急事、死亡、跟随、天色、计时、别的玩家的肢体动作）转给
模型与主播。"哪类事件唤醒谁、说什么"的知识收进本模块一张路由表：
一行一个种类，通道与文案常量同处，Agent 的执行器只认通道、不认种类
（Mod 加一种事件时只在这里加一行）。

通道（执行器在 Agent，持有消息队列与唤醒事件）：
- ``carry_sky``：挂进消息队列不唤醒，队列里只留最新一条（天色）；
- ``wake_even_idle``：排成闲着也开批的通知并唤醒（计时到点、Mod 决策）；
- ``wake_for_interaction``：排成互动通知并唤醒（别的玩家冲角色做的肢体动作）——闲着也叫醒，
  但不开任务、不续原任务，那一批回完就收尾，不代发停了没交付；同一个人隔一阵才叫醒一次（节流在 Agent）；
- ``inject_if_busy``：任务进行中才注入唤醒（跟随、生存急事、身体急事、死亡）；
- ``attention_event``：任务进行中经注意流分类摘要转告主播，按（种类,原文）
  去重——只有未知种类走这里（主播侧的叙事由注意流采集器承担，这里不再转告已知种类）。

文案组装是纯函数：模板渲染、need_unhandled 的重复指回、分类摘要的开头
句式，都可脱离 Agent 直测。递话来源标签与身体事件上下文上限也在此。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Dict, List, Literal, Optional, Sequence

from src.agents.minecraft.attention_matrix import classify, disambiguate_mob_names, summarize
from src.agents.minecraft.chosen_death import CHOSEN_DEATH_NOTICE
from src.agents.minecraft.others_food import OTHERS_FOOD_TAKEN
from src.agents.minecraft.others_things import OTHERS_THINGS_TOUCHED
from src.agents.minecraft.player_body_language import PLAYER_BODY_LANGUAGE, PLAYER_BODY_LANGUAGE_NOTICE
from src.agents.minecraft.repeated_notice import notice_present, repeat_reference

__all__ = [
    "BodyEventRoute",
    "MAX_BATCH_BODY_EVENTS",
    "PROMPT_SOURCE_LABELS",
    "GAME_NOT_CONNECTED",
    "LIVE_NOT_ACTIVE",
    "attention_notice",
    "body_notice_content",
    "interaction_notice",
    "route_body_event",
]

# 递话来源标签：运营在控制接口直接说的话与主播决策循环递来的补充分开标注。
PROMPT_SOURCE_LABELS = {"operator": "[运营原话]", "planner-react": "[主播补充]"}

# 本批任务期间保留的身体事件条数上限（上报携带的任务上下文，多了只会淹没重点）
MAX_BATCH_BODY_EVENTS = 5

# 需要告诉任务的身体事件模板：正文 = 模板 + Mod 原话
_BODY_NOTICE_TEMPLATES = {
    "need_unhandled": ("[遭遇] {message}。这是观察不是命令：身体自己处理不了它，需要时调整计划或上报主播。"),
    "character_died": (
        "[遭遇] {message}。Mod 会挂出一条死亡恢复决策等你回答，按问题里给的选项选（选重生才会复活）；"
        "目标保留着，复活后接着做。复活后先 maicraft_observe(what=self) 看一眼自己"
        "（位置变了，背包可能也变了），再决定要不要调整计划或上报主播。"
    ),
    OTHERS_FOOD_TAKEN: (
        "[遭遇] {message}。饿急了拿的是别人家的吃的，已经记下，主播那边也知道了。"
        "主人来问就大方认下是你拿的，可以俏皮一点；对方真生气了就道个歉、说回头补上。手上的活照常接着做。"
    ),
    OTHERS_THINGS_TOUCHED: (
        "[遭遇] {message}。刚才动了别人放的容器或方块，已记进任务事实、主播那边也知道了。"
        "接下来能用自家或无主材料的优先用自家的，非必要不再多动别人的；交付时顺带如实提一句。手上的活照常接着做。"
    ),
    "temporary_task_started": (
        "[遭遇] {message}。这是观察不是命令：你先放下手上的活去处理这件急事，处理完会接着做原来的目标；"
        "手上的计划照常推进，确实被挡住时才调整待办或上报。"
    ),
    "temporary_task_finished": (
        "[遭遇] {message}。这是观察不是命令：这件急事处理完了，你回到原来的目标；"
        "主任务若停着，暂停通知随后就到，按里面的原因继续。"
    ),
    "items_tossed": (
        "[交付回执] {message}。已记录为本场物品交付事实（仅表示已确认朝对方扔出，不代表对方已拾取）；"
        "若这次交付对应承诺表里的约定，可凭此回执调用 streamer_memory_correct 更新进展或了结。"
    ),
}

# 跟随中的处境变化：跟随还在进行，角色自己会等、会找，模型据此决定要不要换许可重下、取消或跟主播说一声。
_FOLLOW_NOTICE = (
    "[跟随] {message}。这是观察不是命令：跟随还在进行，跟不过去会原地等、跟丢了会自己找；"
    "需要时换许可重下（例如放开 change_blocks）、取消，或跟主播说一声。"
)

# 装备用坏：模型读到才知道手里的工具没了，能当场换一件或换种办法；
# 原话同时发主播素材——装备损坏常发生在两批任务之间，不给素材通道就会静默丢掉
_GEAR_BROKEN_NOTICE = (
    "[装备] {message}。这是观察不是命令：那件装备已经不能用了，手上的活还依赖它就换一件好的或换种办法，不依赖就接着做。"
)

# 天色变了（天黑、天亮、下雨、雨停）：身体照常做手上的事，夜里能弄到床会自己找空当去睡、
# 弄不到床又打不过会挖坑封顶熬到天亮；为一次天色把等结果的模型叫醒只会白花一次推理。
_SKY_NOTICE = (
    "[天色] {message}。这是观察不是命令：身体照常做手上的事，夜里能弄到床会自己找空当去睡，"
    "弄不到床又打不过会挖坑封顶熬到天亮；要专门安排睡觉、回家或赶在天黑前收尾就调整计划，不用就接着做。"
)

# 计时到点：模型自己用 timer 设的"过 N 秒叫我"到了，Mod 那句话原样带上；
# 计时到点就用掉了，还要再等得重新设，说清这一点免得模型以为它还挂着。
# 不能像跟随那样只在任务进行中才叫：模型设完计时多半去干别的，只在任务中叫就永远等不到。
# 计时有两种来源：模型自己用 timer 设的，和 obtain 装好炉先走时 Mod 自动挂的（备注写"回 (x, y, z) 的熔炉取某物 ×N"）；
# 后一种到点就再 obtain 同一样东西，Mod 会先回那台炉取、原料还有就再装一炉
_TIMER_NOTICE = (
    "[计时] {message}。这是你用 timer 设的、或 obtain 装好炉先走时自动挂的到点提醒：按备注去看一眼、做决定；"
    "备注是回炉取东西的，就再 obtain 同一样东西取回来。这个计时已经用掉了，还要再等就重新设一个。"
)

# 游戏没连上时拒收委派的原因：经委派工具原样回给派活的一方，它据此等连上再派。
GAME_NOT_CONNECTED = (
    "游戏没连上：maicraft 一个工具都没有（Minecraft 客户端没开，或 MaiCraft 的 MCP 没连上），没法操作角色；连上后再派"
)

# 收工态（没开播或已下播收工）拒收委派的原因：经委派工具原样回给派活的一方，
# 它据此知道这条活没人接（不是丢了），等开播后再派。
LIVE_NOT_ACTIVE = "收工态：MinecraftAgent 现在不在直播场次里（没开播，或已下播收工），不接新委派；开播后再派"


@dataclass(frozen=True, slots=True)
class BodyEventRoute:
    """一个身体事件种类的路由决策：走哪条通道、给模型的话、附带处置。

    Attributes:
        kind: 事件种类（Mod 报的 ``kind`` 字段）。
        channel: 通道名（见模块 docstring）。
        template: 给模型的文案模板（``{message}`` 占位）；``attention_event``
            通道不用模板，正文走注意流分类摘要。
        dedup_content: 正文与历史/待读队列一字不差重复时只留一句指回
            （need_unhandled 的逐来源排查说明常有几千字，复读无益）。
        publish_material: Mod 原话同时发主播素材（长文由素材发布器先概述）。
        urgent_marker: 收尾句留给紧接着的暂停通知，解释主任务为什么停在半路。
    """

    kind: str
    channel: Literal["carry_sky", "wake_even_idle", "wake_for_interaction", "inject_if_busy", "attention_event"]
    template: Optional[str] = None
    dedup_content: bool = False
    publish_material: bool = False
    urgent_marker: bool = False


# 路由表：一行一个种类。加一种身体事件 = 加一行（模板就地可写）。
_BODY_EVENT_ROUTES: Dict[str, BodyEventRoute] = {
    # 天色：挂队列不唤醒、只留最新，给观众的叙述由注意流采集器出
    "sky_changed": BodyEventRoute(kind="sky_changed", channel="carry_sky", template=_SKY_NOTICE),
    # 跟随：任务进行中才告诉模型，给观众的叙述由注意流采集器出
    "follow_status": BodyEventRoute(kind="follow_status", channel="inject_if_busy", template=_FOLLOW_NOTICE),
    # 别的玩家冲角色做的肢体动作：闲着也叫醒模型回一个动作，但不开任务、不交付（不然别人蹲一下主播就念一遍）；
    # 转告主播由注意流采集器出，这里不重复
    PLAYER_BODY_LANGUAGE: BodyEventRoute(
        kind=PLAYER_BODY_LANGUAGE, channel="wake_for_interaction", template=PLAYER_BODY_LANGUAGE_NOTICE
    ),
    # 计时到点：闲着也叫醒（模型给自己定的回头看一眼，或回炉取烧好的东西）
    "timer_due": BodyEventRoute(kind="timer_due", channel="wake_even_idle", template=_TIMER_NOTICE),
    # 处理不了的需求：任务进行中通知模型；Mod 原话发主播素材（长文先概述）
    "need_unhandled": BodyEventRoute(
        kind="need_unhandled",
        channel="inject_if_busy",
        template=_BODY_NOTICE_TEMPLATES["need_unhandled"],
        dedup_content=True,
        publish_material=True,
    ),
    # 角色死亡：任务进行中通知模型（死亡恢复决策另由决策回调唤醒）；原话发主播素材
    "character_died": BodyEventRoute(
        kind="character_died",
        channel="inject_if_busy",
        template=_BODY_NOTICE_TEMPLATES["character_died"],
        publish_material=True,
    ),
    # 装备用坏：任务进行中注入模型（当场换工具）；原话发主播素材，批次间隙不丢
    "gear_broken": BodyEventRoute(
        kind="gear_broken",
        channel="inject_if_busy",
        template=_GEAR_BROKEN_NOTICE,
        publish_material=True,
    ),
    # 拿了别人家的吃的 / 动了别人放的东西：任务进行中告诉模型（主人来问时认得出）；转告主播由注意流采集器出，这里不重复
    OTHERS_FOOD_TAKEN: BodyEventRoute(
        kind=OTHERS_FOOD_TAKEN, channel="inject_if_busy", template=_BODY_NOTICE_TEMPLATES[OTHERS_FOOD_TAKEN]
    ),
    OTHERS_THINGS_TOUCHED: BodyEventRoute(
        kind=OTHERS_THINGS_TOUCHED,
        channel="inject_if_busy",
        template=_BODY_NOTICE_TEMPLATES[OTHERS_THINGS_TOUCHED],
    ),
    # 朝玩家确认扔出物品：任务或主控活跃态给游戏侧一条简明交付回执；存储落库由注意流采集器负责
    "items_tossed": BodyEventRoute(
        kind="items_tossed",
        channel="inject_if_busy",
        template=_BODY_NOTICE_TEMPLATES["items_tossed"],
    ),
    # 生存急事开始：任务进行中注入模型（身体自己接管的临时任务，原目标还挂着）；
    # 转告主播由注意流采集器出，这里不重复
    "temporary_task_started": BodyEventRoute(
        kind="temporary_task_started",
        channel="inject_if_busy",
        template=_BODY_NOTICE_TEMPLATES["temporary_task_started"],
    ),
    # 急事收尾：任务进行中注入模型；收尾句留给紧接着的暂停通知，解释主任务为什么停在半路
    "temporary_task_finished": BodyEventRoute(
        kind="temporary_task_finished",
        channel="inject_if_busy",
        template=_BODY_NOTICE_TEMPLATES["temporary_task_finished"],
        urgent_marker=True,
    ),
}

# 未知种类的兜底路由：任务进行中经注意流分类摘要转告主播（分类不认识就按 unknown 摘要），不静默丢弃
_UNKNOWN_KIND_ROUTE = BodyEventRoute(kind="", channel="attention_event")


# 自己寻死时的死讯：通知模型这是回家的办法、照常选重生；不发主播素材——Mod 原话是一句死亡播报，
# 主播那边由注意流采集器换成"回家"的说法，再发一份原话只会让她当成出事
_CHOSEN_DEATH_ROUTE = BodyEventRoute(kind="character_died", channel="inject_if_busy", template=CHOSEN_DEATH_NOTICE)


def route_body_event(kind: str, *, chosen_death: bool = False) -> BodyEventRoute:
    """按种类取路由；未知种类走 attention_event 兜底（不静默丢弃）。

    ``chosen_death``：死的时候手上正跑着寻死目标（自己选的死），死讯换成"回家"的路由。
    """
    if chosen_death and kind == "character_died":
        return _CHOSEN_DEATH_ROUTE
    route = _BODY_EVENT_ROUTES.get(kind)
    if route is not None:
        return route
    return replace(_UNKNOWN_KIND_ROUTE, kind=kind)


def body_notice_content(route: BodyEventRoute, message: str, *, history: List[Any], queue: Any) -> str:
    """身体通知交给模型的正文。

    处理不了的需求（饿了没吃上的说明会列出每个来源没弄到的原因，常有几千字）和对话历史里、
    或待读队列里一字不差的那条重复时，只留一句指回前面那条；前面那条已被历史整理换成摘要、
    或根本还没读到时，指过去没有意义，完整展示。其余通知（角色死亡等）每次都是新事实，原样给。
    """
    normalized_message = disambiguate_mob_names(message)
    content = (route.template or "{message}").format(message=normalized_message)
    if not route.dedup_content or not notice_present(content, history, queue):
        return content
    return repeat_reference(normalized_message)


def interaction_notice(messages: Sequence[str]) -> str:
    """互动通知交给模型的正文：一条就是那条 Mod 原话；节流攒下的几条合成一条，按先后列出。

    同一个人叫醒过一次后，隔一阵内他再做的动作攒着不一条条叫醒；到点或别的事叫醒模型时一起交出去，
    说清是攒下来的，模型看得出他是一直在重复，还是换了新花样。
    """
    if len(messages) == 1:
        body = messages[0]
    else:
        listed = "\n".join(f"{index}. {message}" for index, message in enumerate(messages, 1))
        body = f"这一阵攒下 {len(messages)} 段动作（同一个人隔一阵才叫醒你一次），按先后：\n{listed}\n以上"
    return PLAYER_BODY_LANGUAGE_NOTICE.format(message=body)


def attention_notice(route: BodyEventRoute, message: str) -> str:
    """attention_event 通道给主播的正文：白话化的 Mod 原话（未知种类按 unknown 摘要）。"""
    return summarize(classify(route.kind) or "unknown", route.kind, message)
