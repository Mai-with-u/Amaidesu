"""主播"看一眼游戏"的精简视图：从 ``observe(self)`` 与 ``observe(scene)`` 里取出直播叙事用得上的事实。

主播的职责是把身体在做什么、遇到了什么讲给观众听，不替身体做工程判断。观察里的观察编号、
相对方位、俯视网格是给游戏 Agent 规划用的，交给主播只会让它去猜坐标。这里只保留：身体状态、
背包物品与数量、身边的生物与设施（近处的才算"身边"）、远处的生物（只按种类报只数）、时段天气。
上游没给的字段不写（缺失是"未知"，不是"没有"），读取失败照实写出原因。

身边的生物带上认得出它是谁的事实：驯服的是谁的、坐着没有、命名牌上的名字，以及模组报的身份
（车万女仆的皮肤名、女仆墓碑上写的名字）。主播靠这些才分得清"跟着我的那只女仆"和路过的生物，
看到墓碑也知道是谁的。观察编号只用来把模组的这些信息并到同一只实体上，不交给主播。

另附一行记住的地点（``observe(world_memory)`` 里的地点名，只列几个、不带坐标）：被问到"传送门在哪"时，
主播得先知道记没记过，才分得清是说"记过，我去看看"还是"还没记"；坐标与怎么去交给游戏 Agent 查。
这一行不进一句话现场——嘴只讲眼前的事，不翻记忆。
"""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.modules.types.game_situation import NearbyPlace

from .attention_matrix import biome_name, item_name
from .known_places import base_summary
from .maicraft import MaicraftReply
from .mod_facts import chain_mining_text, low_gear_bar_note, mod_features_text

__all__ = [
    "HOSTILE_KINDS",
    "NEARBY_BLOCKS",
    "OWNER_SELF",
    "described_entity",
    "STATUS_AROUND",
    "STATUS_AWAY",
    "STATUS_DEAD",
    "STATUS_NEARBY",
    "entity_label",
    "entity_things",
    "kind_of",
    "glance_brief",
    "glance_scene",
    "glance_self",
    "glance_world_memory",
    "glance_worth_seeing",
    "nearby_player_names",
    "online_player_names",
    "visible_nearby_player_names",
    "REMEMBERED_PLACES_MAX",
    "REMEMBERED_PLACES_TTL_S",
    "RememberedPlacesCache",
]

# 直播里说"身边"的范围：再远的生物与设施观众在画面里也看不清，主播提起来只会让人困惑。
NEARBY_BLOCKS = 24

# 现场描述的长度上限：它要塞进主播的事实快照，卡总共只有几百字。
# 背包清单不在此限内——它必须全量列完，截断等于把"包里没有某样东西"藏起来。
BRIEF_MAX_CHARS = 300

# 速览里最多列几个记住的地点：主播只需要知道"记过哪些"，速览每轮都进她的参考段，列全了会越攒越长
REMEMBERED_PLACES_MAX = 6

# 记住的地点最多隔多久真读一次（秒）：Mod 读世界记忆要在游戏客户端线程上把几千条记录排序、拼成一大段，
# 速览却十几秒就要一次、只用得上几个地点名；记地点、换存档、重连时另有作废，不靠这个时长兜
REMEMBERED_PLACES_TTL_S = 300.0

_DIMENSIONS: Dict[str, str] = {
    "minecraft:overworld": "主世界",
    "minecraft:the_nether": "下界",
    "minecraft:the_end": "末地",
}

#: 常见生物的中文名（模组生物不在表里，原样去掉命名空间交给主播念）
_MOBS: Dict[str, str] = {
    "zombie": "僵尸",
    "husk": "尸壳",
    "drowned": "溺尸",
    "skeleton": "骷髅",
    "stray": "流浪者",
    "creeper": "苦力怕",
    "spider": "蜘蛛",
    "cave_spider": "洞穴蜘蛛",
    "enderman": "末影人",
    "witch": "女巫",
    "slime": "史莱姆",
    "phantom": "幻翼",
    "ghast": "恶魂",
    "blaze": "烈焰人",
    "pillager": "掠夺者",
    "vindicator": "卫道士",
    "cow": "牛",
    "pig": "猪",
    "sheep": "羊",
    "chicken": "鸡",
    "horse": "马",
    "wolf": "狼",
    "cat": "猫",
    "fox": "狐狸",
    "bee": "蜜蜂",
    "goat": "山羊",
    "rabbit": "兔子",
    "villager": "村民",
    "iron_golem": "铁傀儡",
    "squid": "鱿鱼",
    "glow_squid": "发光鱿鱼",
    "cod": "鳕鱼",
    "salmon": "鲑鱼",
    "axolotl": "美西螈",
    "bat": "蝙蝠",
    "chest_minecart": "运输矿车",
    "lootr_minecart": "箱子矿车",
    "item": "掉落物",
    "player": "玩家",
}

#: 模组生物的精确中文译名（按带命名空间完整 ID 匹配，避免与其他模组同名实体混淆）：
#: 车万女仆的野生妖精（touhou_little_maid:fairy）是敌对怪物，游戏语言包直译"女仆妖精"极易被误解成己方女仆，
#: 必须明确标注"野生敌对"属性以与己方驯服女仆（touhou_little_maid:maid）清晰区分。
_MOD_MOBS: Dict[str, str] = {
    "touhou_little_maid:fairy": "野生敌对妖精",
}

#: 已知敌对模组生物的完整 ID 集合（用于 distant_entities 计数通道精确过滤，不误伤其他模组同名实体）
_MOD_HOSTILE_IDS: frozenset[str] = frozenset({"touhou_little_maid:fairy"})

#: 原版敌对生物的裸名（去命名空间后的 ID）：含永远敌对的与受激才敌对的（末影人、猪灵、蜘蛛等），拿不准的敌对家族从宽收进来。
#: 计数通道（``distant_entities``）里 Mod 对未逐只列出的实体只给种类计数、无敌对标记，Amaidesu 无从靠标记识别，
#: 只能按这份名单过滤计数键；名单外的模组敌对会漏网（接受），Mod 给计数加敌对标记是将来更优解。
HOSTILE_KINDS: frozenset[str] = frozenset(
    {
        "blaze",
        "bogged",
        "breeze",
        "cave_spider",
        "creaking",
        "creeper",
        "drowned",
        "elder_guardian",
        "ender_dragon",
        "enderman",
        "endermite",
        "evoker",
        "ghast",
        "giant",
        "guardian",
        "hoglin",
        "husk",
        "illusioner",
        "magma_cube",
        "phantom",
        "piglin",
        "piglin_brute",
        "pillager",
        "ravager",
        "shulker",
        "silverfish",
        "skeleton",
        "spider",
        "slime",
        "stray",
        "vex",
        "vindicator",
        "warden",
        "wither",
        "wither_skeleton",
        "witch",
        "zoglin",
        "zombie",
        "zombie_villager",
        "zombified_piglin",
    }
)

#: 常见设施方块的中文名
_BLOCKS: Dict[str, str] = {
    "chest": "箱子",
    "trapped_chest": "陷阱箱",
    "barrel": "木桶",
    "shulker_box": "潜影盒",
    "lootr_chest": "箱子",
    "lootr_trapped_chest": "陷阱箱",
    "lootr_barrel": "木桶",
    "lootr_shulker": "潜影盒",
    "lootr_inventory": "战利品箱",
    "crafting_table": "工作台",
    "furnace": "熔炉",
    "blast_furnace": "高炉",
    "smoker": "烟熏炉",
    "anvil": "铁砧",
    "enchanting_table": "附魔台",
    "brewing_stand": "酿造台",
    "smithing_table": "锻造台",
}

#: 普通地表地形特征（不算"值得专程去看的未知结构/洞口/村庄"）
_ORDINARY_TERRAIN_KINDS: frozenset[str] = frozenset({"水体", "树林", "落差"})
#: 远处逐只实体里带"正盯着角色"时的后缀标记
_TARGETING_TAG = "（正盯着你）"
#: 结构/洞口与已记地点水平距离在此范围内视为已去过、不再重复列进"值得去看的"
_VISITED_PLACE_RADIUS = 32.0
#: "值得去看的"最多列几项（保持一行紧凑，不挤占速览）
_WORTH_SEEING_MAX = 4

#: 物品的中文名：只收"照英文原名直译会叫成别的名字"的条目，自定义模组物品为主。
#: 名字取游戏自己的物品注册名（玩家在游戏里看到的那个名字），照英文原名直译会对不上同一件东西——
#: 魂符的英文原名 smart_slab 直译成"智能板"，模型与观众说的就不是同一件物品了。
#: 差别小的（bucket 这类，一眼能对上的）不收，原名留着，模型自己会叫。
_MOD_ITEM_NAMES: Dict[str, str] = {
    "touhou_little_maid:smart_slab_init": "魂符",
    "touhou_little_maid:smart_slab_empty": "魂符",
    "touhou_little_maid:smart_slab_has_maid": "魂符",
    "touhou_little_maid:cchess": "中国象棋",
    "touhou_little_maid:wchess": "国际象棋",
    "touhou_little_maid:keyboard": "电子琴",
    "touhou_little_maid:scarecrow": "麻石狐像",
    "touhou_little_maid:garage_kit": "手办",
    "touhou_little_maid:hakurei_gohei": "博丽的御币",
    "touhou_little_maid:sanae_gohei": "风祝的御币",
    "touhou_little_maid:broom": "魔理沙的扫帚",
    "touhou_little_maid:chair_show": "坐垫显示器",
    "touhou_little_maid:maid_beacon": "神社庭灯",
    "touhou_little_maid:power_point": "P点",
}

#: 模组报的东西（``observe(scene)`` 的 ``mod_things`` 分类）里和实体同号的那几类：分类 → 主播的叫法
_ENTITY_THING_KINDS: Dict[str, str] = {
    "maid": "女仆",
    "maid_tombstone": "女仆墓碑",
}

#: 实体特征里与"它是谁"有关的两项：驯服关系（你的 / 自家人的 / 别人的）、听令坐下了没有
_TRAIT_OWNER = "驯服"
_TRAIT_SITTING = "坐着"
#: 地面掉落物实体的特征键：具体物品注册名与堆叠数量
_TRAIT_ITEM = "物品"
_TRAIT_COUNT = "数量"
#: 静态装饰实体裸名：在身边实体摘要中排在玩家、有主/命名生物、掉落物与普通生物之后，避免占满前四名额把掉落物挤进"等"
_STATIC_DECORATION_KINDS: frozenset[str] = frozenset(
    {
        "leash_knot",
        "glow_item_frame",
        "item_frame",
        "armor_stand",
        "painting",
        "interaction",
    }
)
#: 驯服关系里表示"是角色自己的"那个说法
OWNER_SELF = "你的"
#: 驯服关系里表示"不是自家人的"那个说法：知道驯服者时直接写成"谁的"
_OWNER_OTHERS = "别人的"
#: 实体特征里的驯服者：只在"自家人的""别人的"时给，玩家在线写玩家名，不在线或还没同步时写 UUID
_TRAIT_TAMER = "驯服者"
#: 玩家 UUID 的常见写法（8-4-4-4-12 位十六进制）：UUID 是给模型认人用的，主播看到会照着念出来
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

#: 生物名册里一只生物此刻的状态：在身边（近处）、在附近（列出来了但不在身边范围内）、这次没看到、死了
STATUS_NEARBY = "在身边"
STATUS_AROUND = "在附近"
STATUS_AWAY = "没看到"
STATUS_DEAD = "已死"


def _mob_name(raw: str) -> str:
    cleaned = raw.strip()
    mod_label = _MOD_MOBS.get(cleaned)
    if mod_label is not None:
        return mod_label
    plain = item_name(cleaned)
    short = cleaned.split(":", 1)[-1]
    return _MOBS.get(plain) or _MOBS.get(short) or plain


def _block_name(raw: str) -> str:
    plain = item_name(raw)
    short = raw.split(":", 1)[-1]
    if plain.endswith("_bed") or short.endswith("_bed"):
        return "床"
    return _BLOCKS.get(plain) or _BLOCKS.get(short) or plain


def _health_words(health: Any) -> str:
    """血量（满 20）→ 白话；不知道就不说。"""
    if not isinstance(health, (int, float)) or isinstance(health, bool):
        return ""
    if health >= 18:
        return "血是满的"
    if health >= 12:
        return "血还行"
    return "掉了不少血" if health >= 6 else "血快没了"


def _food_words(food: Any) -> str:
    """饥饿值（满 20）→ 白话；不知道就不说。"""
    if not isinstance(food, (int, float)) or isinstance(food, bool):
        return ""
    if food >= 17:
        return "不饿"
    return "有点饿" if food >= 10 else "很饿"


def kind_of(entity: Dict[str, Any]) -> str:
    """实体的种类叫法：模组报的叫法（女仆、女仆墓碑）优先，其次是常见生物的中文名，再不行是去掉原版命名空间的 ID。"""
    return str(entity.get("kind") or _mob_name(str(entity.get("type") or "")))


def _owner_words(owner: str, tamer: str) -> str:
    """驯服关系的说法：知道是哪个玩家驯服的，就把名字写进去。

    "别人的" → "玩家甲的"；"自家人的" → "自家人玩家甲的"（自家人这层留着）；"你的"和不知道驯服者的照旧。
    """
    if not tamer or not owner or owner == OWNER_SELF:
        return owner
    if owner == _OWNER_OTHERS:
        return f"{tamer}的"
    return f"{owner.removesuffix('的')}{tamer}的"


def _bare_entity_type(raw_type: Any) -> str:
    """提取去掉命名空间后的实体类型短名（如 ``minecraft:item`` → ``item``）。"""
    return str(raw_type or "").strip().rsplit(":", 1)[-1]


def _is_dropped_item_type(raw_type: Any) -> bool:
    """判断实体类型是否为地面掉落物（兼容 ``minecraft:item`` 与简写 ``item``）。"""
    text = str(raw_type or "").strip()
    return text in ("minecraft:item", "item")


def _parse_item_count(raw: Any) -> Optional[int]:
    """解析地面掉落物的堆叠数量（兼容正整数与数字字符串，排除布尔值与非正数）。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            value = int(text)
            return value if value > 0 else None
    return None


def _friendly_entity_priority(entity: Dict[str, Any]) -> int:
    """身边非己方实体的播报排序优先级：越小越靠前，同档保留由近到远原序。

    站在挂满展示框或拴绳结的基地里时，按“玩家 -> 有主/命名生物 -> 地面掉落物 -> 普通生物 -> 静态装饰实体”排序，
    防止脚边刚爆出的掉落物或同伴被装饰实体挤进“等”字省略。
    """
    bare_type = _bare_entity_type(entity.get("type"))
    if bare_type == "player":
        return 0
    traits = entity.get("traits") if isinstance(entity.get("traits"), dict) else {}
    if (
        entity.get("owner")
        or entity.get("tamer")
        or entity.get("name")
        or entity.get("nickname")
        or entity.get("grave_of")
        or traits.get(_TRAIT_OWNER)
        or traits.get(_TRAIT_TAMER)
    ):
        return 1
    if _is_dropped_item_type(entity.get("type")):
        return 2
    if bare_type in _STATIC_DECORATION_KINDS:
        return 4
    return 3


def entity_label(entity: Dict[str, Any]) -> str:
    """一只身边的实体 → 主播叫得出的称呼：主播起的名字在前，括号里是认出它的事实。

    例："阿缕（你的女仆，莫莫酒狐皮肤，坐着）""你的狼（叫小白）""女仆墓碑（上面写着莫莫酒狐）"。
    驯服关系写成"你的 / 自家人的 / 别人的"放在种类前面，知道驯服者名字时写成"玩家甲的狼""自家人玩家甲的女仆"，
    主播在游戏里说"他的狗""我家女仆"时接得上；没起名时种类就是称呼本身。
    墓碑带的名字是死者的："阿缕的女仆墓碑（上面写着莫莫酒狐）"。
    地面掉落物按具体物品与堆叠数写成"地上的redstone×18""地上的铁镐"，无物品特征时回退"掉落物"。
    """
    if _is_dropped_item_type(entity.get("type")):
        # 检测到地面掉落物实体时，读取具体物品名转短名并按大于 1 的堆叠数附带 ×N，缺失物品特征时回退为“掉落物”
        traits = entity.get("traits") if isinstance(entity.get("traits"), dict) else {}
        raw_item = str(entity.get("item") or traits.get(_TRAIT_ITEM) or "").strip()
        if not raw_item:
            return "掉落物"
        item_label = _item_label(raw_item)
        count_source = entity.get("count") if "count" in entity else traits.get(_TRAIT_COUNT)
        item_count = _parse_item_count(count_source)
        suffix = f"×{item_count}" if item_count is not None and item_count > 1 else ""
        return f"地上的{item_label}{suffix}"
    kind = kind_of(entity)
    owner = _owner_words(str(entity.get("owner") or ""), str(entity.get("tamer") or ""))
    whose = f"{owner}{kind}" if owner else kind
    facts: List[str] = []
    if entity.get("name"):
        facts.append(f"叫{entity['name']}")
    if entity.get("skin"):
        facts.append(f"{entity['skin']}皮肤")
    if entity.get("grave_of"):
        facts.append(f"上面写着{entity['grave_of']}")
    if entity.get("sitting"):
        facts.append("坐着")
    nickname = str(entity.get("nickname") or "")
    if nickname and entity.get("grave_of"):
        # 墓碑上的名字是死者的：称呼写成"谁的墓碑"，不把墓碑叫成她
        return f"{nickname}的{whose}（{'，'.join(facts)}）"
    if nickname:
        # 起过名的：名字当称呼，"你的女仆"退到括号里当说明
        return f"{nickname}（{'，'.join([whose, *facts])}）"
    return f"{whose}（{'，'.join(facts)}）" if facts else whose


def _list_words(names: List[str], limit: Optional[int] = None) -> str:
    """去重后用顿号连起来；限了数量就在多出来的后面说"等"，不限就全列。"""
    unique = list(dict.fromkeys(name for name in names if name))
    if limit is None:
        return "、".join(unique)
    head = "、".join(unique[:limit])
    return f"{head}等" if len(unique) > limit else head


def _item_label(raw_id: str) -> str:
    """一件物品在速览里的叫法：中文名与英文原名对不上时两栏并出，其余用通用叫法。

    例："魂符（smart_slab_empty）"——只给英文原名，模型会照字面直译成"智能板"这类别的名字；
    只给中文名，模型与观众对不上说的是哪件东西。其余物品沿用通用叫法（铁镐、bucket）。
    """
    chinese = _MOD_ITEM_NAMES.get(raw_id)
    if chinese is None:
        return item_name(raw_id)
    return f"{chinese}（{raw_id.split(':')[-1]}）"


def glance_brief(view: Dict[str, Any]) -> str:
    """一句话现场：把速览里的事实写成主播读得懂的白话，不带数字、坐标和观察编号。

    主播的事实快照只放这一句（几千字的速览原文塞不下，也会被逐字念出来）。物品叫法：中文名与英文原名
    对得上就用通用叫法，对不上就两栏并出（见 :func:`_item_label`）。上游没给的事就不写，不猜。

    背包清单全量列完、不说"等"：包里有没有某样东西，只有列全了才看得出来；说个"等"字，
    模型就看不见"没有"这件事，会照自己想的样子补上去。
    """
    if view.get("unavailable"):
        return str(view["unavailable"])
    sentences: List[str] = []
    self_account = str(view.get("self_account") or "").strip()
    if self_account:
        # 当已知角色自身游戏账号名时带入一句话现场，让只读 brief 的快反应通道识别系统播报里的角色名就是主播本人
        sentences.append(f"你是{self_account}")
    body = view.get("body") if isinstance(view.get("body"), dict) else {}
    where = _DIMENSIONS.get(str(body.get("dimension") or ""), "")
    biome = biome_name(str(view["biome"])) if view.get("biome") else ""
    place = f"在{where}的{biome}" if where and biome else (f"在{where or biome}" if where or biome else "")
    if body.get("in_water"):
        place = f"{place}，泡在水里" if place else "泡在水里"
    if body.get("air"):
        place = f"{place}，正在憋气" if place else "正在憋气"
    if place:
        sentences.append(place)
    sky = "，".join(str(view[key]) for key in ("time", "weather") if view.get(key))
    if sky:
        sentences.append(sky)
    state = "，".join(words for words in (_health_words(body.get("health")), _food_words(body.get("food"))) if words)
    if state:
        sentences.append(state)
    if body.get("held"):
        sentences.append(f"手上拿着{_item_label(str(body['held']))}")
    if body.get("control"):
        sentences.append(str(body["control"]))
    entities = [entity for entity in view.get("entities") or [] if isinstance(entity, dict) and entity.get("type")]
    hostile = [entity for entity in entities if entity.get("hostile") is True]
    if hostile:
        nearest = hostile[0]
        where_from = f"在{nearest['direction']}" if nearest.get("direction") else ""
        sentences.append(f"身边有{_mob_name(str(nearest['type']))}{where_from}，是敌对的")
    # 自己的生物单独成句、排在路人前面：跟着我的女仆、狼是直播里的角色，不能被"等"字吞掉
    own = [entity for entity in entities if entity.get("hostile") is not True and entity.get("owner") == OWNER_SELF]
    if own:
        sentences.append(_list_words([entity_label(entity) for entity in own], 4) + "在身边")
    sentences.extend(_creature_sentences(view.get("creatures")))
    # 身边其他实体按玩家、有主/命名生物、地面掉落物优先于静态装饰物排序，防止脚边掉落物被展示框等挤进“等”
    friendly_entities = sorted(
        (entity for entity in entities if entity.get("hostile") is not True and entity.get("owner") != OWNER_SELF),
        key=_friendly_entity_priority,
    )
    friendly = [entity_label(entity) for entity in friendly_entities]
    if friendly:
        sentences.append("身边还有" + _list_words(friendly, 4))
    facilities = [
        _block_name(str(item["block"]))
        for item in view.get("facilities") or []
        if isinstance(item, dict) and item.get("block")
    ]
    if facilities:
        sentences.append("附近有" + _list_words(facilities, 4))
    signs = [
        str(item.get("text") or "").strip()
        for item in view.get("signs") or []
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ]
    if signs:
        # 告示牌文字进一句话现场（最多列前 3 块），让主播速览直接看到玩家标注内容
        sentences.append("附近告示牌写着：" + "、".join(signs[:3]))
    distant_targeting: List[str] = []
    distant_passive: List[str] = []
    for entry in view.get("distant_entities") or []:
        head = str(entry).split(" ×", 1)[0]
        if head.endswith(_TARGETING_TAG):
            distant_targeting.append(_mob_name(head[: -len(_TARGETING_TAG)].split("（", 1)[0]))
        else:
            distant_passive.append(_mob_name(head.split("（", 1)[0]))
    if distant_targeting:
        sentences.append("远处有" + _list_words(distant_targeting, 3) + "正盯着你")
    if distant_passive:
        sentences.append("远处还有" + _list_words(distant_passive, 3))
    work = view.get("work") if isinstance(view.get("work"), dict) else {}
    goals = [goal for goal in work.get("goals") or [] if isinstance(goal, dict) and goal.get("purpose")]
    if work.get("fatal_fault") is True and work.get("state"):
        # 模型已因余额、鉴权或连不上而停摆：排在最前面不被 300 字上限截掉，也不被残留目标遮住
        sentences.insert(0, f"手上：{work['state']}")
    elif goals:
        doing = f"，眼下{goals[0]['doing']}" if goals[0].get("doing") else ""
        sentences.append(f"手上在{goals[0]['purpose']}{doing}")
    elif work.get("state"):
        sentences.append(f"手上：{work['state']}")
    brief = ""
    for sentence in sentences:
        if len(brief) + len(sentence) + 1 > BRIEF_MAX_CHARS:
            break
        brief += sentence + "。"
    inventory = [str(entry).split(" ×", 1)[0] for entry in view.get("inventory") or []]
    if inventory:
        # 背包清单排在最后、全量列完：它是唯一能证明"包里没有某样东西"的地方，
        # 截断了模型就只能靠猜。上面的长度上限管不到它——宁可长，也不能少列。
        brief += "背包里有" + _list_words([_item_label(item) for item in inventory]) + "。"
    return brief


def _creature_sentences(creatures: Any) -> List[str]:
    """生物名册里不在身边的那几只怎样了：死了的写死因与墓碑，起过名的写没在身边或在附近。

    在身边的已经在"在身边"那句里，这里不重复；没起名、没看到的自己的生物不提（家里一圈马不该每次都报）。
    """
    sentences: List[str] = []
    for item in creatures or []:
        if not isinstance(item, dict) or not item.get("who"):
            continue
        who, status = str(item["who"]), item.get("status")
        if status == STATUS_DEAD:
            grave = "，墓碑就在身边" if item.get("grave_nearby") else ""
            sentences.append(f"{who}{item.get('note') or '死了'}{grave}")
        elif status == STATUS_AWAY and item.get("named"):
            sentences.append(f"{who}这会儿没在身边")
        elif status == STATUS_AROUND and item.get("named"):
            sentences.append(f"{who}在附近")
    return sentences


# 手持与护甲栏位名称映射及低比例进度条告警百分比阈值（bar_percent <= 20 时提醒即将耗尽）
_GEAR_SLOT_LABELS: Dict[str, str] = {
    "mainhand": "主手",
    "offhand": "副手",
    "head": "头部",
    "chest": "胸部",
    "legs": "腿部",
    "feet": "脚部",
}
_LOW_GEAR_BAR_PERCENT = 20


def _failure(reply: MaicraftReply) -> str:
    return reply.error_message or reply.error_code or "读取失败"


def _damaged_durability_suffix(entry: Dict[str, Any]) -> str:
    """背包物品带有效未满耐久时生成后缀（如『（耐久 1/250）』）；满耐久或旧版无字段返回空串。"""
    durability = entry.get("durability")
    max_durability = entry.get("max_durability")
    if (
        isinstance(durability, int)
        and not isinstance(durability, bool)
        and isinstance(max_durability, int)
        and not isinstance(max_durability, bool)
        and max_durability > 0
        and 0 <= durability < max_durability
    ):
        return f"（耐久 {durability}/{max_durability}）"
    return ""


def _low_durability_gear_text(gear_bars: Any) -> Optional[str]:
    """检查手持与护甲栏位的进度条百分比，将不高于 20% 的装备整理成低耐久或低电量提醒文本。"""
    if not isinstance(gear_bars, list):
        return None
    warnings: List[str] = []
    for bar in gear_bars:
        if not isinstance(bar, dict):
            continue
        slot = str(bar.get("slot") or "").strip()
        slot_label = _GEAR_SLOT_LABELS.get(slot)
        raw_item = str(bar.get("item") or "").strip()
        percent = bar.get("bar_percent")
        if (
            slot_label is None
            or not raw_item
            or isinstance(percent, bool)
            or not isinstance(percent, (int, float))
            or not (0 <= percent <= _LOW_GEAR_BAR_PERCENT)
        ):
            continue
        # 带电装备报「低电量」，其余消耗耐久的工具与护甲报「低耐久」
        warnings.append(f"{slot_label}{_item_label(raw_item)}{low_gear_bar_note(raw_item, int(round(percent)))}")
    return "、".join(warnings) if warnings else None


def glance_self(reply: MaicraftReply) -> Dict[str, Any]:
    """身体现状：维度、整格位置、血量饥饿、手上拿的、护甲与背包物品数量，以及谁在操作角色。"""
    if not reply.ok:
        return {"body_error": _failure(reply)}
    data = reply.data
    body: Dict[str, Any] = {}
    position = data.get("position") if isinstance(data.get("position"), dict) else {}
    if position.get("dimension"):
        body["dimension"] = position["dimension"]
    axes = [position.get(axis) for axis in ("x", "y", "z")]
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in axes):
        # 叙事只需要整格位置，小数点后的站位偏移对观众没有意义
        body["position"] = [int(round(value)) for value in axes]
    for key in ("health", "food", "facing", "held"):
        if data.get(key) is not None:
            body[key] = data[key]
    # 主基地、当前所在地、实际重生点是三件事，换家后床可能还在旧址。
    if bases := base_summary(data):
        body["bases"] = bases
        for key in ("current_base", "respawn", "keep_inventory"):
            if data.get(key) is not None:
                body[key] = data[key]
    low_gear = _low_durability_gear_text(data.get("gear_bars"))
    if low_gear is not None:
        # 手持工具或身上护甲耐久/电量不足两成时挂进身体标量（沿用 low_durability 键名保持兼容），供规划器与回复器回执同步感知
        body["low_durability"] = low_gear
    air, max_air = data.get("air"), data.get("max_air")
    if isinstance(air, int) and isinstance(max_air, int) and air < max_air:
        # 氧气满格时不提，憋气时才是值得讲的事
        body["air"] = f"{air}/{max_air}"
    if data.get("in_water") is True:
        body["in_water"] = True
    if data.get("control") == "player":
        # 角色在真人手上时身体不会自己动，主播要知道这件事才不会以为它卡住了
        body["control"] = "玩家在操作"
    result: Dict[str, Any] = {"body": body}
    if isinstance(data.get("name"), str) and data["name"]:
        # 角色在游戏里的账号名：聊天、死亡播报、玩家列表里出现这个名字，说的就是主播自己，不是另一个玩家
        result["self_account"] = data["name"]
    armor = [item for item in data.get("armor") or [] if isinstance(item, str) and item]
    if armor:
        result["armor"] = armor
    effects = [item for item in data.get("effects") or [] if isinstance(item, str) and item]
    if effects:
        result["effects"] = effects
    inventory = data.get("inventory")
    if isinstance(inventory, list):
        result["inventory"] = [
            f"{item['item']} ×{item.get('count', '?')}{_damaged_durability_suffix(item)}"
            for item in inventory
            if isinstance(item, dict) and item.get("item")
        ]
    # 实例已接入的模组能力与最近一次连锁挖矿统计：只挂结构化字段供决策参考，不进一句话现场以免挤占核心空间
    features = mod_features_text(data)
    if features is not None:
        result["mod_features"] = features
    last_chain = chain_mining_text(data.get("last_chain_mining"))
    if last_chain is not None:
        result["last_chain_mining"] = last_chain
    return result


def _visible_nearby_player_names(data: Dict[str, Any]) -> List[str]:
    """提取当前场景中真实在身边的玩家名（仅读 ``entities`` 里的玩家实体，绝不混入视野外在线名单）。

    若实体带有效数值距离且超出 ``NEARBY_BLOCKS``（24 格）则视为远处实体予以排除；
    旧版未报 ``distance`` 时按场景内近身实体兼容保留，按出现先后去重。
    """
    names: List[str] = []
    for entity in data.get("entities") or []:
        if not isinstance(entity, dict) or _bare_entity_type(entity.get("type")) != "player":
            continue
        distance = entity.get("distance")
        if isinstance(distance, (int, float)) and not isinstance(distance, bool) and distance > NEARBY_BLOCKS:
            continue
        name = str(entity.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _online_player_names(data: Dict[str, Any]) -> List[str]:
    """汇总当前服务器在线的其他玩家名（按出现先后去重）。

    合并周边实体列表里的玩家条目（无论距离是否超出近处范围，只要在实体表里就是在线玩家）
    与视野外在线玩家列表 ``online_players_not_nearby`` 中的非空名字。
    """
    names: List[str] = []
    for entity in data.get("entities") or []:
        if not isinstance(entity, dict) or _bare_entity_type(entity.get("type")) != "player":
            continue
        name = str(entity.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    raw_remote = data.get("online_players_not_nearby")
    if isinstance(raw_remote, list):
        for item in raw_remote:
            raw_name = item.get("name") if isinstance(item, dict) else item
            if not isinstance(raw_name, str):
                continue
            name = raw_name.strip()
            if name and name not in names:
                names.append(name)
    return names


def visible_nearby_player_names(reply: MaicraftReply) -> Tuple[str, ...]:
    """这次观察读到的真实身边玩家名（仅含场景 ``entities`` 内近身玩家实体，不含视野外全服名单）；没读到时为空。

    供游戏公屏门控在旧版 Mod 未报 ``sender_distance`` 时做 ``[游戏公屏·身边]`` 降级判定，
    与脱敏用全服在线名单解耦，避免把远处全服在线玩家误判成身边同伴并强制唤醒。
    """
    if not reply.ok:
        return ()
    return tuple(_visible_nearby_player_names(reply.data))


def online_player_names(reply: MaicraftReply) -> Tuple[str, ...]:
    """这次观察读到的全部全服在线其他玩家名（含视野内玩家实体与视野外在线名单，按出现先后去重）；没读到时为空。

    主播把游戏情境（委派原话等）发给外部服务前，用它把在服玩家名统一换成"玩家"，确保远处在线玩家的名字也一并脱敏。
    """
    if not reply.ok:
        return ()
    return tuple(_online_player_names(reply.data))


def nearby_player_names(reply: MaicraftReply) -> Tuple[str, ...]:
    """这次观察读到的身边真实玩家名（与 :func:`visible_nearby_player_names` 一致，不含视野外全服在线名单）。"""
    return visible_nearby_player_names(reply)


#: 视野外普通野生生物保留的贴身半径（格）：超过此距离且明确不在前方视野内（in_view=False）时不进主播前景速览
_OUT_OF_VIEW_WILD_KEEP_BLOCKS: float = 4.0
#: 速览最多收录的附近告示牌条数与单块文字长度上限（防止长牌刷爆上下文）
_SIGNS_MAX: int = 6
_SIGN_TEXT_MAX_CHARS: int = 48


def _is_out_of_view_wild_mob(entity: Dict[str, Any], described: Dict[str, Any]) -> bool:
    """判定该实体是否为应从前景速览滤除的视野外普通野生生物。

    仅当上游明确给出 ``in_view: False`` 且距离大于 4 格时触发（旧版 Mod 未传 ``in_view`` 兼容保留）；
    敌对生物、玩家、掉落物、有自定义名/昵称或有归属/墓碑关联的生物一律保留，只过滤身后普通野生生物。
    """
    if entity.get("in_view") is not False:
        return False
    distance = entity.get("distance")
    if (
        not isinstance(distance, (int, float))
        or isinstance(distance, bool)
        or distance <= _OUT_OF_VIEW_WILD_KEEP_BLOCKS
    ):
        return False
    if entity.get("hostile") is True:
        return False
    if entity.get("type") == "minecraft:player":
        return False
    if _is_dropped_item_type(entity.get("type")):
        return False
    if entity.get("name") or described.get("nickname") or described.get("name"):
        return False
    if described.get("owner") or described.get("tamer") or described.get("grave_of"):
        return False
    return True


def _nearby_signs(items: Any) -> List[Dict[str, Any]]:
    """提取附近可见且有文字内容的告示牌（近的在前，精简数量与单块字数）。"""
    if not isinstance(items, list):
        return []
    candidates: List[Tuple[float, Dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("visible") is False:
            continue
        raw_text = " ".join(str(item.get("text") or "").split())
        if not raw_text:
            continue
        distance = item.get("distance")
        if isinstance(distance, (int, float)) and not isinstance(distance, bool):
            if distance > NEARBY_BLOCKS:
                continue
            sort_dist = float(distance)
        else:
            sort_dist = float(NEARBY_BLOCKS)
        entry: Dict[str, Any] = {"text": raw_text[:_SIGN_TEXT_MAX_CHARS]}
        if item.get("direction"):
            entry["direction"] = item["direction"]
        if isinstance(distance, (int, float)) and not isinstance(distance, bool):
            entry["distance"] = distance
        candidates.append((sort_dist, entry))
    candidates.sort(key=lambda pair: pair[0])
    return [entry for _, entry in candidates[:_SIGNS_MAX]]


def glance_scene(reply: MaicraftReply, nicknames: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """周边：时段天气、生物群系、身边的生物、告示牌与设施（各带距离和大致方位），远处的生物按种类计数，以及全服在线玩家名单。

    身边的生物带上认出它是谁的事实（驯服关系、坐着、名字、女仆皮肤、墓碑上的名字），见 ``described_entity``；
    ``nicknames`` 是生物名册给的"观察编号 → 主播起的名字"（墓碑对到死者），对上的条目带 ``nickname``。
    ``online_players`` 始终写入（哪怕为空列表也保留），用来明确区分"此刻服内没有其他玩家在线"与周边读取失败。
    """
    if not reply.ok:
        return {"nearby_error": _failure(reply)}
    data = reply.data
    result: Dict[str, Any] = {}
    for key in ("time", "weather", "biome"):
        if data.get(key):
            result[key] = data[key]
    # 缺少远处名单时只能证明见到哪些人，不能判其他人已退服。
    remote = data.get("online_players_not_nearby")
    if not isinstance(remote, list) or not isinstance(data.get("entities"), list):
        result["online_players_complete"] = False
    result["online_players"] = _online_player_names(data)
    things = entity_things(data.get("mod_things"))
    names = nicknames or {}
    entities = []
    for entity in _close(data.get("entities")):
        described = described_entity(entity, things)
        nickname = names.get(str(entity.get("id") or ""))
        if nickname:
            described = {**described, "nickname": nickname}
        # 过滤身后 4 格外的普通野生生物（旧版 Mod 无 in_view 字段时兼容保留）
        if _is_out_of_view_wild_mob(entity, described):
            continue
        entities.append(described)
    if entities:
        result["entities"] = entities
    distant = _distant(data.get("entities"), data.get("distant_entities"))
    if distant:
        result["distant_entities"] = distant
    facilities = _nearby(
        data.get("facilities"),
        ("block", "direction", "distance", "whose", "last_modified_by", "opened_by_self"),
    )
    if facilities:
        result["facilities"] = facilities
    signs = _nearby_signs(data.get("signs"))
    if signs:
        result["signs"] = signs
    return result


def _near_remembered_place(
    center: Any, remembered: List[Dict[str, Any]], dimension: str, radius: float = _VISITED_PLACE_RADIUS
) -> bool:
    """某处特征坐标是否落在同一维度已记住地点的 ``radius`` 格以内（是则算已知地点，不再当新发现推荐）。"""
    if not isinstance(center, dict):
        return False
    cx, cz = center.get("x"), center.get("z")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (cx, cz)):
        return False
    feat_dim = str(center.get("dimension") or dimension or "")
    for place in remembered:
        pos = place.get("position") if isinstance(place.get("position"), dict) else {}
        if feat_dim and pos.get("dimension") and str(pos.get("dimension")) != feat_dim:
            continue
        px, pz = pos.get("x"), pos.get("z")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (px, pz)):
            continue
        if math.hypot(float(px) - float(cx), float(pz) - float(cz)) <= radius:
            return True
    return False


def _player_activity_note(entity: Dict[str, Any]) -> Optional[str]:
    """从近处在场玩家条目提取真实互动姿态（蹲着、看着你）；超距玩家与仅静态手持物品的常态站立不单列。"""
    name = str(entity.get("name") or "").strip()
    if not name:
        return None
    distance = entity.get("distance")
    in_nearby = isinstance(distance, (int, float)) and not isinstance(distance, bool) and distance <= NEARBY_BLOCKS
    # 超出“身边”范围的玩家不进值得去看的动向候选，避免远处玩家刷进每轮提示词底部
    if not in_nearby:
        return None
    traits = entity.get("traits") if isinstance(entity.get("traits"), dict) else {}
    # 常规位置与静态手持物已在周边实体列表呈现，这里只提取真实的互动姿态特征
    actions: List[str] = []
    if traits.get("蹲着") == "是":
        actions.append("蹲着")
    if traits.get("看着你") == "是":
        actions.append("看着你")
    if not actions:
        return None
    where = f"在{entity['direction']}" if entity.get("direction") else "在身边"
    return f"{name}{where}{'、'.join(actions)}"


def glance_worth_seeing(
    scene_reply: MaicraftReply,
    remembered_places: Optional[List[Any]] = None,
    dimension: str = "",
) -> Optional[str]:
    """从周围观察里挑出有看头的新候选（供主播选题用）：没开过的战利品容器、没去过的结构或村庄、在场玩家的动向。

    只挑眼下真有看头的东西，最多列 ``_WORTH_SEEING_MAX`` 项；什么都没有时返回 ``None``（速览不写空栏）。
    """
    if not scene_reply.ok:
        return None
    data = scene_reply.data
    places = [p for p in (remembered_places or []) if isinstance(p, dict)]
    primary_loot: List[str] = []
    secondary_loot: List[str] = []
    for fac in data.get("facilities") or []:
        if not isinstance(fac, dict) or not fac.get("block"):
            continue
        whose = fac.get("whose")
        opened = fac.get("opened_by_self")
        where = f"{fac['direction']}的" if fac.get("direction") else "附近的"
        block_label = _block_name(str(fac["block"]))
        if whose == "natural_loot" and opened is False:
            primary_loot.append(f"{where}没开过的战利品{block_label}")
        elif whose == "no_record" and opened is False:
            secondary_loot.append(f"{where}没开过的无主{block_label}")
    entities = [e for e in (data.get("entities") or []) if isinstance(e, dict) and e.get("type")]
    for ent in entities:
        traits = ent.get("traits") if isinstance(ent.get("traits"), dict) else {}
        if traits.get("战利品容器") == "是":
            where = f"{ent['direction']}的" if ent.get("direction") else "附近的"
            primary_loot.append(f"{where}战利品{_mob_name(str(ent['type']))}")

    structures: List[str] = []
    has_village_feature = False
    for feat in data.get("features") or []:
        if not isinstance(feat, dict):
            continue
        kind = str(feat.get("kind") or "").strip()
        if not kind or kind in _ORDINARY_TERRAIN_KINDS:
            continue
        if "村" in kind:
            has_village_feature = True
        if _near_remembered_place(feat.get("position"), places, dimension):
            continue
        where = f"{feat['direction']}的" if feat.get("direction") else "附近的"
        structures.append(f"{where}{kind}")

    if not has_village_feature and any(e.get("type") == "minecraft:villager" for e in entities):
        has_remembered_village = any(
            "村" in str(p.get("name") or "") and (not dimension or _in_dimension(p, dimension)) for p in places
        )
        if not has_remembered_village:
            structures.append("附近有村民（可能有没去过的村庄）")

    player_notes: List[str] = []
    for ent in entities:
        if ent.get("type") != "minecraft:player":
            continue
        note = _player_activity_note(ent)
        if note:
            player_notes.append(note)

    loot_candidates = primary_loot if primary_loot else secondary_loot[:2]
    merged: List[str] = []
    for item in [*loot_candidates[:2], *structures[:2], *player_notes[:2]]:
        if item and item not in merged:
            merged.append(item)
    if not merged:
        return None
    return "值得去看的：" + "；".join(merged[:_WORTH_SEEING_MAX])


def glance_world_memory(reply: MaicraftReply, dimension: str = "") -> Dict[str, Any]:
    """记住的地点（``observe(world_memory)`` 的 ``places``）→ 一行地点名，最多 ``REMEMBERED_PLACES_MAX`` 个。

    只给名字：被问到"传送门在哪"时，主播看这一行就知道记没记过；坐标、距离不给她（念出来没意思，
    她也不用自己认路），要具体位置或要过去时，委派游戏 Agent 按地点名去查、去那里。
    Mod 已按水平距离把近的排在前面，但这个距离不分维度（下界里的地点按坐标算也可能"很近"），
    所以先把和角色同一个维度（``dimension``，取自看自己的结果）的挑到前面，各自保持 Mod 给的先后；
    多出来的说"等共 N 处"。一个都没记过、或回复里没有地点清单时不写这一项；读取失败照实写出原因。

    回复带 ``places_age_s``（这次速览没能刷新、退回来用的是几分钟前读到的旧清单）时在行尾标上陈旧度；
    新鲜读取不带这个键、也就不标。
    """
    if not reply.ok:
        return {"remembered_places_error": _failure(reply)}
    places = reply.data.get("places")
    if not isinstance(places, list):
        return {}
    age_s = reply.data.get("places_age_s")
    named = [item for item in places if isinstance(item, dict) and str(item.get("name") or "").strip()]
    # 速览和行动目录采用同一种基地用途，旧工程不混在附近的设施中。
    retired = {base["name"] for base in base_summary(reply.data) if base["status"] == "retired"}
    named = [item for item in named if item.get("base") not in retired]
    # 同一维度的在前、别的维度（或没写维度的旧记录）在后：先后各按 Mod 给的远近
    ordered = [item for item in named if _in_dimension(item, dimension)]
    ordered += [item for item in named if not _in_dimension(item, dimension)]
    names = list(dict.fromkeys(str(item["name"]).strip() for item in ordered))
    if not names:
        return {}
    line = "、".join(names[:REMEMBERED_PLACES_MAX])
    if len(names) > REMEMBERED_PLACES_MAX:
        line += f"等共 {len(names)} 处"
    if isinstance(age_s, (int, float)) and not isinstance(age_s, bool):
        minutes = max(1, round(float(age_s) / 60))
        line += f"（这份清单是 {minutes} 分钟前读到的，之后刷新没成功过）"
    return {"remembered_places": line}


# 游戏情境里最多列几个最近的记住的地点
SITUATION_PLACES_MAX = 5


def self_position(reply: MaicraftReply) -> Optional[Tuple[str, float, float]]:
    """看自己的回复里角色的维度与水平坐标（x、z）；读失败或缺字段时为 None。"""
    if not reply.ok:
        return None
    position = reply.data.get("position") if isinstance(reply.data.get("position"), dict) else {}
    dimension = str(position.get("dimension") or "")
    x, z = position.get("x"), position.get("z")
    if not dimension or not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (x, z)):
        return None
    return dimension, float(x), float(z)


def nearest_places(
    places: List[Any], position: Tuple[str, float, float], limit: int = SITUATION_PLACES_MAX
) -> Tuple[NearbyPlace, ...]:
    """记住的地点里和角色同一维度的，按水平距离由近到远取前 ``limit`` 个（同名只留最近的）。

    Mod 给的 ``distance`` 是读世界记忆那一刻的、而且不分维度；这里用角色眼下的位置现算，
    别的维度、没写维度或坐标不全的旧记录一律不算。
    """
    dimension, x, z = position
    best: Dict[str, float] = {}
    for item in places:
        if not isinstance(item, dict) or not _in_dimension(item, dimension):
            continue
        name = str(item.get("name") or "").strip()
        where = item["position"]
        px, pz = where.get("x"), where.get("z")
        if not name or not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (px, pz)):
            continue
        distance = math.hypot(float(px) - x, float(pz) - z)
        if name not in best or distance < best[name]:
            best[name] = distance
    ranked = sorted(best.items(), key=lambda pair: pair[1])[: max(0, limit)]
    return tuple(NearbyPlace(name=name, distance=int(round(distance))) for name, distance in ranked)


def _in_dimension(place: Dict[str, Any], dimension: str) -> bool:
    """一个记住的地点是否和角色在同一个维度；不知道角色在哪个维度时一律不算。"""
    position = place.get("position") if isinstance(place.get("position"), dict) else {}
    return bool(dimension) and position.get("dimension") == dimension


class RememberedPlacesCache:
    """速览里记住的地点的读取缓存：速览十几秒一次，世界记忆却难得变一回。

    存的是 Mod 给的原始地点清单，不是排好的那一行字：同一维度排前面要按每次速览读到的维度现排。
    清单到期（``ttl_s``）或被作废后，下一次速览才真读；什么时候作废由 Agent 定：

    - ``invalidate``：游戏 Agent 记地点、忘掉地点成功了——清单旧了，但还是这个存档的，读失败时可以顶上；
    - ``forget``：换了存档、MaiCraft 连接断开或重连——旧清单可能是另一个存档的，整份丢掉，免得串档。

    时间经注入的单调时钟（秒）走，测试推进假时钟验证到期。
    """

    def __init__(self, clock: Callable[[], float], ttl_s: float = REMEMBERED_PLACES_TTL_S) -> None:
        self._clock = clock
        self._ttl_s = ttl_s
        # 最后一次读到的地点清单与完整紧凑视图快照（含 regions / stations）；None = 这个存档还没读到过
        self._places: Optional[List[Any]] = None
        self._snapshot: Optional[Dict[str, Any]] = None
        self._read_at = 0.0
        self._stale = True
        # 作废了几次：读世界记忆是异步的，读的途中作废过（刚记了地点、换了存档），读回来的可能是作废前的样子
        self._generation = 0

    @property
    def generation(self) -> int:
        """开始真读前记下它，读完交回 ``store``，用来认出读的途中作废过。"""
        return self._generation

    def fresh(self) -> Optional[List[Any]]:
        """没到期、没被作废的清单；该真读一次了返回 None。"""
        if self._places is None or self._stale or self._clock() - self._read_at >= self._ttl_s:
            return None
        return self._places

    def fresh_snapshot(self) -> Optional[Dict[str, Any]]:
        """没到期、没被作废的完整紧凑视图（含 ``places`` / ``regions`` / ``stations``）；到期返回 None。"""
        if self._places is None or self._stale or self._clock() - self._read_at >= self._ttl_s:
            return None
        if self._snapshot is not None:
            return dict(self._snapshot)
        return {"places": list(self._places), "regions": [], "stations": []}

    def last_known(self) -> Optional[List[Any]]:
        """最后一次读到的清单，到期、作废了也给（读失败时顶上）；丢掉过或从没读到过为 None。"""
        return self._places

    def last_known_snapshot(self) -> Optional[Dict[str, Any]]:
        """最后一次读到的完整紧凑视图（含 ``places`` / ``regions`` / ``stations``）；丢掉或未读过返回 None。"""
        if self._places is None:
            return None
        if self._snapshot is not None:
            return dict(self._snapshot)
        return {"places": list(self._places), "regions": [], "stations": []}

    def read_age_s(self) -> Optional[float]:
        """此刻距最后一次真读过去了几秒；从没读到过（或已整份丢掉）为 None。

        速览拿旧清单顶上时用它标陈旧度，让观众知道这行地点是多久以前看到的。
        """
        if self._places is None:
            return None
        return max(0.0, self._clock() - self._read_at)

    def store(
        self,
        places: List[Any],
        generation: int,
        *,
        regions: Optional[List[Any]] = None,
        bases: Optional[List[Any]] = None,
        current_base: Optional[str] = None,
        stations: Optional[List[Any]] = None,
    ) -> None:
        """真读成功：记下清单（及可选地盘、加工站）与读的时刻，从此刻起算到期。

        ``generation`` 是开始读之前的 ``generation``；读的途中作废过就不记——这份可能是记地点之前、
        或上一个存档的样子，记下来会让主播五分钟里都看不到刚记的地点，甚至看到别的存档的。
        """
        if generation != self._generation:
            return
        places_copy = list(places)
        self._places = places_copy
        self._snapshot = {
            "places": places_copy,
            "regions": list(regions) if isinstance(regions, list) else [],
            "stations": list(stations) if isinstance(stations, list) else [],
        }
        if bases:
            self._snapshot["bases"] = list(bases)
            if current_base:
                self._snapshot["current_base"] = current_base
        self._read_at = self._clock()
        self._stale = False

    def invalidate(self) -> None:
        """清单旧了：下一次速览重读，读失败时仍可用这份旧的。"""
        self._stale = True
        self._generation += 1

    def forget(self) -> None:
        """清单可能不是眼下这个存档的：整份丢掉，下一次速览重读，读失败也不拿它顶。"""
        self._places, self._snapshot, self._stale = None, None, True
        self._generation += 1


def _distant(entities: Any, counts: Any) -> List[str]:
    """身边范围外的生物，按种类报只数，写成 ``种类 ×只数``，多的在前；敌对生物不进远处清单。

    远处的生物来自两处：Mod 不论远近逐只列出的（敌对的、盯着角色的、有名字的、玩家），
    以及它对远处不相干的生物只按种类计数的 ``distant_entities``。主播只需要"远处有一群鱿鱼"
    这种程度，用不上逐只的方位距离，所以两处合在一起按种类数。
    敌对生物不进远处清单：远处条目只有种类×只数，没有距离与动向，提了也做不成事，只会喂出
    提完就没有下文的断头提及；近处威胁由"身边有……是敌对的"一句与挨打事件承载。
    逐只列出的靠 Mod 的敌对标记剔除；计数通道没有标记，按原版敌对生物名单（``HOSTILE_KINDS``）
    过滤种类键，名单外的模组敌对漏网（接受）。
    有名字的（玩家、起了名的生物）把名字带在种类后面，主播才能叫得出是谁。
    """
    tally: Dict[str, int] = {}
    if isinstance(entities, list):
        for item in entities:
            if not isinstance(item, dict) or not item.get("type"):
                continue
            distance = item.get("distance")
            # 没有距离的不知道远近，身边和远处都不算；身边范围内的已经在 entities 里逐只给了
            if not isinstance(distance, (int, float)) or distance <= NEARBY_BLOCKS:
                continue
            # 墙后遮挡实体（visible=False）不透视进远处清单，仅保留玩家与正在锁定我的敌对生物
            if not _is_visible_or_exempt(item):
                continue
            # 不相干的远处敌对生物不进远处清单（防断头提及），但已经盯上角色的远处敌对保留并标明，让挨打前有铺垫
            if item.get("hostile") is True:
                if item.get("targeting_me") is not True:
                    continue
                kind = f"{item['type']}{_TARGETING_TAG}"
                tally[kind] = tally.get(kind, 0) + 1
                continue
            kind = f"{item['type']}（{item['name']}）" if item.get("name") else str(item["type"])
            tally[kind] = tally.get(kind, 0) + 1
    if isinstance(counts, dict):
        for kind, count in counts.items():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                # 计数键是带命名空间的种类 ID（如 minecraft:zombie / touhou_little_maid:fairy）：
                # 先按完整模组敌对 ID 精确过滤，再按原版裸名过滤
                kind_str = str(kind).strip()
                if kind_str in _MOD_HOSTILE_IDS or kind_str.rsplit(":", 1)[-1] in HOSTILE_KINDS:
                    continue
                tally[kind_str] = tally.get(kind_str, 0) + count
    ordered = sorted(tally.items(), key=lambda pair: (-pair[1], pair[0]))
    return [f"{kind} ×{count}" for kind, count in ordered]


def entity_things(mod_things: Any) -> Dict[str, Dict[str, Any]]:
    """模组报的东西里和实体同号的那几类，按观察编号索引：编号 → ``{"kind": 叫法, 其余原字段}``。

    车万女仆的女仆与墓碑和场景里那只实体共用一个编号（e#），实体条目本身只有种类 ID；
    按编号对上，才知道这只 ``touhou_little_maid:maid`` 是什么皮肤、这块墓碑上写着谁。
    """
    found: Dict[str, Dict[str, Any]] = {}
    if not isinstance(mod_things, dict):
        return found
    for category, kind in _ENTITY_THING_KINDS.items():
        for item in mod_things.get(category) or []:
            if isinstance(item, dict) and item.get("id"):
                found[str(item["id"])] = {**item, "kind": kind}
    return found


def described_entity(entity: Dict[str, Any], things: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """一只身边的实体 → 主播看的条目：种类、认出它是谁的事实、方位距离、敌对与否；不带观察编号。"""
    thing = things.get(str(entity.get("id") or ""), {})
    traits = entity.get("traits") if isinstance(entity.get("traits"), dict) else {}
    described: Dict[str, Any] = {"type": entity.get("type")}
    raw_type = str(entity.get("type") or "").strip()
    if thing.get("kind"):
        described["kind"] = thing["kind"]
    elif raw_type in _MOD_MOBS:
        # 易与友方混淆的敌对模组生物在结构化速览中显式落 kind，避免下游仅看英文 ID 或直译误判
        described["kind"] = _MOD_MOBS[raw_type]
    if entity.get("name"):
        described["name"] = entity["name"]
    if thing.get("skin_name") or thing.get("skin_id"):
        # 皮肤名是本机模型表的翻译，表里没有时退回皮肤 ID，总比只剩种类强
        described["skin"] = thing.get("skin_name") or thing.get("skin_id")
    if thing.get("maid_name"):
        described["grave_of"] = thing["maid_name"]
    if traits.get(_TRAIT_OWNER):
        described["owner"] = traits[_TRAIT_OWNER]
    tamer = str(traits.get(_TRAIT_TAMER) or "").strip()
    if tamer and not _UUID.fullmatch(tamer):
        # 驯服者是玩家名才记（主播的称呼里写成"玩家甲的狼"）；是 UUID 的不记，称呼退回"别人的狼"
        described["tamer"] = tamer
    if traits.get(_TRAIT_SITTING) == "是":
        described["sitting"] = True
    if _is_dropped_item_type(entity.get("type")):
        # 周边观察遇到地面掉落物时，提取物品短名与堆叠数量挂入结构化条目，避免向下游裸出英文 item
        described.setdefault("kind", "掉落物")
        raw_item = str(traits.get(_TRAIT_ITEM) or "").strip()
        if raw_item:
            described["item"] = _item_label(raw_item)
        item_count = _parse_item_count(traits.get(_TRAIT_COUNT))
        if item_count is not None:
            described["count"] = item_count
    for key in ("direction", "distance", "hostile"):
        if entity.get(key) is not None:
            described[key] = entity[key]
    return described


def _is_visible_or_exempt(item: Dict[str, Any]) -> bool:
    """实体可见性判定：显式 ``visible=False`` 的遮挡实体不透视，但放行玩家与锁定我的敌对生物（对齐 Mod Scene 豁免）。"""
    if item.get("visible") is not False:
        return True
    if item.get("type") == "minecraft:player":
        return True
    return item.get("hostile") is True and item.get("targeting_me") is True


def _close(items: Any) -> List[Dict[str, Any]]:
    """身边范围内的可见条目原样取出，近的在前；显式标为 ``visible=False`` 的遮挡实体仅豁免玩家与锁定我的敌对生物。"""
    if not isinstance(items, list):
        return []
    close = [
        item
        for item in items
        if isinstance(item, dict)
        and _is_visible_or_exempt(item)
        and isinstance(item.get("distance"), (int, float))
        and item["distance"] <= NEARBY_BLOCKS
    ]
    close.sort(key=lambda item: item["distance"])
    return close


def _nearby(items: Any, keys: tuple[str, ...]) -> List[Dict[str, Any]]:
    """身边范围内的条目，近的在前，只留叙事用得上的字段。"""
    return [{key: item[key] for key in keys if item.get(key) is not None} for item in _close(items)]
