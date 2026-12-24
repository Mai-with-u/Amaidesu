"""
MaicraftAttentionCollector —— AI 玩家身体事件采集器

上游是 MaiCraft v1 的事件流（``events`` 默认的 ``self``：角色身上发生的事）：挨了一阵打、换了维度、生存需求插进来的
临时任务（自卫、夜里封顶自保、退离边沿）开始与结束、角色自己处理不了的需求、角色死亡，都写在这条流上。本采集器**常驻**带着游标长轮询，
把其中的身体遭遇转成 ``game.body.*`` 事件（别的玩家冲角色做的肢体动作单独成一种，不当挨打讲）；
步进完成（主播可讲的进展）转成 ``game.milestone``；
目标运行的处境变化归游戏 Agent 的任务通道，不转。
连接、长轮询与游标都在 :class:`MaicraftEventsCollector`，这里只管分类与转发。

为什么是独立的流而不是让游戏 Agent 兼职转发：
- 它是**持续流**（无目标、无起止、生命周期挂装配期）——按三问判据归采集器；
- 游戏 Agent 只在**干活时**需要身体事实（用来调整任务），主播侧**一直**需要
  叙事素材；把后者绑在前者的忙碌状态与重建上，等于让主播的叙事随时断档。

连接与游标自带一份（不共用游戏 Agent 的 MCP 连接）：事件流按读者各自的游标读，
两边互不影响；Mod 侧支持多会话并行。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from src.agents.minecraft.attention_matrix import (
    KIND_TO_EVENT,
    RESOLVED_KINDS,
    classify,
    is_dangerous_reflex,
    items_tossed_line,
    rare_sighting_line,
    summarize,
    without_coordinates,
)
from src.agents.minecraft.chosen_death import CHOSEN_DEATH_LINE, SuicideWatch, is_chosen_death
from src.agents.minecraft.events_collector import MaicraftEventsCollector
from src.agents.minecraft.others_food import OTHERS_FOOD_TAKEN, food_taken_of, spoken_line
from src.agents.minecraft.others_things import (
    OTHERS_THINGS_TOUCHED,
    others_things_of,
)
from src.agents.minecraft.others_things import (
    spoken_line as others_things_line,
)
from src.agents.minecraft.player_block_use import PLAYER_BLOCK_USE
from src.agents.minecraft.player_block_use import block_use_of
from src.agents.minecraft.player_block_use import spoken_line as block_use_line
from src.agents.minecraft.player_body_language import PLAYER_BODY_LANGUAGE
from src.agents.minecraft.player_body_language import spoken_line as body_language_line
from src.agents.minecraft.player_interactions import body_language_interactions, player_of
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game import GamePayload
from src.modules.utils.time_utils import now_ms


class MaicraftAttentionCollector(MaicraftEventsCollector):
    """AI 玩家身体事件采集器（常驻长轮询 MaiCraft 的任务事件流）。"""

    name = "maicraft_attention"
    description = (
        "常驻读 MaiCraft 的任务事件流，把挨打、换维度、身体先处理的急事、处理不了的需求与角色死亡"
        "转成 game.body.* 事件；步进完成的进展转成 game.milestone"
    )
    stream_label = "任务事件流"

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        event_bus: Optional[EventBus] = None,
        client_factory: Optional[Callable[..., Any]] = None,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        super().__init__(config=config, event_bus=event_bus, client_factory=client_factory)
        self._clock = clock
        # 正在跑的寻死目标：死讯落在它跑的时候，就是自己选的死（回家），不当出事讲
        self._suicides = SuicideWatch(clock)

    async def _teardown(self) -> None:
        await super()._teardown()
        self._suicides.clear()

    async def _forward(self, event: Dict[str, Any]) -> bool:
        """一条上游事件 → 一条叙事化 ``game.body.*`` 事件（步进完成转 ``game.milestone``）；其余处境变化返回 False。"""
        source_type = str(event.get("kind") or "")
        # 目标的开始与结束不进叙事，但要先看一眼：寻死开始了就记下，死讯来时才认得出是不是自己要死的
        self._suicides.observe(event)
        if source_type == OTHERS_FOOD_TAKEN:
            return await self._forward_food_taken(event)
        if source_type == OTHERS_THINGS_TOUCHED:
            return await self._forward_others_things(event)
        if source_type == PLAYER_BODY_LANGUAGE:
            return await self._forward_body_language(event)
        if source_type == PLAYER_BLOCK_USE:
            return await self._forward_player_block_use(event)
        if source_type == "rare_sighting":
            return await self._forward_rare_sighting(event)
        if source_type == "items_tossed":
            return await self._forward_items_tossed(event)
        kind = classify(source_type)
        if kind is None:
            return False
        if kind == "milestone":
            # 步进完成与开箱发现稀罕宝物都是主播可讲的进展：去坐标/观察编号后直接讲；
            # 其中开出稀罕战利品标为高光里程碑，供即时反应当场出声，常规步骤完成只留作背景。
            message = str(event.get("message") or "")
            world = self._page_world
            payload = GamePayload(
                game="minecraft",
                event_type="milestone",
                message=without_coordinates(message),
                save_id=world.id if world is not None else "",
                save_name=world.name if world is not None else "",
                notable=source_type == "rare_loot_found",
            )
            await self.emit_event(KIND_TO_EVENT[kind], payload, source=self.name)
            self.logger.info(f"[进展事件] {payload.message}（{source_type}）")
            return True
        summary = summarize(kind, source_type, str(event.get("message") or ""))
        # Mod 执行寻死命令时的死亡原文自带"寻死"标识；sequence 包着的寻死可能没有可盯的独立寻死目标事件，
        # 白话摘要里认出这个标识同样按自己选的死讲——判定统一走 is_chosen_death
        intentional = kind == "died" and is_chosen_death(message=summary, watch_chosen=self._suicides.chosen())
        if intentional:
            # 寻死跑着的时候死的：开着死亡不掉落回重生点，是回家的办法，主播轻松带过，不当事故讲、不当伤心事记
            reason = self._suicides.chosen_reason()
            summary = f"{CHOSEN_DEATH_LINE}（寻死前写明的原因：{reason}）" if reason else CHOSEN_DEATH_LINE
        # 事件上挂着玩家就原样带上（跟随状况跟的是玩家时有）：只透传，主播不据此推卡、说的话不变
        player_uuid, player_name = player_of(event)
        # Mod 在 hurt 事件上直接铺的攻击者字段原样透传（attacker 是攻击者实体类型 ID，如 minecraft:zombie）；
        # 没攻击者的伤（摔落、溺水）与没看见凶手的伤为空串
        attacker = str(event.get("attacker") or "")
        payload = BodyEventPayload(
            game="minecraft",
            kind=kind,
            summary=summary,
            source_event_type=source_type,
            resolved=kind in RESOLVED_KINDS,
            reflex_in_danger=kind == "reflex_started" and is_dangerous_reflex(str(event.get("message") or "")),
            attacker=attacker,
            player_uuid=player_uuid,
            player_name=player_name,
            intentional=intentional,
        )
        await self.emit_event(KIND_TO_EVENT[kind], payload, source=self.name)
        # 与日志同处落一条：事件流给程序看，日志给人复盘看。
        self.logger.info(f"[身体事件] {payload.summary}（{payload.source_event_type}）")
        return True

    async def _forward_rare_sighting(self, event: Dict[str, Any]) -> bool:
        """角色在眼前视野里亲眼撞见 Boss 或天然稀有矿脉：转成 ``game.body.rare_sighted`` 唤醒即时反应与规划器。"""
        summary, sighting_kind = rare_sighting_line(event)
        payload = BodyEventPayload(
            game="minecraft",
            kind="rare_sighted",
            summary=summary,
            source_event_type="rare_sighting",
            resolved=False,
            sighting_kind=sighting_kind,
        )
        await self.emit_event(KIND_TO_EVENT["rare_sighted"], payload, source=self.name)
        self.logger.info(f"[身体事件] {payload.summary}（rare_sighting:{sighting_kind}）")
        return True

    async def _forward_food_taken(self, event: Dict[str, Any]) -> bool:
        """拿了别人家的吃的：连同回应口径转给主播（主人来问时由主播在游戏聊天里认下）。

        一句话由归属与 Mod 原话拼出，保留主人名和区域名（对号要用），去掉坐标。
        """
        payload = BodyEventPayload(
            game="minecraft",
            kind="others_food_taken",
            summary=spoken_line(food_taken_of(event, self._clock())),
            source_event_type=OTHERS_FOOD_TAKEN,
            resolved=True,
        )
        await self.emit_event(KIND_TO_EVENT["others_food_taken"], payload, source=self.name)
        self.logger.info(f"[身体事件] {payload.summary}（{OTHERS_FOOD_TAKEN}）")
        return True

    async def _forward_others_things(self, event: Dict[str, Any]) -> bool:
        """动了别人放的容器或方块：把拿/存/拆/改的事实与俏皮认账口径转给主播，并挂放置者身份与结构化明细。"""
        entry = others_things_of(event, self._clock())
        owner_name = "" if entry.owner == "一位不在线的玩家" else entry.owner
        world = self._page_world
        # 往他人容器存物时，存储记录据此落库 game_events(item_delivery)，供场内承诺核验与下播校对
        raw_detail = event.get("others_things")
        details: Dict[str, Any] = {"action": entry.action}
        if isinstance(raw_detail, dict):
            details["others_things"] = dict(raw_detail)
        payload = BodyEventPayload(
            game="minecraft",
            kind="others_things_touched",
            summary=others_things_line(entry),
            source_event_type=OTHERS_THINGS_TOUCHED,
            resolved=True,
            occurred_at_ms=entry.at_ms,
            player_uuid=entry.owner_uuid,
            player_name=owner_name,
            save_id=world.id if world is not None else "",
            save_name=world.name if world is not None else "",
            details=details,
        )
        await self.emit_event(KIND_TO_EVENT["others_things_touched"], payload, source=self.name)
        self.logger.info(f"[身体事件] {payload.summary}（{OTHERS_THINGS_TOUCHED}）")
        return True

    async def _forward_items_tossed(self, event: Dict[str, Any]) -> bool:
        """朝玩家确认扔出物品后，转发 ``game.body.items_tossed`` 供存储记录落库物品交付凭证。"""
        summary, facts = items_tossed_line(event)
        fallback_uuid, fallback_name = player_of(event)
        player_uuid = str(facts.get("to_uuid") or "").strip() or fallback_uuid
        player_name = str(facts.get("to") or "").strip() or fallback_name
        raw_occurred = event.get("occurred_at_ms")
        occurred_at_ms = (
            raw_occurred
            if isinstance(raw_occurred, int) and not isinstance(raw_occurred, bool) and raw_occurred > 0
            else self._clock()
        )
        world = self._page_world
        payload = BodyEventPayload(
            game="minecraft",
            kind="items_tossed",
            summary=summary,
            source_event_type="items_tossed",
            resolved=True,
            occurred_at_ms=occurred_at_ms,
            player_uuid=player_uuid,
            player_name=player_name,
            save_id=world.id if world is not None else "",
            save_name=world.name if world is not None else "",
            details={"items_tossed": facts},
        )
        await self.emit_event(KIND_TO_EVENT["items_tossed"], payload, source=self.name)
        self.logger.info(f"[身体事件] {payload.summary}（items_tossed）")
        return True

    async def _forward_body_language(self, event: Dict[str, Any]) -> bool:
        """别的玩家冲角色做了肢体动作：转给主播一句能顺口接的话，连同"这是在跟我玩、俏皮接、不提血量"的口径。

        不走 :func:`summarize`：那套白话化会把带数字的分句整句去掉，"朝你扔了 3 个面包"会整句没了；
        这里只去观察编号和方位距离，动作和送的东西照说。被拍一下也在这里，不当挨打讲。
        """
        # 叙事种类和 Mod 的事件种类同名
        player_uuid, player_name = player_of(event)
        payload = BodyEventPayload(
            game="minecraft",
            kind=PLAYER_BODY_LANGUAGE,
            summary=body_language_line(str(event.get("message") or "")),
            source_event_type=PLAYER_BODY_LANGUAGE,
            resolved=PLAYER_BODY_LANGUAGE in RESOLVED_KINDS,
            # 是谁冲她做的动作：主播据此推这位玩家的卡（"这位是谁、和你有过什么"），说什么由她自己定
            player_uuid=player_uuid,
            player_name=player_name,
        )
        await self.emit_event(KIND_TO_EVENT[PLAYER_BODY_LANGUAGE], payload, source=self.name)
        self.logger.info(f"[身体事件] {payload.summary}（{PLAYER_BODY_LANGUAGE}）")
        # 叙事发完再按事件上的玩家 UUID 记一笔互动（打招呼，扔给她东西的另记送东西）：只给存储登记，
        # 主播不订阅，她当场说什么不变；没带 UUID 的认不出是谁，不记
        world = self._page_world
        for interaction in body_language_interactions(
            event,
            save_id=world.id if world is not None else "",
            save_name=world.name if world is not None else "",
            # 这台服务器验不验正版账号：存储记在"在哪个存档见过他"上
            online_mode=world.online_mode if world is not None else "unknown",
        ):
            await self.emit_event(CoreEvents.GAME_PLAYER_INTERACTED, interaction, source=self.name)
        return True

    async def _forward_player_block_use(self, event: Dict[str, Any]) -> bool:
        """别的玩家用了一下机器与机关：转给主播一句"有人动了机器"，带操作者身份；是好奇的正常玩法，不当威胁讲。

        不走 :func:`summarize`：那套白话化会把带数字的分句整句去掉，"连着 4 下"和一分钟溢出合并条
        的总次数都会没了；这里只去观察编号与方位距离，操作与次数照说。结构化事实（谁、对哪格方块、
        连着几下、手持什么）挂 details 供观察面核对；操作者的 UUID 只随事件透传——他没冲角色来，
        不算找过她，不记玩家互动（与跟随状况的透传同一口径）。
        """
        facts = block_use_of(event)
        world = self._page_world
        payload = BodyEventPayload(
            game="minecraft",
            kind=PLAYER_BLOCK_USE,
            summary=block_use_line(str(event.get("message") or "")),
            source_event_type=PLAYER_BLOCK_USE,
            resolved=PLAYER_BLOCK_USE in RESOLVED_KINDS,
            player_uuid=str(facts.get("uuid") or "").strip(),
            player_name=str(facts.get("name") or "").strip(),
            save_id=world.id if world is not None else "",
            save_name=world.name if world is not None else "",
            details={"player_block_use": facts},
        )
        await self.emit_event(KIND_TO_EVENT[PLAYER_BLOCK_USE], payload, source=self.name)
        self.logger.info(f"[身体事件] {payload.summary}（{PLAYER_BLOCK_USE}）")
        return True


__all__ = ["MaicraftAttentionCollector"]
