"""maicraft_attention 采集器测试：长轮询 MaiCraft v1 的任务事件流，把身体遭遇转成 game.body.* 事件。

采集器代码归属 Minecraft Agent 包（游戏相关适配器内聚），装配走采集器框架。

覆盖：
- 元数据/继承/配置默认值
- 分类：临时任务开始与结束、处理不了的需求进叙事通道，目标运行的处境变化不进
- 摘要：Mod 那句话改成观众听得懂的白话，坐标、血量这类遥测不进事件
- 增量语义：首读只建游标（翻过积压页），之后带流编号与游标长轮询
- 换流：只重置游标、不转发换流前后的历史
- 读取失败：游标不动（那一段事件不能因此永久丢失）
- 连接失败：采集循环不终止，稍后重试（游戏可能后启动）
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from src.agents.minecraft.attention_collector import MaicraftAttentionCollector
from src.agents.minecraft.attention_matrix import (
    KIND_TO_EVENT,
    classify,
    is_dangerous_reflex,
    summarize,
    without_coordinates,
)
from src.agents.minecraft.chosen_death import CHOSEN_DEATH_LINE
from src.modules.agents.companions import build_companion_collectors, owner_of
from src.modules.collectors.base import BaseCollector, CollectorState
from src.modules.collectors.factory import SUPPORTED_COLLECTORS
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from tests.config.helpers import wait_until

from .minecraft_collector_fakes import FakeEventBus as _FakeEventBus
from .minecraft_collector_fakes import FakeMcpClient as _FakeClient
from .minecraft_collector_fakes import events_page as _page
from .minecraft_collector_fakes import fake_client_factory
from .minecraft_collector_fakes import make_primed_collector


def _event(cursor: int, kind: str, message: str = "", goal_id: int = -1, **extra: Any) -> Dict[str, Any]:
    return {"cursor": cursor, "kind": kind, "goal_id": goal_id, "message": message, **extra}


async def _advance_cursor(collector: MaicraftAttentionCollector, client: _FakeClient, cursor: int) -> None:
    """把游标推进到指定位置：一页"提醒"事件不转出（采集器对它静默），正好借它挪游标。"""
    client.pages.append(_page([_event(cursor, "reminder", "计时到点")], cursor=cursor))
    assert await collector.drain_once() is True


# 契约


def test_collector_metadata_and_registration() -> None:
    """身体事件流是 Minecraft Agent 的附属采集器：不在通用采集器名单里，随 Minecraft Agent 构造。"""
    assert issubclass(MaicraftAttentionCollector, BaseCollector)
    assert MaicraftAttentionCollector.name == "maicraft_attention"
    assert "maicraft_attention" not in SUPPORTED_COLLECTORS
    assert owner_of("maicraft_attention") == "minecraft"
    names = [collector.name for collector in build_companion_collectors("minecraft", {})]
    assert "maicraft_attention" in names


def test_config_defaults() -> None:
    cfg = MaicraftAttentionCollector.ConfigSchema()
    assert cfg.mcp.url.endswith("/mcp")
    assert 1000 <= cfg.wait_ms <= 55_000


def test_classification_keeps_body_encounters_and_drops_goal_progress() -> None:
    """分类表：身体先处理的急事与处理不了的需求进叙事通道，目标运行的处境变化不进。"""
    assert classify("temporary_task_started") == "reflex_started"
    assert classify("temporary_task_finished") == "reflex_finished"
    assert classify("need_unhandled") == "need_unhandled"
    assert classify("character_died") == "died", "角色死亡归已有的 died 事件"
    for goal_kind in ("started", "asked", "paused", "resumed", "finished", "stalled", "death_recovery_applied"):
        assert classify(goal_kind) is None, f"{goal_kind} 是游戏 Agent 的任务通道"
    # 步进完成是主播可讲的进展，转 game.milestone 通道
    assert classify("step_finished") == "milestone"
    assert classify("something_new") == "unknown", "上游新增种类不丢，但事件类型集合保持封闭"
    assert classify("") is None


def test_hurt_and_dimension_change_are_encounters_and_reminders_stay_silent() -> None:
    """一阵挨打只来一条、归 attacked；换维度归 dimension_changed；提醒是写给游戏 Agent 的，不进叙事通道。"""
    assert classify("hurt") == "attacked"
    assert classify("dimension_changed") == "dimension_changed"
    assert classify("reminder") is None
    assert classify("gear_broken") == "gear_broken", "装备用坏语义稳定，有专门的叙事种类"
    assert classify("discovered") == "discovered"
    assert classify("follow_status") == "follow_status"
    assert classify("sky_changed") == "sky_changed", "天色变了是观众也看得见的变化，进叙事通道而不是静默"
    assert classify("timer_due") is None, "计时到点是游戏 Agent 给自己定的回头看一眼，后续进展另走步进完成与交付"


@pytest.mark.parametrize(
    ("kind", "source", "message", "expected"),
    [
        # 下面的原话都摘自真实直播的事件流：Mod 写给游戏 Agent 的说法换成观众听得懂的白话，数字一律不念
        ("attacked", "hurt", "摔了一下，掉了 1.7 点血，还剩 18.3 点", "摔了一下"),
        ("attacked", "hurt", "被苦力怕炸到一下，掉了 1 点血，还剩 7.8 点", "被苦力怕炸到一下，血掉了不少"),
        ("attacked", "hurt", "摔了 2 下，掉了 4.4 点血，还剩 17.4 点", "摔了好几下"),
        ("attacked", "hurt", "被骷髅（e12）射中 3 下，掉了 6 点血，还剩 3 点", "被骷髅射中好几下，血快没了"),
        (
            "died",
            "character_died",
            "角色死了（Dev被蜘蛛杀死了），等重生，它下的目标停在原地，目标 426 maicraft:obtain 第 0 步，"
            "看现场决定下一件做什么，重生后接着做",
            "死了：被蜘蛛杀死了，等重生，重生后接着做",
        ),
        (
            "need_unhandled",
            "need_unhandled",
            "饿了但没吃上，弄吃的过了 60 秒还没弄到（在弄#c:foods/cooked_meat 里的任一物品），先回去继续干活",
            "有件事没办成：饿了但没吃上，先回去继续干活",
        ),
        (
            "reflex_finished",
            "temporary_task_finished",
            "已撤离，甩开了追兵（手上没有任何武器，对面会还手），离打点 27 格",
            "急事处理完了：跑开了，甩开了追兵（手上没有任何武器，对面会还手）",
        ),
        (
            "reflex_finished",
            "temporary_task_finished",
            "自卫结束，回到打点，没见打倒哪只（拿 minecraft:string 挥中 1 下），位移 1 格，掉了约 1 颗心",
            "急事处理完了：打完了，没打倒哪只，掉了点血",
        ),
        (
            "reflex_finished",
            "temporary_task_finished",
            "自卫结束，回到打点，位移 1 格，掉了约 0 颗心",
            "急事处理完了：打完了，没掉血",
        ),
        # 范围限定换成"附近"但不丢：说成"根本没床"就是没凭据的断言
        (
            "reflex_finished",
            "temporary_task_finished",
            "天黑了想去睡，没睡成，睡觉没有完成，32 格内没有能睡的床，身上也没带床"
            "（扫到 1 张床，都睡不上，1 张超出这次肯走的距离），夜里不走远路去睡，也不摸黑去弄床",
            "急事处理完了：天黑了想去睡，没睡成，附近没有能睡的床，身上也没带床，夜里不走远路去睡，也不摸黑去弄床",
        ),
        (
            "reflex_finished",
            "temporary_task_finished",
            "捡回了死时撒在地上的东西（身上多了 3 格），接着干活",
            "急事处理完了：捡回了死时撒在地上的东西，接着干活",
        ),
        (
            "reflex_finished",
            "temporary_task_finished",
            "退回了安全处，继续干活",
            "急事处理完了：退回了安全处，继续干活",
        ),
        (
            "reflex_started",
            "temporary_task_started",
            "被威胁，插入自卫：打点在 3, 64, -9",
            "先放下手上的事：被怪盯上了，先自卫",
        ),
        # 内部步骤码（Mod 写给执行侧的状态机码）不进叙事：整句白话里只丢码那截
        (
            "reflex_started",
            "temporary_task_started",
            "生存需求「夜晚」插进临时任务，睡觉，CHOOSE_BED",
            "先放下手上的事：生存需求「夜晚」插进临时任务，睡觉",
        ),
        (
            "reflex_started",
            "temporary_task_started",
            "刚重生，回死的地方捡东西（还有 285 秒就消失）",
            "先放下手上的事：刚重生，回死的地方捡东西",
        ),
        # 括号里的时间天气说得出口就照念；夹了倒计时这种数字就整段不要，不留半截
        (
            "sky_changed",
            "sky_changed",
            "天黑了，到了能睡的时间（傍晚，晴）",
            "天色变了：天黑了，到了能睡的时间（傍晚，晴）",
        ),
        ("sky_changed", "sky_changed", "开始下雨了（夜晚，距天亮约 8 分钟；雨）", "天色变了：开始下雨了"),
        (
            "gear_broken",
            "gear_broken",
            "装备用坏了，mainhand 的 minecraft:iron_pickaxe 耐久打空消灭了（满耐久 250，最后看到剩 1）",
            "装备用坏了：铁镐坏了",
        ),
        ("discovered", "discovered", "发现群系 minecraft:lush_caves（脚下）", "发现了新东西：繁茂洞穴（脚下）"),
        ("discovered", "discovered", "看见一片岩浆湖", "发现了新东西：看见一片岩浆湖"),
        ("follow_status", "follow_status", "跟丢了在找：他过了门", "跟着人走时：跟丢了在找，他过了门"),
        (
            "unknown",
            "stalled",
            "目标 425（maicraft:obtain（做一张床所需的 3 块羊毛））已经 10 分钟没有任何新事件，"
            "仍在推进中，用 goal 按编号看它此刻在做什么，不会再动了就取消",
            "手上的事好一阵没进展了",
        ),
        ("dimension_changed", "dimension_changed", "从主世界到了下界，落在 12, 70, -8", "换了个维度：从主世界到了下界"),
        ("need_unhandled", "need_unhandled", "", "有件事没办成"),
        ("unknown", "something_new", "", "游戏里有了新动静"),
    ],
)
def test_summary_is_plain_speech_for_viewers(kind: str, source: str, message: str, expected: str) -> None:
    """摘要是观众听得懂的白话：开头说清是什么事，幕后说法换掉，坐标、血量、格数、秒数一律不念。"""
    assert summarize(kind, source, message) == expected


def test_without_coordinates_keeps_milestone_conclusions() -> None:
    """进展结论句只去坐标与观察编号（不走白话化），不留"停在了"这种残片。"""
    assert (
        without_coordinates("自卫结束但走不回打点（还差 7 格），停在了 3, 64, 9；主任务已暂停，等下一步指示")
        == "自卫结束但走不回打点（还差 7 格），主任务已暂停，等下一步指示"
    )
    # 物品、能力 ID 里的英文冒号不是断句符：sequence 每步做完的结论原样保留 ID，句间冒号照旧重组为逗号
    assert (
        without_coordinates("第 3 步（maicraft:build，砌东墙）：按图建好了")
        == "第 3 步（maicraft:build，砌东墙），按图建好了"
    )
    assert without_coordinates("挖到了: 3 个 minecraft:iron_ore") == "挖到了，3 个 minecraft:iron_ore"


def test_body_event_names_are_the_closed_kind_set() -> None:
    """各身体事件与 milestone 转发事件各就各位，通配订阅仍然可用。"""
    assert CoreEvents.GAME_BODY_WILDCARD == "game.body.#"
    assert set(KIND_TO_EVENT.values()) == {
        CoreEvents.GAME_BODY_ATTACKED,
        CoreEvents.GAME_BODY_ATTACK_ENDED,
        CoreEvents.GAME_BODY_DIED,
        CoreEvents.GAME_BODY_RESPAWNED,
        CoreEvents.GAME_BODY_REFLEX_STARTED,
        CoreEvents.GAME_BODY_REFLEX_FINISHED,
        CoreEvents.GAME_BODY_DIMENSION_CHANGED,
        CoreEvents.GAME_BODY_NEED_UNHANDLED,
        CoreEvents.GAME_BODY_UNKNOWN,
        CoreEvents.GAME_BODY_GEAR_BROKEN,
        CoreEvents.GAME_BODY_DISCOVERED,
        CoreEvents.GAME_BODY_FOLLOW_STATUS,
        CoreEvents.GAME_BODY_SKY_CHANGED,
        CoreEvents.GAME_BODY_PLAYER_BODY_LANGUAGE,
        CoreEvents.GAME_BODY_PLAYER_BLOCK_USE,
        CoreEvents.GAME_BODY_OTHERS_FOOD_TAKEN,
        CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
        CoreEvents.GAME_BODY_RARE_SIGHTED,
        CoreEvents.GAME_BODY_ITEMS_TOSSED,
        CoreEvents.GAME_MILESTONE,
    }
    assert all(ev.rsplit(".", 1)[-1] == k for k, ev in KIND_TO_EVENT.items()), "判别字段必须等于事件名末段"


def test_body_payload_requires_game_and_kind() -> None:
    """游戏标识由发布方给定（框架不假定是哪款游戏），缺 game 直接报错。"""
    payload = BodyEventPayload(game="minecraft", kind="reflex_started", summary="先放下手上的事")
    assert payload.game == "minecraft" and payload.timestamp_ms > 0
    assert payload.reflex_in_danger is False
    with pytest.raises(ValidationError):
        BodyEventPayload(kind="reflex_started", summary="先放下手上的事")


@pytest.mark.parametrize(
    ("message", "dangerous"),
    [
        ("被威胁，插入自卫：打点在 3, 64, -9", True),
        ("自卫：有僵尸打过来", True),
        ("生存需求「自卫」插进临时任务，自卫，ENGAGE", True),
        ("生存需求「夜晚」插进临时任务，睡觉，CHOOSE_BED", False),
        ("刚重生，回死的地方捡东西（还有 285 秒就消失）", False),
        ("生存需求「饥饿」插进临时任务，吃饭，EAT", False),
        ("退离边沿，退回安全处", False),
    ],
)
def test_only_combat_reflex_is_marked_dangerous(message: str, dangerous: bool) -> None:
    assert is_dangerous_reflex(message) is dangerous


# 增量读取与转发


async def test_first_read_skips_the_backlog_without_forwarding() -> None:
    """首读拿到的是流里最早保留的事件：翻到最新再开始，陈年事件不灌进系统。"""
    bus = _FakeEventBus()
    collector = MaicraftAttentionCollector(  # type: ignore[arg-type]
        config={}, event_bus=bus, client_factory=fake_client_factory()
    )
    assert await collector._ensure_ready() is True
    client = _FakeClient.instances[-1]
    client.pages.append(_page([_event(1, "temporary_task_started", "被威胁")], cursor=1, has_more=True))
    client.pages.append(_page([_event(2, "temporary_task_finished", "自卫结束")], cursor=2))

    await collector.drain_once()

    assert collector.stream_position == ("stream-A", 2)
    assert bus.events == []
    assert client.read_calls[0]["arguments"] == {"wait_ms": 0}
    assert client.read_calls[1]["arguments"] == {"stream_id": "stream-A", "after_cursor": 1, "wait_ms": 0}


async def test_incremental_read_forwards_only_body_encounters() -> None:
    """增量读取：只把身体遭遇转出去，目标运行的事件留给游戏 Agent。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    await _advance_cursor(collector, client, 5)
    client.pages.append(
        _page(
            [
                _event(6, "temporary_task_started", "被威胁，插入自卫：打点在 3, 64, -9"),
                _event(7, "finished", "砍了 5 块原木", goal_id=3),
                _event(8, "need_unhandled", "饿了但没吃上：身上没有食物；先回去继续干活"),
            ],
            cursor=8,
        )
    )

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [
        CoreEvents.GAME_BODY_REFLEX_STARTED,
        CoreEvents.GAME_BODY_NEED_UNHANDLED,
    ]
    started, need = bus.events[0][1], bus.events[1][1]
    assert started.kind == "reflex_started" and started.source_event_type == "temporary_task_started"
    assert started.summary == "先放下手上的事：被怪盯上了，先自卫" and started.resolved is False
    assert started.reflex_in_danger is True
    assert need.summary == "有件事没办成：饿了但没吃上，身上没有食物，先回去继续干活"
    # 坐标与游标这类遥测不入事件（比对时去掉随机 id，免得 uuid 里碰巧出现 "-9"）
    dumped = json.dumps([payload.model_dump(exclude={"id"}) for _, payload in bus.events], ensure_ascii=False)
    assert "-9" not in dumped and "cursor" not in dumped
    second = client.read_calls[-1]["arguments"]
    assert second == {"stream_id": "stream-A", "after_cursor": 5, "wait_ms": 25_000}
    assert collector.stream_position == ("stream-A", 8)


async def test_sleep_reflex_is_still_forwarded_but_not_marked_dangerous() -> None:
    """睡觉等生存调度仍作为身体遭遇转发，但不会写入进房欢迎的危急状态。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    await _advance_cursor(collector, client, 5)
    client.pages.append(
        _page([_event(6, "temporary_task_started", "生存需求「夜晚」插进临时任务，睡觉，CHOOSE_BED")], cursor=6)
    )

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [CoreEvents.GAME_BODY_REFLEX_STARTED]
    sleeping = bus.events[0][1]
    assert sleeping.kind == "reflex_started" and sleeping.reflex_in_danger is False


async def test_hurt_carries_the_attacker_through_to_the_payload() -> None:
    """Mod 在 hurt 事件上铺的攻击者字段透传进 attacked 的 attacker；没带时保持空串。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(
                    6,
                    "hurt",
                    "被骷髅（e3）射中 3 下，掉了 6 点血，还剩 8 点",
                    attacker="minecraft:skeleton",
                    attacker_name="骷髅",
                    attacker_entity_id=3,
                ),
                _event(7, "hurt", "摔了 2 下，掉了 4.4 点血，还剩 17.4 点"),
            ],
            cursor=7,
        )
    )

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [CoreEvents.GAME_BODY_ATTACKED, CoreEvents.GAME_BODY_ATTACKED]
    with_attacker, without = bus.events[0][1], bus.events[1][1]
    assert with_attacker.attacker == "minecraft:skeleton"
    assert with_attacker.summary == "被骷髅射中好几下，血快没了" or "骷髅" in with_attacker.summary
    assert without.attacker == ""


async def test_step_finished_forwards_to_milestone_without_coordinates() -> None:
    """步进完成 → game.milestone：结论句原样转出（去坐标/观察编号），目标完成仍不转发。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(6, "step_finished", "采集完成：8 个橡木原木进了背包，位置 3, 64, -9", goal_id=3),
                _event(7, "finished", "目标完成", goal_id=3),
            ],
            cursor=7,
        )
    )

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [CoreEvents.GAME_MILESTONE]
    name, payload = bus.events[0]
    assert name == CoreEvents.GAME_MILESTONE
    assert payload.game == "minecraft"
    assert payload.event_type == "milestone"
    # 坐标这类遥测不进事件，结论句本身保留（冒号是 without_coordinates 的断句符，重组为逗号）
    assert payload.message == "采集完成，8 个橡木原木进了背包"
    assert "-9" not in payload.message


async def test_step_finished_milestone_carries_the_save_of_its_page() -> None:
    """步进完成转出的里程碑带着这一页所在的存档；旧版 Mod 的页没有 world，存档留空。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    page = _page([_event(6, "step_finished", "水车搭好了", goal_id=3)], cursor=6)
    page["world"] = {"id": "aaa", "name": "老家", "source": "world_id_file"}
    client.pages.append(page)
    client.pages.append(_page([_event(7, "step_finished", "屋顶封好了", goal_id=3)], cursor=7))

    await collector.drain_once()
    await collector.drain_once()

    saves = [(payload.save_id, payload.save_name) for _name, payload in bus.events]
    assert saves == [("aaa", "老家"), ("", "")]


async def test_finished_temporary_task_is_marked_resolved() -> None:
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(_page([_event(6, "temporary_task_finished", "自卫结束，回到打点；位移 2 格")], cursor=6))

    await collector.drain_once()

    name, payload = bus.events[0]
    assert name == CoreEvents.GAME_BODY_REFLEX_FINISHED and payload.resolved is True


async def test_death_during_a_suicide_is_told_as_going_home() -> None:
    """寻死跑着的时候死了：给主播的话换成"回家"，不当事故讲；寻死结束后再死照常讲。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(6, "started", "开始：maicraft:suicide（回家补满血）", goal_id=9),
                _event(7, "character_died", "Alex被杀死了"),
                _event(8, "finished", "目标完成", goal_id=9),
                _event(9, "character_died", "Alex被僵尸杀死了"),
            ],
            cursor=9,
        )
    )

    await collector.drain_once()

    chosen, accident = [payload for name, payload in bus.events if name == CoreEvents.GAME_BODY_DIED]
    assert chosen.summary.startswith(CHOSEN_DEATH_LINE) and "不是出事" in chosen.summary
    assert "回家补满血" in chosen.summary
    assert accident.summary != CHOSEN_DEATH_LINE and accident.summary.startswith("死了")


async def test_death_message_marked_suicide_is_told_as_going_home() -> None:
    """sequence 包着的寻死没有可盯的独立寻死目标事件：死亡原文自带 Mod 的寻死标识时同样按自己选的死讲。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(6, "character_died", "死了：被杀死了，等重生，寻死，发寻死命令，重生后接着做"),
            ],
            cursor=6,
        )
    )

    await collector.drain_once()

    [(_, payload)] = bus.events
    assert payload.kind == "died" and payload.intentional is True
    assert payload.summary.startswith(CHOSEN_DEATH_LINE)


async def test_current_step_sets_return_intent_before_the_step_finishes() -> None:
    """步骤开始先于死讯，不等完成事件，也不把其他步骤的事故当作回城。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(6, "started", goal_id=9, ability="maicraft:sequence"),
                _event(7, "step_started", goal_id=9, ability="maicraft:eat"),
                _event(8, "step_started", goal_id=9, ability="maicraft:suicide"),
                _event(9, "character_died", "角色死亡"),
                _event(10, "step_finished", "已重生", goal_id=9, ability="maicraft:suicide"),
                _event(11, "step_started", goal_id=9, ability="maicraft:travel"),
                _event(12, "character_died", "意外坠落"),
            ],
            cursor=12,
        )
    )
    await collector.drain_once()
    assert classify("step_started") is None
    assert [item.intentional for name, item in bus.events if name == CoreEvents.GAME_BODY_DIED] == [True, False]


async def test_stale_suicide_does_not_soften_a_later_death() -> None:
    """寻死的结束事件漏读：记下的编号放久了作废，之后真出事照常讲。"""
    now = [0]
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector, clock=lambda: now[0])
    client.pages.append(_page([_event(6, "started", "开始：maicraft:suicide", goal_id=9)], cursor=6))
    await collector.drain_once()

    now[0] = 11 * 60 * 1000
    client.pages.append(_page([_event(7, "character_died", "Alex被苦力怕炸死了")], cursor=7))
    await collector.drain_once()

    [(_, payload)] = bus.events
    assert payload.summary != CHOSEN_DEATH_LINE


async def test_food_taken_from_others_reaches_the_streamer_with_how_to_answer() -> None:
    """拿了别人家的吃的：转给主播一句话（主人名留着、坐标去掉）和主人来问时怎么接。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    detail = {"whose": "player", "owner": "Steve", "at": {"x": 12, "y": 64, "z": -8}, "items": []}
    event = _event(6, "others_food_taken", "饿到饱食度 3，从 Steve 家的箱子（12, 64, -8）拿了 2 个面包")
    event["others_food_taken"] = detail
    client.pages.append(_page([event], cursor=6))

    await collector.drain_once()

    [(name, payload)] = bus.events
    assert name == CoreEvents.GAME_BODY_OTHERS_FOOD_TAKEN and payload.source_event_type == "others_food_taken"
    assert payload.summary.startswith("饿到饱食度 3，从 Steve 家的箱子拿了 2 个面包")
    assert "Steve 来问，就大方认下是我拿的" in payload.summary and payload.resolved is True


async def test_stream_change_resets_cursor_without_forwarding_history() -> None:
    """换了世界或 Mod 重启：事件流换新编号，只重新建立游标，旧流和新流的积压都不转发。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page([_event(1, "temporary_task_started", "被威胁")], cursor=1, stream_id="stream-B", status="stream_changed")
    )

    await collector.drain_once()

    assert bus.events == []
    assert collector.stream_position == ("stream-B", 1)


async def test_read_failure_keeps_cursor_and_surfaces_to_the_loop() -> None:
    """读取失败：游标不动（那一段事件不能因此永久丢失），异常上抛给采集循环处理重连。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    await _advance_cursor(collector, client, 5)
    client.read_error = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await collector.drain_once()

    assert collector.stream_position == ("stream-A", 5)
    assert bus.events == []


async def test_mod_without_events_tool_is_not_ready(monkeypatch: pytest.MonkeyPatch, loguru_capture: Any) -> None:
    """连上的不是 MaiCraft v1（没有 events 工具）：不当成就绪，如实说明原因。"""

    class _OldModClient(_FakeClient):
        tool_names = ("perceive", "execute")

    fake_client_factory()
    collector = MaicraftAttentionCollector(  # type: ignore[arg-type]
        config={}, event_bus=_FakeEventBus(), client_factory=_OldModClient
    )

    assert await collector._ensure_ready() is False
    assert any("events" in record["message"] for record in _unavailable_warnings(loguru_capture))


async def test_collect_loop_survives_unavailable_game(monkeypatch: pytest.MonkeyPatch) -> None:
    """游戏没起来时：启动不失败、循环不终止，连接就绪后照常转发。"""

    class _OfflineClient(_FakeClient):
        async def connect(self) -> bool:
            return False

    # 工厂读闭包格子：游戏上线后换客户端类，循环自愈（不再 monkeypatch 模块属性）
    holder: Dict[str, Any] = {"client_cls": _OfflineClient}
    bus = _FakeEventBus()
    collector = MaicraftAttentionCollector(  # type: ignore[arg-type]
        config={"retry_interval_ms": 200, "wait_ms": 1000},
        event_bus=bus,
        client_factory=lambda name, config: holder["client_cls"](name, config),
    )
    await collector.start()
    assert collector.state == CollectorState.RUNNING
    await asyncio.sleep(0.05)
    assert bus.events == []

    # 游戏上线后（换成可用客户端）循环自愈：轮询到重试连接建立的确定性信号
    holder["client_cls"] = _FakeClient
    await wait_until(lambda: bool(_FakeClient.instances), what="采集循环重试建立连接", timeout_s=3.0)
    assert _FakeClient.instances, "应重试建立连接"
    await collector.stop()
    assert collector.state == CollectorState.STOPPED


# 常驻重试：不刷屏、不硬撞


def _unavailable_warnings(cap: Any) -> List[Dict[str, Any]]:
    return [r for r in cap.records if r["level"] == "WARNING" and "事件流不可用" in r["message"]]


async def test_unavailable_reported_once_per_reason(loguru_capture: Any) -> None:
    """同因不可用只 warning 一次；理由变化、或接上之后再次失败，才重新报。"""
    collector = MaicraftAttentionCollector(  # type: ignore[arg-type]
        config={}, event_bus=_FakeEventBus(), client_factory=fake_client_factory()
    )
    cap = loguru_capture  # fixture 已进入捕获，不要再 with（会重复计数）

    collector._report_unavailable("连接失败（RuntimeError: boom）")
    collector._report_unavailable("连接失败（RuntimeError: boom）")
    assert len(_unavailable_warnings(cap)) == 1, "Mod 没开是常态，不该按最短间隔重复 warning"

    collector._report_unavailable("连接成功但 Mod 未暴露任何工具")
    assert len(_unavailable_warnings(cap)) == 2, "失败理由变了要重新报"

    assert await collector._ensure_ready() is True
    collector._report_unavailable("连接失败（RuntimeError: boom）")
    assert len(_unavailable_warnings(cap)) == 3, "接上过之后再断属新事故"

    await collector._close_client(collector._client)


class _NeverReadyClient:
    """工具清单恒空的替身客户端：就绪门按"拿到 0 个工具"走真实路径判未就绪。"""

    def __init__(self, name: str, config: Any) -> None:
        self.name = name

    async def connect(self) -> bool:
        return True

    async def close(self) -> None:
        pass

    async def list_tools(self) -> List[Any]:
        return []

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:  # pragma: no cover - 不会被调到
        raise AssertionError("未就绪采集器不该发起工具调用")


async def test_connect_failure_backs_off_up_to_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """连不上时按 2 倍退避重试、60 秒封顶（不按最短间隔硬撞）。"""
    collector = MaicraftAttentionCollector(  # type: ignore[arg-type]
        config={"retry_interval_ms": 1000},
        event_bus=_FakeEventBus(),
        client_factory=lambda name, config: _NeverReadyClient(name, config),
    )
    slept: List[float] = []

    async def _fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) >= 8:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        async for _ in collector.collect():
            pass

    assert slept == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]


async def test_player_body_language_reaches_the_streamer_as_play_not_as_an_attack() -> None:
    """别的玩家冲角色蹲起、拍一下：单独成一种叙事转给主播，动作照说、方位去掉，口径是俏皮接、不提血量。"""
    assert classify("player_body_language") == "player_body_language"
    assert classify("hurt") == "attacked", "真挨打照旧归 attacked"
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(
                    6,
                    "player_body_language",
                    "玩家 Alex（e4）看着你蹲起 4 下，拿出铁剑，对着你挥了 2 下；他在你前方 3 格",
                ),
                _event(7, "player_body_language", "玩家 Steve（e2）拍了你一下：空手，没伤到；他在你身后 1 格"),
            ],
            cursor=7,
        )
    )

    await collector.drain_once()

    [(first_name, first), (second_name, second)] = bus.events
    assert first_name == second_name == CoreEvents.GAME_BODY_PLAYER_BODY_LANGUAGE
    assert first.kind == "player_body_language" and first.source_event_type == "player_body_language"
    assert first.summary.startswith("玩家 Alex 看着我蹲起 4 下，拿出铁剑，对着我挥了 2 下。")
    assert "不提血量" in first.summary and first.resolved is True
    assert second.summary.startswith("玩家 Steve 拍了我一下：空手，没伤到。")


async def test_player_block_use_tells_who_touched_the_machine_as_curiosity() -> None:
    """别的玩家用了一下机器与机关：单独成一种叙事转给主播，操作与次数照说、方位与观察编号去掉，口径是好奇玩法、不当威胁讲。"""
    assert classify("player_block_use") == "player_block_use"
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    normal = _event(6, "player_block_use", "玩家 Alex（e4）拿着铁剑，使用了拉杆（你前方 2 格），连着 4 下")
    normal["player_block_use"] = {
        "name": "Alex",
        "uuid": "uuid-alex",
        "id": "e4",
        "block": "minecraft:lever",
        "at": {"x": 3, "y": 64, "z": -7, "dimension": "minecraft:overworld"},
        "count": 4,
        "held": "铁剑",
    }
    # 一分钟溢出的合并条只有总次数，方块、坐标与手持物都缺着
    overflow = _event(7, "player_block_use", "玩家 Alex 这一分钟又对机器操作了 12 次")
    overflow["player_block_use"] = {
        "name": "Alex",
        "uuid": "uuid-alex",
        "id": None,
        "block": None,
        "at": None,
        "count": 12,
        "held": None,
    }
    client.pages.append(_page([normal, overflow], cursor=7))

    await collector.drain_once()

    # 各转一条叙事，不带玩家互动（他没冲角色来，不算找过她）
    assert [name for name, _ in bus.events] == [
        CoreEvents.GAME_BODY_PLAYER_BLOCK_USE,
        CoreEvents.GAME_BODY_PLAYER_BLOCK_USE,
    ]
    [(_, first), (_, second)] = bus.events
    assert first.kind == "player_block_use" and first.source_event_type == "player_block_use"
    assert first.summary.startswith("玩家 Alex 拿着铁剑，使用了拉杆，连着 4 下。")
    assert "不是打我" in first.summary and first.resolved is True
    assert "格" not in first.summary.split("。", 1)[0], "方位距离不进主播的话"
    assert (first.player_uuid, first.player_name) == ("uuid-alex", "Alex")
    assert first.details["player_block_use"]["block"] == "minecraft:lever"
    # 溢出合并条的总次数照说：白话化会把带数字的分句整句去掉，机器操作不走那套
    assert second.summary.startswith("玩家 Alex 这一分钟又对机器操作了 12 次。")
    assert (second.player_uuid, second.player_name) == ("uuid-alex", "Alex")


async def test_follow_status_passes_the_followed_player_through() -> None:
    """跟随状况跟的是玩家时带着他：原样透传进身体事件，叙事那句不变，也不记玩家互动。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    followed = _event(6, "follow_status", "跟丢了在找：他过了门")
    followed["player"] = {"name": "Steve", "uuid": "uuid-steve"}
    client.pages.append(_page([followed, _event(7, "follow_status", "跟着的羊走远了")], cursor=7))

    await collector.drain_once()

    [(name, steve), (_, sheep)] = bus.events
    assert name == CoreEvents.GAME_BODY_FOLLOW_STATUS
    assert (steve.player_uuid, steve.player_name) == ("uuid-steve", "Steve")
    assert steve.summary == "跟着人走时：跟丢了在找，他过了门"
    assert (sheep.player_uuid, sheep.player_name) == ("", ""), "跟的不是玩家时不挂"


async def test_body_language_with_a_player_uuid_also_records_the_interaction() -> None:
    """带玩家 UUID 的肢体动作：叙事照发，后面再发打招呼与送东西两条玩家互动（只写入存储）。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    event = _event(
        6, "player_body_language", "玩家 Alex（e4）朝你扔了 3 个面包（e9），落在你左侧 1 格；他在你左前方 2 格"
    )
    event["player"] = {"name": "Alex", "uuid": "uuid-alex", "id": "e4"}
    client.pages.append(_page([event], cursor=6))

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [
        CoreEvents.GAME_BODY_PLAYER_BODY_LANGUAGE,
        CoreEvents.GAME_PLAYER_INTERACTED,
        CoreEvents.GAME_PLAYER_INTERACTED,
    ]
    # 叙事那条也带上是谁：主播据此推这位玩家的卡
    assert (bus.events[0][1].player_uuid, bus.events[0][1].player_name) == ("uuid-alex", "Alex")
    greet, gift = bus.events[1][1], bus.events[2][1]
    assert (greet.kind, greet.player_uuid, greet.actions) == ("greet", "uuid-alex", ["扔东西"])
    assert (gift.kind, gift.fact) == ("gift", {"said": "朝我扔了 3 个面包"})


async def test_rare_sighting_forwards_boss_and_rare_ore_without_numbers() -> None:
    """眼前撞见 Boss 或露出天然稀有矿脉：转成 game.body.rare_sighted，去格数与观察编号，带细类供分桶冷却。"""
    assert classify("rare_sighting") == "rare_sighted"
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    boss_event = _event(6, "rare_sighting", "眼前看见了监守者（e3）（前方 12 格）")
    boss_event["rare_sighting"] = {
        "category": "boss",
        "target_id": "minecraft:warden",
        "name": "监守者",
        "seen_id": "e3",
        "count": 1,
        "at": {"x": 10, "y": -50, "z": 22, "dimension": "minecraft:overworld"},
    }
    ore_vein = _event(7, "rare_sighting", "眼前看见了深层钻石矿石 4 块（左前方 6 格）")
    ore_vein["rare_sighting"] = {
        "category": "rare_ore",
        "target_id": "minecraft:deepslate_diamond_ore",
        "name": "深层钻石矿石",
        "count": 4,
        "at": {"x": 4, "y": -54, "z": 16, "dimension": "minecraft:overworld"},
    }
    single_ore = _event(8, "rare_sighting", "眼前看见了远古残骸（脚边）")
    single_ore["rare_sighting"] = {
        "category": "rare_ore",
        "target_id": "minecraft:ancient_debris",
        "name": "远古残骸",
        "count": 1,
        "at": {"x": 1, "y": 15, "z": 1, "dimension": "minecraft:the_nether"},
    }
    client.pages.append(_page([boss_event, ore_vein, single_ore], cursor=8))

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [
        CoreEvents.GAME_BODY_RARE_SIGHTED,
        CoreEvents.GAME_BODY_RARE_SIGHTED,
        CoreEvents.GAME_BODY_RARE_SIGHTED,
    ]
    boss, vein, debris = [payload for _, payload in bus.events]
    assert boss.sighting_kind == "boss" and boss.summary == "眼前撞见了监守者（在前方）"
    assert vein.sighting_kind == "rare_ore" and vein.summary == "眼前露出了深层钻石矿石好几块（在左前方）"
    assert debris.sighting_kind == "rare_ore" and debris.summary == "眼前露出了远古残骸（就在脚边）"
    for item in (boss, vein, debris):
        assert "e3" not in item.summary and not any(ch.isdigit() for ch in item.summary)


async def test_rare_loot_marks_notable_milestone_while_step_finished_stays_routine() -> None:
    """开箱发现稀罕战利品标 notable=True 供即时反应惊呼；常规步进完成保持 notable=False 只留背景。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    loot = _event(6, "rare_loot_found", "打开战利品箱（-311, 59, 73）开出了附魔金苹果 ×1，已经拿走", goal_id=12)
    step = _event(7, "step_finished", "采集完成：8 个圆石进了背包", goal_id=12)
    client.pages.append(_page([loot, step], cursor=7))

    await collector.drain_once()

    assert [name for name, _ in bus.events] == [CoreEvents.GAME_MILESTONE, CoreEvents.GAME_MILESTONE]
    loot_payload, step_payload = bus.events[0][1], bus.events[1][1]
    assert loot_payload.notable is True
    assert step_payload.notable is False


async def test_suicide_marks_death_intentional_and_unseen_hurt_hides_attacker() -> None:
    """寻死回家的死讯标 intentional=True；未见凶手的暗箭挨打保留媒介白话且不带攻击者身份。"""
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector)
    client.pages.append(
        _page(
            [
                _event(6, "started", "开始：maicraft:suicide（回家）", goal_id=9),
                _event(7, "character_died", "Alex被杀死了"),
                _event(8, "finished", "目标完成", goal_id=9),
                _event(9, "character_died", "Alex被监守者杀死了"),
                _event(10, "hurt", "不知从哪射来箭打中 2 下，掉了 4 点血，还剩 16 点"),
            ],
            cursor=10,
        )
    )

    await collector.drain_once()

    chosen, accident, unseen_arrow = [payload for _, payload in bus.events]
    assert chosen.kind == "died" and chosen.intentional is True
    assert accident.kind == "died" and accident.intentional is False
    assert unseen_arrow.kind == "attacked" and unseen_arrow.attacker == ""
    assert unseen_arrow.summary == "不知从哪射来箭打中好几下"


async def test_items_tossed_forwards_delivery_event_with_save_and_details() -> None:
    """朝玩家扔出物品：转成 game.body.items_tossed，携带存档信息、对方身份与结构化 details，不虚构对方已拾取。"""
    assert classify("items_tossed") == "items_tossed"
    bus = _FakeEventBus()
    now_tick = 1_795_000_123_000
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector, clock=lambda: now_tick)
    event = _event(6, "items_tossed", "朝 PlayerA（e4）扔出了 3 个 minecraft:diamond（12, 64, -8）")
    event["items_tossed"] = {
        "to": "PlayerA",
        "to_uuid": "uuid-player-a",
        "at": {"x": 12, "y": 64, "z": -8, "dimension": "minecraft:overworld"},
        "items": [{"id": "minecraft:diamond", "count": 3}],
    }
    page = _page([event], cursor=6)
    page["world"] = {"id": "save-a", "name": "联机二周目", "source": "world_id_file"}
    client.pages.append(page)

    await collector.drain_once()

    [(name, payload)] = bus.events
    assert name == CoreEvents.GAME_BODY_ITEMS_TOSSED
    assert payload.kind == "items_tossed"
    assert payload.source_event_type == "items_tossed"
    assert payload.resolved is True
    assert payload.occurred_at_ms == now_tick
    assert payload.save_id == "save-a"
    assert payload.save_name == "联机二周目"
    assert (payload.player_uuid, payload.player_name) == ("uuid-player-a", "PlayerA")
    assert payload.summary == "朝 PlayerA 扔出了 3 个 minecraft:diamond"
    assert "捡起" not in payload.summary and "收下" not in payload.summary
    assert payload.details == {"items_tossed": event["items_tossed"]}


async def test_items_tossed_falls_back_to_structured_fields_when_message_is_blank() -> None:
    """items_tossed 缺少 message 时由结构化 items_tossed 拼出客观交付句。"""
    bus = _FakeEventBus()
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector, clock=lambda: 1_795_000_200_000)
    event = _event(6, "items_tossed", "")
    event["items_tossed"] = {
        "to": "PlayerB",
        "to_uuid": "uuid-player-b",
        "items": [{"id": "minecraft:iron_ingot", "count": 5}],
    }
    client.pages.append(_page([event], cursor=6))

    await collector.drain_once()

    [(name, payload)] = bus.events
    assert name == CoreEvents.GAME_BODY_ITEMS_TOSSED
    assert payload.summary == "朝 PlayerB 扔出了 5 个 minecraft:iron_ingot"
    assert payload.player_uuid == "uuid-player-b"


async def test_others_things_stored_forwards_save_and_action_details() -> None:
    """往他人容器存物时，others_things_touched 携带 save_id/save_name 与 action='stored' 供存储记录写 item_delivery。"""
    bus = _FakeEventBus()
    collector, client, bus = await make_primed_collector(MaicraftAttentionCollector, clock=lambda: 1_795_000_300_000)
    detail = {
        "action": "stored",
        "owner": "PlayerA",
        "owner_uuid": "uuid-player-a",
        "block": "minecraft:barrel",
        "at": {"x": 10, "y": 64, "z": 5},
        "items": [{"item": "minecraft:diamond", "count": 2}],
    }
    event = _event(6, "others_things_touched", "往 PlayerA 放的木桶（10, 64, 5）存进了 2 个 minecraft:diamond")
    event["others_things"] = detail
    page = _page([event], cursor=6)
    page["world"] = {"id": "save-a", "name": "联机二周目", "source": "world_id_file"}
    client.pages.append(page)

    await collector.drain_once()

    [(name, payload)] = bus.events
    assert name == CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED
    assert payload.save_id == "save-a"
    assert payload.save_name == "联机二周目"
    assert payload.details["action"] == "stored"
    assert payload.details["others_things"]["owner_uuid"] == "uuid-player-a"
    assert payload.summary == "往 PlayerA 放的木桶存进了 2 个 minecraft:diamond"
