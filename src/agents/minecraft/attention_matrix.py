"""MaiCraft 任务事件的分类表：事件流里哪些是值得向观众叙述的身体遭遇。

## 为什么需要这一层

MaiCraft v1 的事件流里大部分是目标运行的处境变化（开始、提问、暂停、结束），那是游戏 Agent
的任务通道，主播的叙事不需要。和身体有关的有这几种：挨了一阵打（谁打的、几下、掉了多少血，
一段只来一条、不分开始结束）、换了维度、生存需求插进来的临时任务开始与结束（自卫、夜里封顶自保、
退离边沿）、角色自己处理不了的需求（饿了没吃上、封顶没封上）、角色死亡；装备用坏、探索途中的发现、
跟随中的处境变化与天色变了（天黑、天亮、下雨、雨停）也是主播能讲的经历；别的玩家冲角色做的肢体动作
（蹲起、挥手、拍一下、扔东西过来）是有人找她玩，单独成一种，不和挨打混在一起；别的玩家用了一下
机器与机关（拉杆、按钮、开机器或箱子界面）是有人动了机器，也不是威胁类遭遇。`maicraft_attention` 采集器只把这些转成 `game.body.*` 事件，任务通道的事件留在上游。

事件流里剩余种类的去向三分（判据）：
- 步进完成（`step_finished`）：主播可讲的进展——画面在动、Mod 自带结论句（如"采集完成：8 个
  橡木原木进了背包"）——转成 `game.milestone`，走主播侧现成的订阅与落库；
- 目标开始/提问/暂停/继续：游戏 Agent 的任务通道，留在上游；
- 目标完成/失败/卡住（`stalled`）：不经这里——完成与失败走 `game.report`（自带主播唤醒），
  卡住由游戏 Agent 记录中间态并转发"有目标停着没动静"。

提醒（快溺水、装备快坏、黑暗里反复挨打这类）是写给游戏 Agent 的维护提示，证据在 observe(self) 里，
不是遭遇本身；转给主播只会变成一串重复的"身体事件"，把真正的挨打和死亡挤掉，所以不进叙事通道。

计时到点（`timer_due`）同理：那是游戏 Agent 用 timer 给自己定的"过 N 秒回头看一眼"，备注是它写给自己的
（"看炉子烧好没"），画面里什么都没发生；到点后它去看、去做，取出东西、交付这些后续才是主播能讲的，
会照常走步进完成与 `game.report`。提前把一句自备忘念给观众，只会和随后的真进展说两遍，所以也不进叙事通道。

## 契约

- `classify()` 返回 `None` = 这条事件不进入叙事通道（目标运行的处境变化、提醒、计时到点）；
- 未知事件种类归 `unknown` 且保留 `source_event_type`，所以**上游加新事件种类不会让本系统的事件类型集合漂移**；
- `summarize()` 只陈述事件里有的事实，并写成观众听得懂的白话：Mod 那句话是写给游戏 Agent 的
  （"插入自卫""回到打点""位移 1 格"），主播照念观众听不懂，所以内部说法换成白话或去掉，
  坐标、血量、格数这些数字一律不进叙事通道（数量限定换成"附近"这类说法，范围限定不丢）。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from src.modules.events.names import CoreEvents

#: 叙事种类 → 事件名（事件名一律引用 CoreEvents 常量，不写字面量）
KIND_TO_EVENT: Dict[str, str] = {
    "attacked": CoreEvents.GAME_BODY_ATTACKED,
    "attack_ended": CoreEvents.GAME_BODY_ATTACK_ENDED,
    "died": CoreEvents.GAME_BODY_DIED,
    "respawned": CoreEvents.GAME_BODY_RESPAWNED,
    "reflex_started": CoreEvents.GAME_BODY_REFLEX_STARTED,
    "reflex_finished": CoreEvents.GAME_BODY_REFLEX_FINISHED,
    "dimension_changed": CoreEvents.GAME_BODY_DIMENSION_CHANGED,
    "need_unhandled": CoreEvents.GAME_BODY_NEED_UNHANDLED,
    "unknown": CoreEvents.GAME_BODY_UNKNOWN,
    # 语义稳定的上游种类有各自的事件名：主播按种类认领叙事素材，不再挤在 unknown 里
    "gear_broken": CoreEvents.GAME_BODY_GEAR_BROKEN,
    "discovered": CoreEvents.GAME_BODY_DISCOVERED,
    "follow_status": CoreEvents.GAME_BODY_FOLLOW_STATUS,
    "sky_changed": CoreEvents.GAME_BODY_SKY_CHANGED,
    "player_body_language": CoreEvents.GAME_BODY_PLAYER_BODY_LANGUAGE,
    "player_block_use": CoreEvents.GAME_BODY_PLAYER_BLOCK_USE,
    "others_food_taken": CoreEvents.GAME_BODY_OTHERS_FOOD_TAKEN,
    "others_things_touched": CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
    "rare_sighted": CoreEvents.GAME_BODY_RARE_SIGHTED,
    "items_tossed": CoreEvents.GAME_BODY_ITEMS_TOSSED,
    # 步进完成不进身体事件通道，转 game.milestone（主播可讲的进展）
    "milestone": CoreEvents.GAME_MILESTONE,
}

#: 已经是"结局面"的种类（主播据此把措辞从"正在"改成"刚才"）；肢体动作是 Mod 等一段做完
#: （1.5 秒没新动作）才发的，到主播这里已经是"刚才"；机器操作 Mod 等安静 2 秒发合并条、
#: 朝玩家扔出物品同样在确认扔出后才发
RESOLVED_KINDS = frozenset(
    {"attack_ended", "respawned", "reflex_finished", "player_body_language", "player_block_use", "items_tossed"}
)

#: 事件种类 → 叙事种类。生存需求的临时任务就是"身体先停下手上的活处理急事"，对应本能接管。
_SOURCE_KINDS: Dict[str, str] = {
    # 一阵挨打 Mod 只发一条（按来源归并，安静 5 秒或每 10 秒发一次），没有"打完了"那一条，所以只用 attacked。
    # 别的玩家轻轻拍一下不进 hurt（Mod 把它算进肢体动作），所以 hurt 只剩真挨打。
    "hurt": "attacked",
    # 别的玩家冲角色做的肢体动作：有人找她玩，不是挨打；一句话由注意流采集器按玩家互动的说法另拼
    "player_body_language": "player_body_language",
    # 别的玩家用了一下机器与机关：有人动了机器，是好奇的正常玩法，不是威胁类遭遇；
    # 一句话由注意流采集器按机器操作的说法另拼
    "player_block_use": "player_block_use",
    "dimension_changed": "dimension_changed",
    "temporary_task_started": "reflex_started",
    "temporary_task_finished": "reflex_finished",
    "need_unhandled": "need_unhandled",
    # 角色血量见底进了死亡流程：Mod 只发这一条，重生后接着做原来的目标，不另发重生事件。
    "character_died": "died",
    # 步进完成与开出稀罕战利品都是主播当场可讲的进展（画面有货、自带结论句），转 milestone 通道
    "step_finished": "milestone",
    "rare_loot_found": "milestone",
    # 装备用坏、探索发现、跟随处境变化、天色变化都有稳定语义，各自成一种叙事；
    # 上游再加新种类仍归 unknown 兜底
    "gear_broken": "gear_broken",
    "discovered": "discovered",
    "follow_status": "follow_status",
    "sky_changed": "sky_changed",
    "rare_sighting": "rare_sighted",
    "items_tossed": "items_tossed",
}

#: 目标运行的处境变化与死亡恢复决策的执行结果：游戏 Agent 的任务通道，不进叙事通道
# （步进完成除外——它转 milestone）。目标完成/失败不经这里，交付与升级走 game.report；
# 卡住（stalled，Mod 侧"长时间没有新事件仍未结束"）同样归任务通道：记录中间态与
# "有目标停着没动静"的叙事转发由游戏 Agent 处理，不走身体事件分类。
_GOAL_KINDS = frozenset(
    {"started", "step_started", "asked", "paused", "resumed", "finished", "stalled", "death_recovery_applied"}
)

#: 写给游戏 Agent 自己的：维护提示（证据在 observe(self) 里）与计时到点（它给自己定的回头看一眼），
#: 都不是遭遇，不进叙事通道；计时到点后游戏 Agent 去做的事另走步进完成与交付，主播从那里讲。
_SILENT_KINDS = frozenset({"reminder", "timer_due"})

#: 每种叙事的开头：说清这是什么性质的事，用观众听得懂的白话（不说"身体""角色"这类幕后说法）。
#: 挨打的原话本身就是"被苦力怕炸到一下"，不另加开头。
_LEADS: Dict[str, str] = {
    "dimension_changed": "换了个维度",
    "reflex_started": "先放下手上的事",
    "reflex_finished": "急事处理完了",
    "need_unhandled": "有件事没办成",
    "died": "死了",
}

#: 叙事种类自己没配开头时按上游种类补的开头（种类值与上游名相同的四种在 _SOURCE_LEADS 也能命中）：
#: 给一个说清性质的开头，不让它读成"身体事件：xxx"
_SOURCE_LEADS: Dict[str, str] = {
    "gear_broken": "装备用坏了",
    "discovered": "发现了新东西",
    "follow_status": "跟着人走时",
    # 天黑、天亮、下雨、雨停是观众在画面里也看得见的变化，主播能顺着接"天黑了该找地方睡了"这类话；
    # Mod 只在变的那一刻发一条，一个游戏日不过几条，不会像提醒那样刷屏，所以进叙事通道而不是静默。
    "sky_changed": "天色变了",
    # 有人动了机器：机器操作的原话里有次数，白话化把带数字的分句去掉后靠这个开头兜底
    "player_block_use": "有人动了机器",
    "stalled": "手上的事好一阵没进展了",
}

#: 原话是写给游戏 Agent 的操作提示（"用 goal 按编号看它在做什么，不会动了就取消"），观众听不懂：只说开头
_LEAD_ONLY_SOURCES = frozenset({"stalled"})

#: 什么都对不上时的说法：上游加了新事件种类、又没有原话
_FALLBACK = "游戏里有了新动静"

#: 只有战斗/自卫类的本能接管才是“此刻有危险”；睡觉、吃饭、退回安全处等生存调度不算
_DANGER_REFLEX_RE = re.compile(
    r"自卫|被威胁|威胁|被怪盯上|追兵|追杀|敌对|战斗|迎战|反击|还击|打过来|遭攻击|被攻击|袭击"
)

# ---------------------------------------------------------------------------
# 白话化：把 Mod 写给游戏 Agent 的那句话改成观众听得懂的说法
# ---------------------------------------------------------------------------

#: 括号里的补充说明；先单独清洗，整段都说得出口才保留
_ASIDE = re.compile(r"[（(]([^（）()]*)[）)]")
#: 括号清洗后在原句里留下的占位记号（\x00 不会出现在 Mod 的中文原话里）
_ASIDE_MARK = re.compile(r"\x00(\d+)\x00")
#: 句首的玩家名（"Dev被蜘蛛杀死了" 的 Dev）：观众只需要知道被什么杀死
_PLAYER_NAME = re.compile(r"^[A-Za-z0-9_]{2,16}(?=被)")
#: 只给游戏 Agent 用的说法：打点、位移、目标编号、步号、能力 ID、物品标签、操作提示，
#: 以及全大写下划线的内部状态码（"睡觉，CHOOSE_BED" 这类 Mod 写给执行侧的步骤码）
_AGENT_ONLY = re.compile(
    r"打点|位移|游标|第\s*\d+\s*步|目标\s*\d+|按编号|用 goal|它下的目标|看现场决定|maicraft:|#c:"
    r"|[A-Z]{2,}_[A-Z_]{2,}"
)
#: 剩下的任何数字都是遥测（血量、格数、秒数），不念给观众
_DIGITS = re.compile(r"\d")
#: 还没换成中文名的方块、物品、群系 ID
_RAW_ID = re.compile(r"[a-z_]+:[a-z0-9_/]+")

#: 整句换掉的说法：Mod 的术语 → 观众听得懂的话；空串 = 这句是重复或幕后信息，去掉
_PHRASES: Dict[str, str] = {
    "被威胁": "被怪盯上了",
    "插入自卫": "先自卫",
    "已撤离": "跑开了",
    "自卫结束": "打完了",
    "没见打倒哪只": "没打倒哪只",
    "角色死了": "",
    "睡觉没有完成": "",
    "回到打点": "",
    "装备用坏了": "",
    # 夜里睡觉的临时任务收尾原话把角色说成可以让渡的东西（场107 实证
    # "夜里被新指令叫醒，起身让出身体"），换成直白的起身说法
    "起身让出身体": "起来接着干",
}

#: 常见工具与护甲：材质 + 种类拼中文名（模组物品不在表里，原样去掉命名空间交给主播念）
_MATERIALS: Dict[str, str] = {
    "wooden": "木",
    "stone": "石",
    "iron": "铁",
    "golden": "金",
    "diamond": "钻石",
    "netherite": "下界合金",
    "leather": "皮革",
    "chainmail": "锁链",
}
_GEAR: Dict[str, str] = {
    "pickaxe": "镐",
    "axe": "斧",
    "shovel": "锹",
    "hoe": "锄",
    "sword": "剑",
    "helmet": "头盔",
    "chestplate": "胸甲",
    "leggings": "护腿",
    "boots": "靴子",
}

#: 常见群系的中文名（不在表里的去掉命名空间原样给）
_BIOMES: Dict[str, str] = {
    "plains": "平原",
    "forest": "森林",
    "birch_forest": "白桦森林",
    "dark_forest": "黑森林",
    "taiga": "针叶林",
    "old_growth_spruce_taiga": "原始云杉针叶林",
    "snowy_plains": "雪原",
    "snowy_taiga": "积雪针叶林",
    "desert": "沙漠",
    "savanna": "热带草原",
    "jungle": "丛林",
    "swamp": "沼泽",
    "mangrove_swamp": "红树林沼泽",
    "river": "河流",
    "beach": "沙滩",
    "ocean": "海洋",
    "deep_ocean": "深海",
    "warm_ocean": "暖水海洋",
    "cherry_grove": "樱花树林",
    "meadow": "草甸",
    "badlands": "恶地",
    "mushroom_fields": "蘑菇岛",
    "lush_caves": "繁茂洞穴",
    "dripstone_caves": "溶洞",
    "deep_dark": "深暗之域",
    "nether_wastes": "下界荒地",
    "crimson_forest": "绯红森林",
    "warped_forest": "诡异森林",
    "soul_sand_valley": "灵魂沙峡谷",
    "basalt_deltas": "玄武岩三角洲",
    "the_end": "末地",
}


def _plain_id(raw_id: str) -> str:
    """去掉 ``minecraft:`` 命名空间；模组物品保留命名空间，主播能看出是哪个模组的东西。"""
    return raw_id.split(":", 1)[1] if raw_id.startswith("minecraft:") else raw_id


def item_name(raw_id: str) -> str:
    """物品 ID → 念得出口的名字：常见工具护甲拼中文（``minecraft:iron_pickaxe`` → "铁镐"），其余去掉原版命名空间。"""
    material, _, gear = _plain_id(raw_id).partition("_")
    if material in _MATERIALS and gear in _GEAR:
        return f"{_MATERIALS[material]}{_GEAR[gear]}"
    return _plain_id(raw_id)


def biome_name(raw_id: str) -> str:
    """群系 ID → 中文名；表里没有的去掉原版命名空间原样给。"""
    return _BIOMES.get(_plain_id(raw_id), _plain_id(raw_id))


#: 常见维度的中文名（表里没有的按"没认出维度"处理，调用方据此不写维度）
_DIMENSIONS: Dict[str, str] = {
    "minecraft:overworld": "主世界",
    "minecraft:the_nether": "下界",
    "minecraft:the_end": "末地",
}


def dimension_name(raw_id: str) -> str:
    """维度 ID → 中文名；表里没有的返回空串。"""
    return _DIMENSIONS.get(raw_id, "")


def _health_words(remaining: float) -> str:
    """还剩多少血 → 处境白话（满血 20 点）；血还多时不值一提，返回空串。"""
    if remaining <= 4:
        return "血快没了"
    if remaining <= 10:
        return "血掉了不少"
    return ""


def _hearts_words(hearts: int) -> str:
    """一次遭遇大约掉了几颗心 → 白话。"""
    if hearts <= 0:
        return "没掉血"
    return "掉了点血" if hearts <= 3 else "掉了一大截血"


#: 容易在受击/死亡事件里被模型误解为友方的模组敌对生物译名纠偏表：
#: 车万女仆语言包把敌对野生妖精 touhou_little_maid:fairy 译成"女仆妖精"，模型易误解成己方女仆，
#: 统一替换为明确标明野生敌对属性的"野生敌对妖精"（不触碰单独出现的"女仆"）。
_DISAMBIGUATE_MOB_NAMES: Tuple[Tuple[str, str], ...] = (
    ("touhou_little_maid:fairy", "野生敌对妖精"),
    ("女仆妖精", "野生敌对妖精"),
)


def disambiguate_mob_names(text: str) -> str:
    """将易误解为友方的模组敌对生物名称替换为明确标注野生敌对属性的名称。"""
    result = str(text or "")
    for raw_name, clear_name in _DISAMBIGUATE_MOB_NAMES:
        if raw_name in result:
            result = result.replace(raw_name, clear_name)
    return result


def _rewrite_clause(clause: str) -> str:
    """一个分句 → 观众听得懂的说法；返回空串表示这句不念（幕后说法、遥测或重复）。"""
    text = disambiguate_mob_names(_PLAYER_NAME.sub("", clause.strip()))
    if text in _PHRASES:
        return _PHRASES[text]
    # 数量限定换成"附近"，范围限定本身要保留："32 格内没有能睡的床" → "附近没有能睡的床"
    text = re.sub(r"\d+\s*格内", "附近", text)
    gear = re.fullmatch(r"(?:mainhand|offhand|head|chest|legs|feet)\s*的\s*(\S+?)\s*耐久打空消灭了", text)
    if gear:
        return f"{item_name(gear.group(1))}坏了"
    biome = re.fullmatch(r"发现群系\s*(\S+)", text)
    if biome:
        return biome_name(biome.group(1))
    hearts = re.fullmatch(r"掉了约\s*(\d+)\s*颗心", text)
    if hearts:
        return _hearts_words(int(hearts.group(1)))
    remaining = re.fullmatch(r"还剩\s*(\d+(?:\.\d+)?)\s*点", text)
    if remaining:
        return _health_words(float(remaining.group(1)))
    if re.fullmatch(r"掉了\s*\d+(?:\.\d+)?\s*点血", text):
        return ""
    # 次数只分"一下"和"好几下"："被骷髅射中 3 下" → "被骷髅射中好几下"
    text = re.sub(r"(?<![\d.])\s*1\s*下", "一下", text)
    text = re.sub(r"\s*\d+\s*下", "好几下", text)
    if _AGENT_ONLY.search(text) or _DIGITS.search(text) or _RAW_ID.search(text):
        return ""
    return text


def _clean_aside(inner: str) -> Optional[str]:
    """括号里的补充说明整段都说得出口才保留；只要有一句被去掉就整段不要，免得留下没头没尾的半截话。"""
    parts = [part.strip() for part in _CLAUSE_BREAK.split(inner) if part.strip()]
    rewritten = [_rewrite_clause(part) for part in parts]
    if not rewritten or any(not part for part in rewritten):
        return None
    return "，".join(rewritten)


def plain_detail(message: str) -> str:
    """Mod 写给游戏 Agent 的那句话 → 观众听得懂的白话（去掉观察编号、坐标、数字与幕后说法）。"""
    asides: List[Optional[str]] = []

    def stash(match: "re.Match[str]") -> str:
        asides.append(_clean_aside(match.group(1)))
        return f"\x00{len(asides) - 1}\x00"

    text = _ASIDE.sub(stash, _OBSERVATION_IDS.sub("", str(message or "")))
    kept: List[str] = []
    for clause in _CLAUSE_BREAK.split(text):
        if not clause.strip():
            continue
        own = _ASIDE_MARK.sub("", clause)
        attached = [asides[int(index)] for index in _ASIDE_MARK.findall(clause)]
        notes = [note for note in attached if note]
        rewritten = _rewrite_clause(own) if own.strip() else ""
        if rewritten:
            kept.append(rewritten + "".join(f"（{note}）" for note in notes))
        elif notes:
            # 正句被去掉、括号里的说明还在（"角色死了（被蜘蛛杀死了）"）：说明本身就是要讲的事
            kept.extend(notes)
    return "，".join(dict.fromkeys(kept))


# 括号里的三维坐标（"（-311, 59, 73）"）附在动作分句中间时，只剥掉括号坐标，不把整句"打开战利品箱……开出了海洋之心"误杀。
_PARENTHESIZED_COORDINATES = re.compile(
    r"\s*[（(]\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*[)）]"
)
# 一个分句里裸写出现"x, y, z"三个整数就是坐标遥测分句：整句去掉，不在半句话里留下"停在了"这种残片。
_COORDINATES = re.compile(r"-?\d+\s*,\s*-?\d+\s*,\s*-?\d+")
# 括号里的观察编号（e12、b5 这类）是给游戏 Agent 指东西用的，念给观众没有意义，去掉括号连同编号。
_OBSERVATION_IDS = re.compile(r"\s*[（(][a-z]\d+[）)]")
# 只按中文标点与分号、冒号断句；英文逗号不断，否则坐标本身会被拆开。
# 英文冒号后面紧跟字母数字时是物品、方块、能力的 ID（minecraft:oak_log、"第 3 步（maicraft:build）"），
# 不断开，否则重组后变成"minecraft，oak_log"念给观众。
_CLAUSE_BREAK = re.compile(r"[，；：;]|:(?![\w./-])")


def classify(source_event_type: str) -> Optional[str]:
    """事件种类 → 叙事种类；不进入叙事通道返回 ``None``。"""
    source = str(source_event_type or "")
    if not source or source in _GOAL_KINDS or source in _SILENT_KINDS:
        return None
    return _SOURCE_KINDS.get(source, "unknown")


def is_dangerous_reflex(message: str) -> bool:
    """判断一条临时生存任务的原话是否属于战斗/自卫类即时危险；睡觉、吃饭等不算。"""
    return bool(_DANGER_REFLEX_RE.search(str(message or "")))


def without_coordinates(text: str) -> str:
    """去掉括号里的坐标与观察编号，并删掉裸写坐标的分句（"被威胁，插入自卫：打点在 3, 64, 9" → "被威胁，插入自卫"）。"""
    plain = disambiguate_mob_names(_PARENTHESIZED_COORDINATES.sub("", _OBSERVATION_IDS.sub("", str(text or ""))))
    clauses = [clause.strip() for clause in _CLAUSE_BREAK.split(plain)]
    return "，".join(clause for clause in clauses if clause and not _COORDINATES.search(clause))


def summarize(kind: str, source_event_type: str, message: str) -> str:
    """一句观众听得懂的中文：说清性质的开头，加上白话化后的原话；原话说不出口时只说开头。"""
    lead = _LEADS.get(kind) or _SOURCE_LEADS.get(source_event_type) or ""
    detail = "" if source_event_type in _LEAD_ONLY_SOURCES else plain_detail(message)
    if lead and detail.startswith(lead):
        # 原话开头和叙事开头重复（"装备用坏了，铁镐坏了"）时不说两遍
        detail = detail[len(lead) :].lstrip("，")
    if lead and detail:
        return f"{lead}：{detail}"
    return lead or detail or _FALLBACK


_BEARING_ASIDE = re.compile(
    r"[（(]\s*(脚边|(?:左前方|右前方|左后方|右后方|前方|后方|左侧|右侧|上方|下方)(?:\s*\d+\s*格)?)\s*[）)]\s*$"
)
_BLOCK_COUNT = re.compile(r"\s*\d+\s*块")


def _extract_bearing(message: str) -> str:
    """从目击消息尾部括号提取相对方位白话，剥掉具体格数与观察编号。"""
    cleaned = _OBSERVATION_IDS.sub("", str(message or "")).strip()
    match = _BEARING_ASIDE.search(cleaned)
    if match is None:
        return ""
    raw = match.group(1)
    if raw == "脚边":
        return "就在脚边"
    direction = re.sub(r"\s*\d+\s*格$", "", raw).strip()
    return f"在{direction}" if direction else ""


def rare_sighting_line(event: Dict[str, Any]) -> Tuple[str, str]:
    """把上游 ``rare_sighting`` 事件转成直播白话与细类标识 ``(summary, sighting_kind)``。

    角色在眼前视野里撞见 Boss 或露出天然稀有矿脉时，去掉观察编号与坐标格数遥测，
    保留目标中文名、是否成片以及相对方位，供即时反应当场惊呼并提醒规划器下发采掘或应对任务。
    """
    raw_facts = event.get("rare_sighting")
    facts: Dict[str, Any] = raw_facts if isinstance(raw_facts, dict) else {}
    category = str(facts.get("category") or "").strip()
    name = str(facts.get("name") or "").strip()
    target_id = str(facts.get("target_id") or "").strip()
    if not name and target_id:
        name = item_name(target_id)
    count_raw = facts.get("count")
    count = count_raw if isinstance(count_raw, int) and not isinstance(count_raw, bool) else 1
    message = str(event.get("message") or "")
    bearing = _extract_bearing(message)
    where_suffix = f"（{bearing}）" if bearing else ""

    if category == "boss":
        return f"眼前撞见了{name or '强敌'}{where_suffix}", "boss"
    if category == "rare_ore":
        amount = "好几块" if count > 1 else ""
        return f"眼前露出了{name or '稀有矿石'}{amount}{where_suffix}", "rare_ore"

    # 旧格式或缺结构化字段时回退清洗原话，剥掉块数与格数数字
    stripped = _BEARING_ASIDE.sub("", _OBSERVATION_IDS.sub("", message))
    stripped = _BLOCK_COUNT.sub("好几块", stripped)
    fallback = plain_detail(stripped)
    line = f"{fallback}{where_suffix}" if fallback else f"眼前撞见了罕见目标{where_suffix}"
    return line, category or "rare"


_ID_AFTER_NAME = re.compile(r"(?<=[A-Za-z0-9_])\s*[（(][a-z]\d+[）)](?=[^\s，；：。、,;:])")


def items_tossed_line(event: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """把上游 ``items_tossed`` 事件转成客观交付事实句与结构化明细 ``(summary, facts)``。

    角色用 ``body_language(operation="toss")`` 朝某玩家确认扔出物品后，Mod 发出该事实事件：
    剥除括号坐标与观察编号，保留对方名字、数量与物品标识，只陈述“朝谁扔出了什么几件”，
    不虚构对方已拾取或已收下，供存储记录落库 ``item_delivery`` 与场内承诺核验。
    """
    raw_facts = event.get("items_tossed")
    facts: Dict[str, Any] = {}
    if isinstance(raw_facts, dict):
        for key, value in raw_facts.items():
            if key == "items" and isinstance(value, list):
                facts[key] = [dict(item) for item in value if isinstance(item, dict)]
            elif key == "at" and isinstance(value, dict):
                facts[key] = dict(value)
            else:
                facts[key] = value

    raw_message = str(event.get("message") or "")
    stripped_ids = _OBSERVATION_IDS.sub("", _ID_AFTER_NAME.sub(" ", raw_message))
    cleaned = _PARENTHESIZED_COORDINATES.sub("", stripped_ids).strip().rstrip("。")
    if cleaned:
        return cleaned, facts

    target = str(facts.get("to") or "").strip() or "玩家"
    raw_items = facts.get("items") if isinstance(facts.get("items"), list) else []
    parts: List[str] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or item.get("item") or "").strip() or "物品"
        count_raw = item.get("count")
        count = count_raw if isinstance(count_raw, int) and not isinstance(count_raw, bool) and count_raw > 0 else 1
        parts.append(f"{count} 个 {item_id}")
    things = "、".join(parts) if parts else "物品"
    return f"朝 {target} 扔出了 {things}", facts


__all__ = [
    "KIND_TO_EVENT",
    "RESOLVED_KINDS",
    "biome_name",
    "classify",
    "disambiguate_mob_names",
    "is_dangerous_reflex",
    "item_name",
    "items_tossed_line",
    "plain_detail",
    "rare_sighting_line",
    "summarize",
    "without_coordinates",
]
