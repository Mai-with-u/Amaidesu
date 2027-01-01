"""本文件测 MinecraftAgent 的看一眼与记地点主题：开局代读资料包、glance 现场视图与白话摘要、
记住的地点名与记地点的提示词口径、未连接时拒收委派。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from src.agents.minecraft.glance import (
    REMEMBERED_PLACES_TTL_S,
    RememberedPlacesCache,
    described_entity,
    entity_label,
    glance_brief,
    glance_scene,
    glance_self,
    glance_world_memory,
    glance_worth_seeing,
    nearby_player_names,
    nearest_places,
    online_player_names,
    visible_nearby_player_names,
)
from src.agents.minecraft.maicraft import MaicraftReply, goal_run_of
from src.agents.minecraft.tools import STREAMER_GUIDE, build_notebook_spec
from src.modules.llm.payload import Response
from src.modules.prompts import get_prompt_manager, reset_prompt_manager
from src.modules.tools.registry import ToolRegistry
from src.modules.types.game_situation import NearbyPlace

from .minecraft_v1_fakes import (
    FakeMaicraft,
    _call,
    _reports,
    _resp,
    _texts,
    _wait_until,
    assemble_minecraft_agent,
    make_minecraft_agent,
)


async def test_look_around_and_remember_a_place_end_to_end() -> None:
    """WP-2.6 验收：委派"看一眼周围并记住一个地点"，开局资料就位，记地点当场完成，交付一次。"""
    server = FakeMaicraft()

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not any(message.get("role") == "tool" and "记住了" in str(message.get("content")) for message in messages):
            return _resp(
                "周围有牛和箱子，记下这里",
                [_call("maicraft_execute", {"goal": {"ability": "remember", "parameters": {"name": "家"}}})],
            )
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过周围了，这里记成了家"})])

    agent, llm, bus = await make_minecraft_agent(server, script)
    agent.receive_delegation(instruction="看一眼周围并记住一个地点", task_id="d-1")
    await _wait_until(lambda: len(_reports(bus)) == 1)

    first = llm.seen[0]
    opening = [index for index, message in enumerate(first) if "[开局资料]" in str(message.get("content"))]
    assert opening, "新任务开局附上宿主代读的资料"
    message = first[opening[0]]
    assert message["role"] == "user" and "看一眼周围并记住一个地点" in str(first[opening[0] - 1]["content"])
    # 每项一段"### 调用名 参数"，读取顺序不变；时效标注与来历说明同段写在消息开头（整段资料超预算被移出
    # 原文时开头预览保留，标注随之保留），不在末尾独立成段——末尾独立段会随整段资料一起被移出（生成时一次写入，之后不改写该消息）
    head_part = message["content"][0]
    read_parts = message["content"][1:]
    read_tools = [
        part["text"].lstrip("\n").split(" ")[1] for part in read_parts if part["text"].lstrip("\n").startswith("### ")
    ]
    assert read_tools == ["maicraft_observe", "maicraft_observe", "maicraft_lookup", "maicraft_goal"]
    assert "[开局资料]" in head_part["text"]
    assert "[时效说明]" in head_part["text"]
    assert all("[时效说明]" not in part["text"] for part in read_parts)
    # 官方 DeepSeek 核对工具调用 id、Gemini 3 核对签名：模型第一次响应前不能有宿主编出来的调用
    assert not any(m.get("role") == "assistant" or m.get("role") == "tool" for m in first)
    assert "minecraft:cow" in _texts(first) and "maicraft:remember" in _texts(first)
    assert all(tool["name"] != "maicraft_events" for tool in llm.tools_given[0]), "事件流不给模型"
    assert _reports(bus)[0].report_kind == "delivery"
    assert agent.tracked_goal_ids == [], "当场完成的目标不跟踪"
    await agent.stop()


async def test_glance_shows_body_nearby_things_and_running_goals() -> None:
    server = FakeMaicraft()
    agent, llm, bus = await make_minecraft_agent(server, lambda messages: _resp("好"))
    run = goal_run_of(
        {"goal_id": 4, "ability": "maicraft:gather", "purpose": "砍树", "state": "running", "doing": "走向树"}
    )
    assert run is not None
    agent._track_goal(run)

    view = await agent._glance()

    assert view["body"]["position"] == [4, 64, -7] and view["body"]["held"] == "minecraft:stone_axe"
    assert view["inventory"] == ["minecraft:oak_log ×6"]
    assert [entity["type"] for entity in view["entities"]] == ["minecraft:cow"], "远处的苦力怕不算身边"
    assert view["distant_entities"] == [
        "minecraft:squid ×30",
        "minecraft:bat ×12",
        "minecraft:player（Steve） ×1",
    ], "远处的按种类计数：逐只列出的与只计数的合在一起，敌对的不列，玩家带名字"
    assert view["facilities"][0]["block"] == "minecraft:chest"
    assert view["work"]["goals"] == [
        {"ability": "maicraft:gather", "purpose": "砍树", "state": "running", "doing": "走向树"}
    ]
    # 一句话现场排在最前面：主播的事实快照只放这一句白话，不带数字和坐标
    assert list(view)[:2] == ["tool", "brief"]
    assert view["brief"] == (
        "在主世界的森林。白天，晴。血是满的，有点饿。手上拿着石斧。"
        "身边还有牛。附近有箱子。远处还有鱿鱼、蝙蝠、玩家。手上在砍树，眼下走向树。"
        "背包里有oak_log。"
    )
    await agent.stop()


def test_glance_brief_is_plain_speech_without_numbers() -> None:
    """一句话现场：敌对生物带方位排在前头，有名字的带名字，没连上游戏照实说，全程不带数字。"""
    view = {
        "body": {"dimension": "minecraft:the_nether", "health": 4, "food": 6, "in_water": True},
        "biome": "minecraft:soul_sand_valley",
        "inventory": ["create:wrench ×1", "minecraft:diamond_pickaxe ×1"],
        "entities": [
            {"type": "minecraft:skeleton", "direction": "左后方", "distance": 8, "hostile": True},
            {"type": "minecraft:wolf", "name": "小白", "direction": "右侧", "distance": 3},
        ],
        "facilities": [{"block": "minecraft:red_bed", "distance": 5}],
        "work": {"state": "卡住了，正等我拿主意", "todo": []},
    }
    brief = glance_brief(view)
    assert brief == (
        "在下界的灵魂沙峡谷，泡在水里。血快没了，很饿。"
        "身边有骷髅在左后方，是敌对的。身边还有狼（叫小白）。附近有床。手上：卡住了，正等我拿主意。"
        "背包里有create:wrench、钻石镐。"
    )
    assert not any(char.isdigit() for char in brief)
    assert glance_brief({"unavailable": "游戏连接还没就绪", "work": {"state": "空闲"}}) == "游戏连接还没就绪"


def test_glance_brief_lists_the_whole_bag_without_saying_and() -> None:
    """背包清单全量列完：说个"等"字，"包里没有某样东西"这件事就没了，模型只能照自己想的样子补上去。

    第 63 场主播说"蒲公英攥手里了"，当轮背包清单里并没有蒲公英——清单前五项之外的内容全被"等"字吞掉了。
    """
    items = [
        "minecraft:stone_shovel ×1",
        "minecraft:bucket ×1",
        "minecraft:stone_pickaxe ×1",
        "minecraft:torch ×1",
        "minecraft:wooden_hoe ×1",
        "minecraft:iron_sword ×1",
        "minecraft:stone_axe ×1",
        "minecraft:baked_potato ×3",
        "minecraft:wooden_sword ×1",
        "minecraft:wheat_seeds ×5",
        "minecraft:bowl ×2",
        "minecraft:oak_log ×16",
        "minecraft:oak_sapling ×1",
        "minecraft:stick ×9",
        "minecraft:stone_sword ×1",
        "minecraft:coal ×7",
        "minecraft:clay_ball ×4",
        "minecraft:crafting_table ×1",
    ]
    brief = glance_brief({"body": {}, "inventory": items})

    bag = brief[brief.index("背包里有") :]
    assert bag == (
        "背包里有石锹、bucket、石镐、torch、木锄、铁剑、石斧、baked_potato、木剑、wheat_seeds、bowl、"
        "oak_log、oak_sapling、stick、石剑、coal、clay_ball、crafting_table。"
    ), "十八项全列出来，不留'等'字"
    assert "等" not in bag
    assert "dandelion" not in brief, "包里没有的东西不许出现在清单里"


def test_glance_brief_names_mod_items_in_both_chinese_and_english() -> None:
    """模组物品中文名与英文原名对不上时两栏并出：只给英文原名，模型会照字面直译成"智能板"这类别的名字。"""
    brief = glance_brief(
        {
            "body": {"held": "touhou_little_maid:smart_slab_empty"},
            "inventory": [
                "touhou_little_maid:smart_slab_empty ×1",
                "minecraft:bucket ×1",
                "farmersdelight:cabbage_seeds ×3",
            ],
        }
    )

    assert "手上拿着魂符（smart_slab_empty）" in brief
    assert "魂符（smart_slab_empty）、bucket、farmersdelight:cabbage_seeds" in brief
    assert "智能板" not in brief, "不写模型自己直译出来的错名字"


def test_glance_brief_keeps_the_original_name_of_items_without_a_chinese_name() -> None:
    """一眼能对上的物品不翻：原名留着，模型自己会叫；翻出来的名字对不上东西才双列。"""
    brief = glance_brief(
        {
            "body": {"held": "minecraft:iron_pickaxe"},
            "inventory": ["minecraft:bucket ×1", "minecraft:iron_pickaxe ×1", "minecraft:oak_log ×12"],
        }
    )

    assert "手上拿着铁镐" in brief, "通用叫法照旧"
    assert "背包里有bucket、铁镐、oak_log。" in brief


def test_glance_distant_entities_only_counts_what_is_known_to_be_far() -> None:
    """远处计数只收确实在远处的：没距离的不算，坏计数不算，敌对的不算，远处什么都没有时不写这一栏。"""
    scene = {
        "entities": [
            {"type": "minecraft:zombie", "distance": 30, "hostile": True},
            {"type": "minecraft:zombie", "distance": 50, "hostile": True},
            {"type": "minecraft:sheep"},
            {"type": "minecraft:pig", "distance": 10},
        ],
        "distant_entities": {"minecraft:squid": 3, "minecraft:bat": 0, "minecraft:cod": "很多", "minecraft:fox": True},
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    assert view["distant_entities"] == ["minecraft:squid ×3"]
    assert [entity["type"] for entity in view["entities"]] == ["minecraft:pig"]

    nearby_only = glance_scene(MaicraftReply(ok=True, data={"entities": [{"type": "minecraft:pig", "distance": 10}]}))
    assert "distant_entities" not in nearby_only, "远处没有东西不写这一栏，上游没给也不写"


def test_glance_distant_drops_hostile_but_keeps_passive_and_nearby_hostile_line() -> None:
    """逐只列出（带 hostile 标记）的远处敌对生物不进远处清单：剔除后整栏不写、摘要没有"远处还有"；
    被动生物照常出现；身边敌对那句（含方位）不受影响，威胁信息仍由它承载。
    只按种类计数的 distant_entities 没有敌对标记，由原版敌对生物名单过滤（见计数通道的独立用例）。"""
    scene = {
        "entities": [{"type": "minecraft:pillager", "direction": "左后方", "distance": 40, "hostile": True}],
        "distant_entities": {},
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    assert "distant_entities" not in view, "远处只有敌对生物时这一栏不写"
    assert "远处还有" not in glance_brief(view)

    nearby = {**scene, "entities": [{**scene["entities"][0], "distance": 6, "direction": "左后方"}]}
    assert glance_brief(glance_scene(MaicraftReply(ok=True, data=nearby))) == "身边有掠夺者在左后方，是敌对的。", (
        "身边敌对句不受远处清单剔除影响"
    )

    mixed = glance_scene(
        MaicraftReply(
            ok=True,
            data={
                **scene,
                "entities": [*scene["entities"], {"type": "minecraft:sheep", "distance": 45, "hostile": False}],
                "distant_entities": {"minecraft:squid": 5},
            },
        )
    )
    assert mixed["distant_entities"] == ["minecraft:squid ×5", "minecraft:sheep ×1"], "被动生物照常进远处清单"
    assert "远处还有鱿鱼" in glance_brief(mixed)


def test_glance_distant_counts_drop_hostile_kinds_by_name_list() -> None:
    """计数通道的敌对种类键按原版敌对生物名单剔除：Mod 对未逐只列出的实体只给计数、无敌对标记，Amaidesu 侧按名单过滤。

    带命名空间（minecraft:zombie）与裸键（zombie）都剔；鱿鱼、蝙蝠等被动键照常进远处清单。
    场 65 实证裸名 spider 漏网（夜间敌对的普通蜘蛛只进计数通道），同样要剔。"""
    scene = {
        "entities": [],
        "distant_entities": {
            "minecraft:zombie": 3,
            "zombie": 2,
            "minecraft:creeper": 1,
            "minecraft:spider": 5,
            "minecraft:squid": 30,
            "bat": 12,
        },
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    assert view["distant_entities"] == ["minecraft:squid ×30", "bat ×12"], "敌对种类剔除，被动种类照常"
    assert "远处还有鱿鱼、蝙蝠" in glance_brief(view)

    only_hostile = glance_scene(
        MaicraftReply(ok=True, data={"entities": [], "distant_entities": {"minecraft:zombie": 3}})
    )
    assert "distant_entities" not in only_hostile, "计数里只剩敌对种类时这一栏不写"


def _maid_scene() -> Dict[str, Any]:
    """MaiCraft 装了车万女仆时 observe(scene) 的样子：女仆与墓碑在 entities 里只有种类，身份在 mod_things 里同号给出。"""
    return {
        "entities": [
            {
                "id": "e3",
                "type": "touhou_little_maid:maid",
                "direction": "后方",
                "distance": 2,
                "hostile": False,
                "traits": {"驯服": "你的", "坐着": "是"},
            },
            {"id": "e7", "type": "touhou_little_maid:tombstone", "direction": "左侧", "distance": 5, "hostile": False},
            {"id": "e9", "type": "minecraft:wolf", "name": "小白", "distance": 8, "traits": {"驯服": "别人的"}},
            {"id": "e1", "type": "minecraft:sheep", "distance": 12, "hostile": False},
        ],
        "mod_things": {
            "maid": [
                {
                    "id": "e3",
                    "distance": 2,
                    "skin_id": "touhou_little_maid:winefox_momo",
                    "skin_name": "莫莫酒狐",
                    "work": "touhou_little_maid:idle",
                }
            ],
            "maid_tombstone": [{"id": "e7", "distance": 5, "maid_name": "莫莫酒狐"}],
            "gomoku_board": [{"id": "b2", "turn": "you"}],
        },
    }


def test_glance_tells_whose_creature_and_whose_grave_it_is() -> None:
    """复盘里女仆在身边一个多小时，速览只写"touhou_little_maid:maid"，死后的墓碑也认不出是谁的。
    现在驯服关系、坐着、女仆皮肤、墓碑上的名字都按观察编号并到同一只实体上；编号本身不交给主播。"""
    view = glance_scene(MaicraftReply(ok=True, data=_maid_scene()))

    maid, grave, wolf, sheep = view["entities"]
    assert maid == {
        "type": "touhou_little_maid:maid",
        "kind": "女仆",
        "skin": "莫莫酒狐",
        "owner": "你的",
        "sitting": True,
        "direction": "后方",
        "distance": 2,
        "hostile": False,
    }
    assert grave["kind"] == "女仆墓碑" and grave["grave_of"] == "莫莫酒狐"
    assert wolf["owner"] == "别人的" and wolf["name"] == "小白"
    assert sheep == {"type": "minecraft:sheep", "distance": 12, "hostile": False}
    assert not any("id" in entity for entity in view["entities"]), "观察编号不交给主播"

    brief = glance_brief(view)
    assert brief == (
        "你的女仆（莫莫酒狐皮肤，坐着）在身边。身边还有女仆墓碑（上面写着莫莫酒狐）、别人的狼（叫小白）、羊。"
    )


def test_glance_names_who_tamed_someone_elses_pet() -> None:
    """新版 Mod 给了驯服者的玩家名：别人的宠物写成"玩家甲的狼"，自家人的写成"自家人玩家乙的女仆"，
    两层都在；驯服者是 UUID（玩家不在线、还没同步）的不记，称呼照旧，UUID 不进速览。"""
    scene = _maid_scene()
    wolf = scene["entities"][2]
    wolf["traits"] = {"驯服": "别人的", "驯服者": "玩家甲"}
    scene["entities"].append(
        {
            "id": "e5",
            "type": "minecraft:cat",
            "distance": 6,
            "hostile": False,
            "traits": {"驯服": "自家人的", "驯服者": "玩家乙"},
        }
    )
    scene["entities"].append(
        {
            "id": "e6",
            "type": "minecraft:parrot",
            "distance": 7,
            "hostile": False,
            "traits": {"驯服": "别人的", "驯服者": "0f8a3c2e-1b4d-4e6f-9a7b-2c3d4e5f6a7b"},
        }
    )
    view = glance_scene(MaicraftReply(ok=True, data=scene))

    seen = {entity["type"]: entity for entity in view["entities"]}
    wolf_seen, cat, parrot = seen["minecraft:wolf"], seen["minecraft:cat"], seen["minecraft:parrot"]
    assert (wolf_seen["owner"], wolf_seen["tamer"]) == ("别人的", "玩家甲")
    assert (cat["owner"], cat["tamer"]) == ("自家人的", "玩家乙")
    assert "tamer" not in parrot, "UUID 不记"
    brief = glance_brief(view)
    assert "玩家甲的狼（叫小白）" in brief and "自家人玩家乙的猫" in brief
    assert "0f8a3c2e" not in brief and "0f8a3c2e" not in str(view), "UUID 不进主播看的速览"
    assert entity_label(parrot).startswith("别人的"), "驯服者是 UUID 的退回原来的说法"
    assert entity_label({"type": "minecraft:wolf", "owner": "你的", "tamer": "玩家甲"}) == "你的狼", "你的不受影响"


def test_glance_without_a_tamer_reads_exactly_as_before() -> None:
    """旧版 Mod（没有驯服者这一项）与驯服者只给了 UUID 的：条目与白话摘要一字不差。"""
    old = glance_scene(MaicraftReply(ok=True, data=_maid_scene()))
    with_uuid = _maid_scene()
    with_uuid["entities"][2]["traits"] = {"驯服": "别人的", "驯服者": "0F8A3C2E-1B4D-4E6F-9A7B-2C3D4E5F6A7B"}
    uuid_view = glance_scene(MaicraftReply(ok=True, data=with_uuid))

    assert uuid_view == old
    assert glance_brief(old) == (
        "你的女仆（莫莫酒狐皮肤，坐着）在身边。身边还有女仆墓碑（上面写着莫莫酒狐）、别人的狼（叫小白）、羊。"
    )


def test_glance_label_puts_the_nickname_first() -> None:
    """主播起过名的生物：名字当称呼，"你的女仆"和皮肤退到括号里当说明。"""
    maid = {"type": "touhou_little_maid:maid", "kind": "女仆", "skin": "莫莫酒狐", "owner": "你的"}
    assert entity_label(maid) == "你的女仆（莫莫酒狐皮肤）"
    assert entity_label({**maid, "nickname": "阿缕"}) == "阿缕（你的女仆，莫莫酒狐皮肤）"
    assert entity_label({"type": "minecraft:cow"}) == "牛"


def test_glance_without_mod_things_keeps_the_plain_view() -> None:
    """没装车万女仆（没有 mod_things）时照旧：只有种类与方位，驯服关系照样带上。"""
    scene = {"entities": [{"id": "e2", "type": "minecraft:cat", "distance": 3, "traits": {"驯服": "你的"}}]}
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    assert view["entities"] == [{"type": "minecraft:cat", "owner": "你的", "distance": 3}]
    assert glance_brief(view) == "你的猫在身边。"


def _place(name: str, dimension: str = "minecraft:overworld") -> Dict[str, Any]:
    """observe(world_memory) 里的一个记住的地点：名字、带维度的位置、离角色多远。"""
    return {"name": name, "position": {"x": 10, "y": 64, "z": -3, "dimension": dimension}, "distance": 12}


async def test_glance_lists_remembered_place_names_but_keeps_them_out_of_the_brief() -> None:
    """速览多一行记住的地点名：同一维度的排前面（Mod 的远近不分维度），不带坐标，也不进一句话现场。"""
    server = FakeMaicraft()
    # Mod 按水平距离排：下界那头按坐标算最近，排在第一个
    server.world_memory_view["places"] = [
        _place("下界传送门（下界侧）", "minecraft:the_nether"),
        _place("家"),
        _place("下界传送门（主世界侧）"),
    ]
    agent, llm, bus = await make_minecraft_agent(server, lambda messages: _resp("好"))

    view = await agent._glance()

    assert {"what": "places"} in server.calls_to("observe")
    assert {"what": "world_memory"} not in server.calls_to("observe")
    assert view["remembered_places"] == "家、下界传送门（主世界侧）、下界传送门（下界侧）"
    assert "传送门" not in view["brief"], "嘴只讲眼前的事，记住的地点不进一句话现场"
    await agent.stop()


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            MaicraftReply(ok=True, data={"places": [_place(f"矿洞{index}") for index in range(1, 9)]}),
            {"remembered_places": "矿洞1、矿洞2、矿洞3、矿洞4、矿洞5、矿洞6等共 8 处"},
        ),
        (
            MaicraftReply(ok=True, data={"places": [_place("家"), _place(" 家 "), {"name": "  "}, "坏条目"]}),
            {"remembered_places": "家"},
        ),
        (MaicraftReply(ok=True, data={"places": [], "regions": [], "records": []}), {}),
        (MaicraftReply(ok=True, data={}), {}),
        (
            MaicraftReply(ok=False, error_code="not_in_world", error_message="角色不在世界里"),
            {"remembered_places_error": "角色不在世界里"},
        ),
        (
            MaicraftReply(ok=True, data={"places": [_place("家")], "places_age_s": 300.0}),
            {"remembered_places": "家（这份清单是 5 分钟前读到的，之后刷新没成功过）"},
        ),
        (MaicraftReply(ok=True, data={"places_age_s": 120.0}), {}),
    ],
    ids=[
        "only_a_few_names",
        "skips_blank_and_duplicate_names",
        "nothing_remembered",
        "no_place_list",
        "read_failed",
        "stale_list_is_annotated",
        "stale_age_without_places",
    ],
)
def test_glance_remembered_places_line(reply: MaicraftReply, expected: Dict[str, Any]) -> None:
    """记住的地点那一行：最多列几个、多的说共几处；空名与重名不列；一个都没记过不写；读失败照实写原因。

    带了 ``places_age_s``（这次用的是退回来的旧清单）时在行尾标上陈旧度；没带（新鲜读取）不标。
    """
    assert glance_world_memory(reply, "minecraft:overworld") == expected


def test_remembered_places_cache_keeps_nothing_read_across_an_invalidation() -> None:
    """读世界记忆是异步的：读的途中刚记了地点或换了存档，读回的那份不进缓存；忘掉后旧清单也不再顶。"""
    cache = RememberedPlacesCache(lambda: 0.0)
    before = cache.generation
    cache.invalidate()  # 读的途中游戏 Agent 记了一个地点
    cache.store([_place("家")], before)
    assert cache.fresh() is None and cache.last_known() is None

    cache.store([_place("家"), _place("矿洞口")], cache.generation)
    assert cache.fresh() == [_place("家"), _place("矿洞口")]
    cache.invalidate()
    assert cache.fresh() is None and cache.last_known() == [_place("家"), _place("矿洞口")], "标旧后仍可顶上"
    cache.forget()
    assert cache.last_known() is None, "可能是别的存档的，整份丢掉"


def _memory_reads(server: FakeMaicraft) -> int:
    """宿主真读了几次紧凑地点视图 observe(what="places")（速览缓存没命中的次数）。"""
    return sum(1 for arguments in server.calls_to("observe") if arguments == {"what": "places"})


async def test_glance_reads_remembered_places_at_most_every_five_minutes() -> None:
    """世界记忆整份读要在游戏客户端线程上排序拼装：速览连着看只真读一次，到 5 分钟才再读。"""
    server = FakeMaicraft()
    server.world_memory_view["places"] = [_place("家")]
    now = [1000.0]
    agent, _llm, _bus = await make_minecraft_agent(server, lambda messages: _resp("好"), clock=lambda: now[0])

    assert (await agent._glance())["remembered_places"] == "家"
    now[0] += REMEMBERED_PLACES_TTL_S - 1
    assert (await agent._glance())["remembered_places"] == "家"
    assert _memory_reads(server) == 1, "没到期就用缓存"

    now[0] += 1
    server.world_memory_view["places"] = [_place("家"), _place("矿洞口")]
    assert (await agent._glance())["remembered_places"] == "家、矿洞口"
    assert _memory_reads(server) == 2, "到 5 分钟重读"
    await agent.stop()


async def test_a_successful_remember_makes_the_next_glance_reread() -> None:
    """游戏 Agent 记地点成功后世界记忆刚改过：下一次速览不等到期，马上重读，刚记的名字就在里面。"""
    server = FakeMaicraft()

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not any(message.get("role") == "tool" and "记住了" in str(message.get("content")) for message in messages):
            return _resp(
                calls=[_call("maicraft_execute", {"goal": {"ability": "remember", "parameters": {"name": "家"}}})]
            )
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "记好了，这里记成了家"})])

    agent, _llm, bus = await make_minecraft_agent(server, script, clock=lambda: 1000.0)
    assert "remembered_places" not in await agent._glance()

    agent.receive_delegation(instruction="把这里记成「家」", task_id="d-1")
    await _wait_until(lambda: len(_reports(bus)) == 1)
    server.world_memory_view["places"] = [_place("家")]

    assert (await agent._glance())["remembered_places"] == "家"
    assert _memory_reads(server) == 2
    await agent.stop()


async def test_switching_saves_rereads_and_never_falls_back_to_the_other_save() -> None:
    """换了存档：旧存档的地点清单整份丢掉马上重读；读失败时同一存档的旧清单可以顶上，别的存档的不行。"""
    server = FakeMaicraft()
    server.enter_world("id-home", "老家")
    server.world_memory_view["places"] = [_place("家")]
    now = [1000.0]
    agent, _llm, _bus = await make_minecraft_agent(server, lambda messages: _resp("好"), clock=lambda: now[0])
    assert (await agent._glance())["remembered_places"] == "家"
    assert (await agent._glance())["remembered_places"] == "家"
    assert _memory_reads(server) == 1

    # 同一存档里到期重读却读失败：先用上次读到的清单，并在地点行标上这份清单有多旧
    now[0] += REMEMBERED_PLACES_TTL_S
    server.world_memory_error = "角色不在世界里"
    assert (await agent._glance())["remembered_places"] == "家（这份清单是 5 分钟前读到的，之后刷新没成功过）"

    # 换到另一个存档，读又失败：老家的清单不拿来顶，照实写读失败
    server.enter_world("id-new", "新的世界")
    view = await agent._glance()
    assert "remembered_places" not in view and view["remembered_places_error"] == "角色不在世界里"

    server.world_memory_error = ""
    server.world_memory_view["places"] = [_place("新家")]
    assert (await agent._glance())["remembered_places"] == "新家", "新鲜读取不带陈旧度标注"
    await agent.stop()


class _ModWithoutPlacesView(FakeMaicraft):
    """旧版 Mod：还不认识 observe(what="places") 视图，按 invalid_parameter 拒收。"""

    async def _observe(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if arguments.get("what") == "places":
            return {
                "ok": False,
                "error": {
                    "code": "invalid_parameter",
                    "message": "参数有 1 处问题",
                    "fields": [
                        {
                            "field": "what",
                            "problem": "what 不能是 places",
                            "advice": "可选值：self、scene、detail、world_memory、menu、picture",
                        }
                    ],
                },
            }
        return await super()._observe(arguments)


async def test_glance_falls_back_to_the_whole_memory_on_an_old_mod() -> None:
    """连着旧版 Mod（不认识 what="places"）时退回整份 world_memory 的旧问法，地点行照常给出。"""
    server = _ModWithoutPlacesView()
    server.world_memory_view["places"] = [_place("家")]
    agent, _llm, _bus = await make_minecraft_agent(server, lambda messages: _resp("好"))

    assert (await agent._glance())["remembered_places"] == "家"
    assert {"what": "places"} in server.calls_to("observe")
    assert {"what": "world_memory"} in server.calls_to("observe"), "what=places 被拒后退回 world_memory"
    await agent.stop()


_OVERWORLD = "minecraft:overworld"


def test_nearest_places_counts_only_the_same_dimension_by_horizontal_distance() -> None:
    """离记住的地点多远：只算同一维度，只看水平距离（高度不算），同名留最近的，坏记录跳过。"""
    places = [
        {"name": "矿洞口", "position": {"x": 30, "y": 12, "z": 40, "dimension": _OVERWORLD}, "distance": 1},
        {"name": "家", "position": {"x": 3, "y": 200, "z": 4, "dimension": _OVERWORLD}},
        {"name": "家", "position": {"x": 300, "y": 64, "z": 0, "dimension": _OVERWORLD}},
        {"name": "传送门", "position": {"x": 1, "y": 64, "z": 1, "dimension": "minecraft:the_nether"}},
        {"name": "旧记录", "position": {"x": 1, "z": 1}},
        {"name": "坏坐标", "position": {"x": "a", "z": 1, "dimension": _OVERWORLD}},
        "坏条目",
    ]

    assert nearest_places(places, (_OVERWORLD, 0.0, 0.0)) == (
        NearbyPlace(name="家", distance=5),
        NearbyPlace(name="矿洞口", distance=50),
    )
    assert nearest_places(places, (_OVERWORLD, 0.0, 0.0), limit=1) == (NearbyPlace(name="家", distance=5),)


async def test_game_situation_reuses_the_glance_position_and_place_cache_without_reading_the_game() -> None:
    """主播要游戏情境时只用速览已有的位置和地点缓存现算：不多读一次游戏；位置没读到就不报。"""
    server = FakeMaicraft()
    server.self_view["position"] = {"x": 0.4, "y": 64.0, "z": 0.2, "dimension": _OVERWORLD}
    server.world_memory_view["places"] = [_place("家")]
    now = [1000.0]
    registry = ToolRegistry()
    agent, _llm, _bus = await make_minecraft_agent(
        server, lambda messages: _resp("好"), clock=lambda: now[0], registry=registry
    )
    assert "minecraft" not in registry.current_situations(for_agent="streamer"), "还没速览过，不知道人在哪"

    await agent._glance()
    reads = len(server.calls_to("observe"))
    now[0] += 2.5
    situation = registry.current_situations(for_agent="streamer")["minecraft"]

    # 家在 (10, -3)，人在 (0.4, 0.2)：水平距离约 10.1 格
    assert situation.places == (NearbyPlace(name="家", distance=10),)
    assert situation.age_ms == 2500
    assert situation.players == ("Steve",), "看周围时身边的玩家名随情境交出去（主播遮名用）"
    assert len(server.calls_to("observe")) == reads, "读情境不向游戏发请求"

    # 看自己没读到位置：旧位置清掉，不拿它配地点清单
    del server.self_view["position"]
    await agent._glance()
    assert "minecraft" not in registry.current_situations(for_agent="streamer")
    await agent.stop()


def test_streamer_guide_hands_place_memos_to_the_game_and_waits_for_the_receipt() -> None:
    """主播的玩法说明：记地点交给游戏里记，手上有事就补一句、不撤手上的事；看到"已把「…」记在"才说记好了。

    直播里让她记的下界传送门坐标没记上：她自己的记忆是下播后从说过的话里整理的，一串坐标留不下来。
    记地点交接的守则原文由 tests/agents/test_prompt_rules.py 守护。
    """
    assert "remembered_places" in STREAMER_GUIDE


def test_game_prompt_keeps_long_term_places_in_remember_not_the_notebook() -> None:
    """游戏 Agent 提示词：长期地点用 remember（同名覆盖、带维度、必须给 y、同类地点分开起名），工作笔记按存档跨重启保留。"""
    reset_prompt_manager()
    try:
        game = get_prompt_manager().render("amaidesu_minecraft_agent")
    finally:
        reset_prompt_manager()
    assert "previous_position" in game and "minecraft:the_nether" in game
    notebook = build_notebook_spec().description
    assert "按存档跨重启保留" in notebook and "remember" in notebook


@pytest.mark.parametrize(
    "provider",
    [SimpleNamespace(list_tools=lambda: []), None, FakeMaicraft()],
    ids=["connected_but_no_tools", "no_provider", "connected_with_tools"],
)
async def test_a_delegation_is_refused_when_the_game_is_not_connected(provider: Any) -> None:
    """10-15 15:30 那场 maicraft 一个工具都没有，游戏 Agent 照样接了委派，拿截屏翻四块显示器找游戏窗口。
    现在直接拒收，原因原样回给派活的一方；连上（有工具）后照常接。私有 MCP 面经构造注入。"""
    agent = assemble_minecraft_agent(llm=MagicMock(), live=True, mcp_provider=provider)

    refused = agent.receive_delegation(instruction="去砍点木头", task_id="d-1")
    if provider is not None and len(list(provider.list_tools())):
        assert refused is None
        assert len(agent.queued_messages) == 1
    else:
        assert refused is not None and refused.startswith("游戏没连上")
        assert len(agent.queued_messages) == 0


def test_glance_keeps_distant_hostile_that_is_already_targeting_her() -> None:
    """D-9（审查报告 4.1）：24 格外不相干的敌对照旧剔除，但已经盯上她（targeting_me=True）的恶魂、骷髅保留。"""
    scene = {
        "entities": [
            {"type": "minecraft:pillager", "distance": 40, "hostile": True, "targeting_me": False},
            {"type": "minecraft:ghast", "distance": 38, "hostile": True, "targeting_me": True},
            {"type": "minecraft:skeleton", "distance": 28, "hostile": True, "targeting_me": True},
            {"type": "minecraft:sheep", "distance": 45, "hostile": False},
        ],
        "distant_entities": {"minecraft:zombie": 4, "minecraft:squid": 6},
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    assert "minecraft:ghast（正盯着你） ×1" in view["distant_entities"]
    assert "minecraft:skeleton（正盯着你） ×1" in view["distant_entities"]
    assert not any("pillager" in item or "zombie" in item for item in view["distant_entities"])

    brief = glance_brief(view)
    assert "远处有恶魂、骷髅正盯着你" in brief
    assert "远处还有鱿鱼、羊" in brief


async def test_glance_worth_seeing_surfaces_unopened_loot_unvisited_structures_and_player_activity() -> None:
    """D-9：速览 worth_seeing 挑出没开过的战利品容器、没去过的洞口/结构与在场玩家的动作；已去过或已开过的不列。"""
    server = FakeMaicraft()
    server.scene_view = {
        "time": "白天",
        "weather": "晴",
        "biome": "minecraft:plains",
        "entities": [
            {
                "id": "e1",
                "type": "lootr:lootr_minecart",
                "direction": "右侧",
                "distance": 18,
                "hostile": False,
                "traits": {"战利品容器": "是"},
            },
            {
                "id": "e2",
                "type": "minecraft:player",
                "name": "玩家甲",
                "direction": "前方",
                "distance": 5,
                "hostile": False,
                "traits": {"看着你": "是", "手持物": "minecraft:iron_sword"},
            },
        ],
        "features": [
            {"id": "f1", "kind": "树林", "direction": "后方", "distance": 12, "position": {"x": 0, "y": 64, "z": 10}},
            {
                "id": "f2",
                "kind": "洞口",
                "direction": "左前方",
                "distance": 15,
                "position": {"x": 80, "y": 63, "z": 80},
            },
            # 离已记地点「老矿洞」(10, 64, -3) 不到 32 格：算已知地方，不重复当新发现推荐
            {"id": "f3", "kind": "峡谷", "direction": "左侧", "distance": 10, "position": {"x": 12, "y": 60, "z": 0}},
        ],
        "facilities": [
            {
                "id": "b1",
                "block": "lootr:lootr_chest",
                "direction": "前方",
                "distance": 9,
                "whose": "natural_loot",
                "opened_by_self": False,
            },
            {
                "id": "b2",
                "block": "lootr:lootr_barrel",
                "direction": "后方",
                "distance": 6,
                "whose": "natural_loot",
                "opened_by_self": True,
            },
            {
                "id": "b3",
                "block": "minecraft:chest",
                "direction": "右侧",
                "distance": 4,
                "whose": "player",
                "last_modified_by": "玩家甲",
                "opened_by_self": False,
            },
        ],
    }
    server.world_memory_view["places"] = [_place("老矿洞")]
    agent, _llm, _bus = await make_minecraft_agent(server, lambda _m: _resp("好"))

    view = await agent._glance()
    by_block = {item["block"]: item for item in view["facilities"]}
    assert (
        by_block["lootr:lootr_chest"]["whose"] == "natural_loot"
        and by_block["lootr:lootr_chest"]["opened_by_self"] is False
    )
    assert (
        by_block["minecraft:chest"]["whose"] == "player" and by_block["minecraft:chest"]["last_modified_by"] == "玩家甲"
    )
    worth = view["worth_seeing"]
    assert worth.startswith("值得去看的：")
    assert "前方的没开过的战利品箱子" in worth
    assert "右侧的战利品箱子矿车" in worth
    assert "左前方的洞口" in worth
    assert "玩家甲在前方看着你" in worth
    assert "拿着铁剑" not in worth
    assert "树林" not in worth and "峡谷" not in worth and "木桶" not in worth

    # 次一级候选：没有 natural_loot 时，whose=no_record 且没开过的容器顶上；什么都没有时不写 worth_seeing
    no_record_reply = MaicraftReply(
        ok=True,
        data={
            "facilities": [
                {
                    "block": "minecraft:barrel",
                    "direction": "北面",
                    "distance": 12,
                    "whose": "no_record",
                    "opened_by_self": False,
                }
            ]
        },
    )
    assert glance_worth_seeing(no_record_reply) == "值得去看的：北面的没开过的无主木桶"
    assert glance_worth_seeing(MaicraftReply(ok=True, data={"facilities": [], "entities": []})) is None
    await agent.stop()


@pytest.mark.parametrize(
    ("entity", "expected"),
    [
        # 近处仅静态拿着工具或空手站立：常态手持不进 worth_seeing
        (
            {
                "type": "minecraft:player",
                "name": "玩家甲",
                "direction": "前方",
                "distance": 6,
                "traits": {"手持物": "minecraft:iron_pickaxe"},
            },
            None,
        ),
        (
            {"type": "minecraft:player", "name": "玩家甲", "direction": "前方", "distance": 6, "traits": {}},
            None,
        ),
        # 超出 NEARBY_BLOCKS（24 格）的玩家：即便有姿态或手持物也绝不进 worth_seeing
        (
            {
                "type": "minecraft:player",
                "name": "玩家乙",
                "direction": "右侧",
                "distance": 30,
                "traits": {"蹲着": "是", "看着你": "是", "手持物": "minecraft:diamond"},
            },
            None,
        ),
        # 近处存在真实互动姿态：只保留互动姿态，不带静态手持物
        (
            {
                "type": "minecraft:player",
                "name": "玩家丙",
                "direction": "左侧",
                "distance": 8,
                "traits": {"蹲着": "是", "看着你": "是", "手持物": "minecraft:bread"},
            },
            "值得去看的：玩家丙在左侧蹲着、看着你",
        ),
    ],
    ids=["nearby_static_held_ignored", "nearby_idle_ignored", "beyond_nearby_ignored", "nearby_interactive_pose_kept"],
)
def test_worth_seeing_filters_distant_and_static_held_players(entity: dict[str, object], expected: str | None) -> None:
    """worth_seeing 只收录近处带真实互动姿态的玩家，排除超距玩家与常态静态手持物。"""
    reply = MaicraftReply(ok=True, data={"entities": [entity]})
    assert glance_worth_seeing(reply) == expected


def test_glance_self_surfaces_damaged_inventory_durability_and_low_gear_bars() -> None:
    """跨仓契约：背包受损工具标注剩余/满耐久，手持与护甲栏 bar_percent <= 20 时透出低耐久提醒；旧版无字段保持兼容。"""
    damaged_reply = MaicraftReply(
        ok=True,
        data={
            "position": {"x": 10.0, "y": 64.0, "z": -5.0, "dimension": "minecraft:overworld"},
            "health": 20,
            "food": 20,
            "held": "minecraft:iron_pickaxe",
            "armor": ["minecraft:iron_helmet", "minecraft:iron_chestplate"],
            "gear_bars": [
                {"slot": "mainhand", "item": "minecraft:iron_pickaxe", "bar_percent": 4},
                {"slot": "head", "item": "minecraft:iron_helmet", "bar_percent": 20},
                {"slot": "chest", "item": "minecraft:iron_chestplate", "bar_percent": 21},
            ],
            "inventory": [
                {"item": "minecraft:iron_pickaxe", "count": 1, "durability": 1, "max_durability": 250},
                {"item": "minecraft:iron_pickaxe", "count": 2},
                {"item": "minecraft:stone_axe", "count": 1, "durability": 131, "max_durability": 131},
            ],
        },
    )
    view = glance_self(damaged_reply)
    assert view["inventory"] == [
        "minecraft:iron_pickaxe ×1（耐久 1/250）",
        "minecraft:iron_pickaxe ×2",
        "minecraft:stone_axe ×1",
    ]
    low = view["body"]["low_durability"]
    assert "主手铁镐（低耐久，剩 4%）" in low
    assert "头部铁头盔（低耐久，剩 20%）" in low
    assert "铁胸甲" not in low

    # 白话一句话现场仍不带数字且物品去重正常
    brief = glance_brief(view)
    assert "背包里有铁镐、石斧。" in brief
    assert not any(ch.isdigit() for ch in brief)

    # 旧版无 durability / gear_bars 字段时无缝兼容原有输出
    legacy_view = glance_self(
        MaicraftReply(
            ok=True,
            data={
                "held": "minecraft:stone_pickaxe",
                "inventory": [{"item": "minecraft:cobblestone", "count": 32}],
            },
        )
    )
    assert legacy_view["inventory"] == ["minecraft:cobblestone ×32"]
    assert "low_durability" not in legacy_view["body"]


def test_glance_self_distinguishes_powered_gear_from_durability_gear() -> None:
    """速览低比例进度条：AE2 / 应用机械带电装备报低电量，石英切割刀与原版工具报低耐久。"""
    powered_view = glance_self(
        MaicraftReply(
            ok=True,
            data={
                "held": "ae2:portable_item_cell_4k",
                "gear_bars": [
                    {"slot": "mainhand", "item": "ae2:portable_item_cell_4k", "bar_percent": 15},
                    {"slot": "offhand", "item": "ae2:matter_cannon", "bar_percent": 15},
                    {"slot": "head", "item": "appmek:portable_chemical_cell_1k", "bar_percent": 15},
                ],
            },
        )
    )
    low_powered = powered_view["body"]["low_durability"]
    assert "主手ae2:portable_item_cell_4k（低电量，剩 15%）" in low_powered
    assert "副手ae2:matter_cannon（低电量，剩 15%）" in low_powered
    assert "头部appmek:portable_chemical_cell_1k（低电量，剩 15%）" in low_powered
    assert "低耐久" not in low_powered

    durability_view = glance_self(
        MaicraftReply(
            ok=True,
            data={
                "held": "ae2:certus_quartz_cutting_knife",
                "gear_bars": [
                    {"slot": "mainhand", "item": "ae2:certus_quartz_cutting_knife", "bar_percent": 15},
                    {"slot": "offhand", "item": "minecraft:iron_pickaxe", "bar_percent": 15},
                ],
            },
        )
    )
    low_durability = durability_view["body"]["low_durability"]
    assert "主手ae2:certus_quartz_cutting_knife（低耐久，剩 15%）" in low_durability
    assert "副手铁镐（低耐久，剩 15%）" in low_durability
    assert "低电量" not in low_durability


async def test_glance_scene_and_nearby_player_names_merge_online_players_and_keep_empty_list() -> None:
    """全服在线名单与真实身边玩家彻底解耦：online_player_names 合并视野内外供脱敏，visible_nearby_player_names 仅认近身实体。"""
    populated = MaicraftReply(
        ok=True,
        data={
            "entities": [
                {"type": "minecraft:player", "name": "PlayerA", "distance": 6},
                {"type": "minecraft:player", "name": "PlayerB", "distance": 45},
                {"type": "minecraft:player", "name": "PlayerLegacy"},
                {"type": "minecraft:cow", "name": "奶牛", "distance": 4},
            ],
            "online_players_not_nearby": ["PlayerB", "PlayerC", "  ", "PlayerA"],
        },
    )
    view = glance_scene(populated)
    assert view["online_players"] == ["PlayerA", "PlayerB", "PlayerLegacy", "PlayerC"]
    # 脱敏用全服在线名单覆盖视野内实体与视野外在线名单
    assert online_player_names(populated) == ("PlayerA", "PlayerB", "PlayerLegacy", "PlayerC")
    # 真实身边玩家名单仅含近身（≤24格或旧版无距离）的实体，绝不混入视野外在线名单或超距实体
    assert visible_nearby_player_names(populated) == ("PlayerA", "PlayerLegacy")
    assert nearby_player_names(populated) == ("PlayerA", "PlayerLegacy")

    # 服内除角色自己外没有其他玩家在线：online_players 必须保留为空列表，不省略键
    alone_view = glance_scene(MaicraftReply(ok=True, data={"entities": [{"type": "minecraft:pig", "distance": 5}]}))
    assert "online_players" in alone_view and alone_view["online_players"] == []
    assert alone_view["online_players_complete"] is False
    with_remote = glance_scene(
        MaicraftReply(ok=True, data={"entities": [], "online_players_not_nearby": [{"name": "River"}]})
    )
    assert with_remote["online_players"] == ["River"]

    # 周边读取失败：返回 nearby_error，不伪造 online_players 空列表
    failed = MaicraftReply(ok=False, error_code="not_in_world", error_message="角色不在世界里")
    failed_view = glance_scene(failed)
    assert failed_view == {"nearby_error": "角色不在世界里"} and "online_players" not in failed_view
    assert online_player_names(failed) == ()
    assert visible_nearby_player_names(failed) == ()
    assert nearby_player_names(failed) == ()

    # 端到端校验：游戏情境 players 仍同步带上视野外在线玩家名，供对外请求统一遮名
    server = FakeMaicraft()
    server.self_view["position"] = {"x": 0.0, "y": 64.0, "z": 0.0, "dimension": _OVERWORLD}
    server.scene_view["entities"] = [
        {"id": "e1", "type": "minecraft:player", "name": "PlayerA", "direction": "前方", "distance": 6}
    ]
    server.scene_view["online_players_not_nearby"] = ["PlayerC", "PlayerA"]
    registry = ToolRegistry()
    agent, _llm, _bus = await make_minecraft_agent(server, lambda _m: _resp("好"), registry=registry)
    await agent._glance()
    situation = registry.current_situations(for_agent="streamer")["minecraft"]
    assert situation.players == ("PlayerA", "PlayerC")
    await agent.stop()


def test_game_prompt_allows_survival_click_commands_while_forbidding_admin_shortcuts() -> None:
    """游戏 Agent 提示词：禁止用管理员命令走捷径，允许在符合目标或主播要求时经 chat 发送可点击执行的生存玩家命令。"""
    reset_prompt_manager()
    try:
        game = get_prompt_manager().render("amaidesu_minecraft_agent")
    finally:
        reset_prompt_manager()
    assert "`chat` 默认不执行任何游戏命令" not in game


@pytest.mark.parametrize(
    ("raw_entity", "expected_label", "expected_item", "expected_count"),
    [
        (
            {"type": "minecraft:item", "distance": 2, "traits": {"物品": "minecraft:redstone", "数量": 18}},
            "地上的redstone×18",
            "redstone",
            18,
        ),
        (
            {"type": "minecraft:item", "distance": 2, "traits": {"物品": "minecraft:iron_pickaxe", "数量": 1}},
            "地上的铁镐",
            "铁镐",
            1,
        ),
        (
            {
                "type": "item",
                "distance": 3,
                "traits": {"物品": "touhou_little_maid:smart_slab_empty", "数量": "2"},
            },
            "地上的魂符（smart_slab_empty）×2",
            "魂符（smart_slab_empty）",
            2,
        ),
        ({"type": "minecraft:item", "distance": 2}, "掉落物", None, None),
        ({"type": "item", "distance": 2, "traits": {}}, "掉落物", None, None),
    ],
    ids=["stack_redstone", "single_iron_pickaxe", "short_type_mod_item", "no_traits_fallback", "empty_traits_fallback"],
)
def test_dropped_item_entities_expand_real_names_and_counts(
    raw_entity: Dict[str, Any],
    expected_label: str,
    expected_item: str | None,
    expected_count: int | None,
) -> None:
    """地面掉落物（minecraft:item / item）读取物品与数量特征展开为实名短称，缺失特征时回退“掉落物”，不裸出英文 item。"""
    assert entity_label(raw_entity) == expected_label
    described = described_entity(raw_entity, {})
    assert described["kind"] == "掉落物"
    assert described.get("item") == expected_item
    assert described.get("count") == expected_count
    assert entity_label(described) == expected_label
    scene_view = glance_scene(MaicraftReply(ok=True, data={"entities": [raw_entity]}))
    brief = glance_brief(scene_view)
    assert f"身边还有{expected_label}。" == brief
    assert "身边还有item" not in brief


def test_glance_brief_ranks_players_pets_and_dropped_items_before_static_decorations() -> None:
    """基地墙面挂满展示框、画、盔甲架与拴绳结时，身边摘要优先报玩家、有主/命名生物与地面掉落物，防止掉落物被装饰物挤进“等”。"""
    scene = {
        "entities": [
            {"id": "d1", "type": "minecraft:leash_knot", "distance": 1.0},
            {"id": "d2", "type": "minecraft:glow_item_frame", "distance": 1.5},
            {"id": "d3", "type": "minecraft:item_frame", "distance": 2.0},
            {"id": "d4", "type": "minecraft:armor_stand", "distance": 2.2},
            {"id": "d5", "type": "minecraft:painting", "distance": 2.5},
            {"id": "d6", "type": "interaction", "distance": 2.8},
            {
                "id": "i1",
                "type": "minecraft:item",
                "distance": 3.5,
                "traits": {"物品": "minecraft:redstone", "数量": 18},
            },
            {
                "id": "i2",
                "type": "minecraft:item",
                "distance": 4.0,
                "traits": {"物品": "minecraft:iron_pickaxe", "数量": 1},
            },
            {
                "id": "w1",
                "type": "minecraft:wolf",
                "name": "小白",
                "distance": 5.0,
                "traits": {"驯服": "别人的", "驯服者": "PlayerB"},
            },
            {"id": "p1", "type": "minecraft:player", "name": "PlayerA", "distance": 6.0},
        ]
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    brief = glance_brief(view)
    assert brief == "身边还有玩家（叫PlayerA）、PlayerB的狼（叫小白）、地上的redstone×18、地上的铁镐等。"


def test_glance_brief_includes_self_account_when_present() -> None:
    """当 self_account 非空时，一句话现场带出角色自身游戏名，供只读 brief 的快反应通道识别系统播报里的自己。"""
    self_view = glance_self(
        MaicraftReply(
            ok=True,
            data={
                "name": "TestBot",
                "position": {"x": 0.0, "y": 64.0, "z": 0.0, "dimension": "minecraft:overworld"},
                "health": 20,
                "food": 20,
            },
        )
    )
    assert self_view["self_account"] == "TestBot"
    brief = glance_brief({**self_view, "biome": "minecraft:plains"})
    assert brief.startswith("你是TestBot。在主世界的平原。")
    assert "你是" not in glance_brief({"body": {"dimension": "minecraft:overworld"}})


def test_glance_scene_filters_occluded_and_out_of_view_wild_mobs_and_keeps_legacy() -> None:
    """遮挡实体（visible=False）和 4 格外视野外普通野生生物（in_view=False）不进前景速览；
    敌对、玩家、掉落物、有归属/自定义名、4 格内贴身及无 in_view 字段的旧版实体全部保留。"""
    scene = {
        "entities": [
            # 隔墙熊猫（visible=False）：必须过滤
            {"id": "e1", "type": "minecraft:panda", "distance": 10.0, "hostile": False, "visible": False},
            # 视野外 8 格的普通野生羊（in_view=False, distance>4）：过滤
            {
                "id": "e2",
                "type": "minecraft:sheep",
                "distance": 8.0,
                "hostile": False,
                "visible": True,
                "in_view": False,
            },
            # 视野外但贴身 3.5 格的野生猪：保留
            {"id": "e3", "type": "minecraft:pig", "distance": 3.5, "hostile": False, "visible": True, "in_view": False},
            # 视野外但正在正后方的敌对僵尸：保留
            {
                "id": "e4",
                "type": "minecraft:zombie",
                "distance": 9.0,
                "hostile": True,
                "visible": True,
                "in_view": False,
            },
            # 视野外的玩家：保留
            {
                "id": "e5",
                "type": "minecraft:player",
                "name": "同伴甲",
                "distance": 12.0,
                "hostile": False,
                "visible": True,
                "in_view": False,
            },
            # 视野外但有自定义名的羊：保留
            {
                "id": "e6",
                "type": "minecraft:sheep",
                "name": "雪球",
                "distance": 11.0,
                "hostile": False,
                "visible": True,
                "in_view": False,
            },
            # 视野外但为地面掉落物：保留
            {
                "id": "e7",
                "type": "minecraft:item",
                "distance": 7.0,
                "hostile": False,
                "visible": True,
                "in_view": False,
                "traits": {"物品": "minecraft:iron_ingot", "数量": 2},
            },
            # 旧版 Mod 未传 visible / in_view 的普通野生牛：兼容保留
            {"id": "e8", "type": "minecraft:cow", "distance": 10.0, "hostile": False},
            # 视野外但有驯服归属的狼：保留
            {
                "id": "e9",
                "type": "minecraft:wolf",
                "distance": 10.0,
                "hostile": False,
                "visible": True,
                "in_view": False,
                "traits": {"驯服": "你的"},
            },
        ],
        "facilities": [
            # 设施无 visible 字段：不误过滤
            {"block": "minecraft:chest", "direction": "前方", "distance": 4.0},
        ],
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    kept_types_and_names = [(e["type"], e.get("name")) for e in view["entities"]]
    assert ("minecraft:panda", None) not in kept_types_and_names
    assert ("minecraft:sheep", None) not in kept_types_and_names
    assert ("minecraft:pig", None) in kept_types_and_names
    assert ("minecraft:zombie", None) in kept_types_and_names
    assert ("minecraft:player", "同伴甲") in kept_types_and_names
    assert ("minecraft:sheep", "雪球") in kept_types_and_names
    assert ("minecraft:item", None) in kept_types_and_names
    assert ("minecraft:cow", None) in kept_types_and_names
    assert ("minecraft:wolf", None) in kept_types_and_names
    assert len(view["facilities"]) == 1


def test_glance_scene_and_brief_surface_visible_signs() -> None:
    """glance_scene 读取可见告示牌并精简排序，glance_brief 渲染进一句话现场供主播直接读牌。"""
    scene = {
        "signs": [
            {
                "id": "b1",
                "block": "minecraft:oak_wall_sign",
                "distance": 4.0,
                "direction": "左前",
                "text": "简易鼓风机熔炉",
            },
            {
                "id": "b2",
                "block": "minecraft:oak_wall_sign",
                "distance": 2.0,
                "direction": "前方",
                "text": "这里取产物",
            },
            {"id": "b3", "block": "minecraft:oak_sign", "distance": 3.0, "text": "墙后告示牌", "visible": False},
            {"id": "b4", "block": "minecraft:oak_sign", "distance": 1.0, "text": "   "},
        ]
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    assert [s["text"] for s in view["signs"]] == ["这里取产物", "简易鼓风机熔炉"]
    assert view["signs"][0]["direction"] == "前方" and view["signs"][0]["distance"] == 2.0
    brief = glance_brief(view)
    assert "附近告示牌写着：这里取产物、简易鼓风机熔炉" in brief
    assert "墙后告示牌" not in brief


def test_glance_scene_close_exempts_occluded_player_and_targeting_hostile() -> None:
    """24 格内 visible=False 的墙后非潜行玩家与锁定我的敌对怪按 Mod 豁免保留，普通墙后怪与野生动物仍过滤。"""
    scene = {
        "entities": [
            # 24 格内隔墙玩家：豁免保留
            {
                "id": "p1",
                "type": "minecraft:player",
                "name": "同伴乙",
                "distance": 12.0,
                "hostile": False,
                "visible": False,
                "in_view": False,
            },
            # 24 格内隔墙但已锁定我的敌对怪：豁免保留
            {
                "id": "h1",
                "type": "minecraft:skeleton",
                "distance": 10.0,
                "hostile": True,
                "targeting_me": True,
                "visible": False,
                "in_view": False,
            },
            # 24 格内隔墙且未锁定我的敌对怪：过滤
            {
                "id": "h2",
                "type": "minecraft:creeper",
                "distance": 10.0,
                "hostile": True,
                "targeting_me": False,
                "visible": False,
                "in_view": False,
            },
            # 24 格内隔墙野生动物：过滤
            {
                "id": "m1",
                "type": "minecraft:panda",
                "distance": 8.0,
                "hostile": False,
                "visible": False,
                "in_view": False,
            },
        ],
        "facilities": [
            {"block": "minecraft:furnace", "direction": "右侧", "distance": 3.0},
        ],
    }
    view = glance_scene(MaicraftReply(ok=True, data=scene))
    kept = [(e["type"], e.get("name")) for e in view["entities"]]
    assert ("minecraft:player", "同伴乙") in kept
    assert ("minecraft:skeleton", None) in kept
    assert ("minecraft:creeper", None) not in kept
    assert ("minecraft:panda", None) not in kept
    assert len(view["facilities"]) == 1
