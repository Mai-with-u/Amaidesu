"""游戏批次自然终止的两套终止语义：委派态与主控态。

终止语义在 docs/architecture/minecraft-agent.md 里本来就是两张表，历史上的两套逻辑
分叉在 agent_react.py 的函数内 if 里，这里提成两个策略对象，批次循环按当前模式选择：

- 委派态（DelegationBatchTermination）：收口先看记录事实——活全做完没交付的自动了结；
  有目标在跑/炉子在烧/计时器等待就静默让出；仍有待办或待答目标先提醒推进、再不动就挂起
  上报；在做委派却没调交付就停，先提醒一次交付，第二次才记"停了没交付"。
- 主控态（LeadBatchTermination）：绝不发 undelivered，防空转死循环烧 LLM——只有
  静默让出、提醒自主推进、连续空轮达上限后挂起等外部事件三种去路；计数只认"既没调
  工具也没有对外发言"的轮，上次空轮计数后有过发言（直播间口播回执或游戏公屏发言）
  就不算空转，静默让出不催不挂。

两套语义都以宿主 Agent（MinecraftAgent）为操作面：策略本身无状态，宿主经参数传入，
当前任务态经宿主上的 ``TaskRunState`` 属性读写。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Protocol

from src.agents.minecraft.context import json_text

if TYPE_CHECKING:
    from src.agents.minecraft.agent import MinecraftAgent

# 模型没交付就停下时代发给主播的那句：只说停了、没交付，做没做完不替它下结论
UNDELIVERED_REPORT_MESSAGE = "游戏那边停了，没交付结果，做没做完不确定"
# 在做委派却没调交付就停下时先给模型的一次提醒：做完了交付、没做成报卡住，第二次还不交付才记停了没交付
DELIVERY_REMINDER = "[还没交付] 做完了就用 minecraft_report 交付（delivery），没做成就报卡住（escalation）。"
# 卡住时问主播的问题还没人答、被计时或决策叫醒接着做的这一批，停下前的提醒：还在等那个回答就直接停，不必重报
DELIVERY_REMINDER_WHILE_WAITING = (
    "[还没交付] 做完了就用 minecraft_report 交付（delivery）；遇到新的卡点就报卡住（escalation），换成新的问题；"
    "还卡在原来那个问题上、等主播回答，就直接停下。"
)
# 委派自动了结的成功目标状态：批内目标回执全是 done 才算整单做成；
# 其余非 cancelled 的终态（failed / partial / gone）都算没做成
_AUTO_FINISH_DONE_STATUS = "done"


class BatchTermination(Protocol):
    """批次自然终止语义的公共接口：模型这一轮没调用工具时的收尾。"""

    async def end_without_tool_calls(
        self,
        host: "MinecraftAgent",
        messages: List[Dict[str, Any]],
        content: str,
        steps: int,
        reminded: bool,
    ) -> bool:
        """收尾本回合。返回 True 表示给过提醒、可以带着提醒继续推进；False 表示本批结束。"""
        ...


class LeadBatchTermination:
    """主控态终止语义：绝不发 undelivered，防空转死循环烧 LLM。

    ``content`` 与 ``reminded`` 是委派态收口关心的入参，主控态不使用（统一签名便于
    批次循环无差别分派）。
    """

    async def end_without_tool_calls(
        self,
        host: "MinecraftAgent",
        messages: List[Dict[str, Any]],
        content: str,
        steps: int,
        reminded: bool,
    ) -> bool:
        """游戏主控态下模型未调用工具时的收尾逻辑。

        决策顺序：
        1. 有在跑目标 / 图纸生成中 / 烧炉等待 / 未到点活跃计时器（且无待回答或暂停目标）->
           静默让出等待对应事件唤醒（空转计数清零）。
        2. 有待回答/暂停目标或未完成待办 -> 上次空轮计数后有对外发言（口播回执或游戏公屏）
           则本轮不算空转，计数清零并静默让出；否则低于防空转上限时提醒继续自主推进，
           达上限则挂起等外部事件。
        3. 确实无未完成待办且无在跑目标 -> 进入有界短休眠/挂起等外部事件（游戏公屏/身体事件/观众建议）；
           连续空轮达上限后停止定时自醒，严格零空转。
        """
        pending = host._goals.tracked_ids()
        cooking = host._furnace_waits.waiting()
        active_timers = host._wait_progress.active_timers()
        actionable = host._goal_records.actionable_goal_ids()
        if pending:
            await host._stand_for_goals(pending)
            host._lead_empty_turns = 0
            host._logger.info(f"主控批次自然终止（{steps} 步），{len(pending)} 个后台目标在跑，静默让出")
            return False
        if host._drawing_builder.in_progress() or host._drawing_builder.has_unconsumed_notice():
            host._lead_empty_turns = 0
            host._logger.info(f"主控批次自然终止（{steps} 步），图纸生成中，静默让出等通知")
            return False
        if cooking:
            host._lead_empty_turns = 0
            host._logger.info(f"主控批次自然终止（{steps} 步），{len(cooking)} 台炉子在烧、到点会叫醒，静默让出")
            return False
        if active_timers and not actionable:
            # 角色主动挂了未到期的 maicraft:timer 且本轮明确选择不调工具等待：
            # 纳入合法等待态，清零空转计数与短休眠唤醒，等 [计时] 到点通知自然唤醒，不触发 [自主推进] 误催
            host._lead_empty_turns = 0
            host._lead_idle_waiting = False
            host._lead_idle_wakeup_at = None
            next_rem_s = active_timers[0].remaining_seconds(host._clock())
            host._logger.info(
                f"主控批次自然终止（{steps} 步），{len(active_timers)} 个活跃计时器等待中"
                f"（最近约 {next_rem_s:.0f}s 后到点），静默让出"
            )
            return False

        if actionable or host._unfinished_todos():
            if host._last_speech_at_ms > host._last_idle_count_at_ms:
                # 上次空轮计数之后有过对外发言（直播间口播回执或游戏公屏发言）：说话不算空转，
                # 本轮不计空转也不催——陪聊/解说间隙照常让出，计数清零让下一段从零起算
                host._lead_empty_turns = 0
                host._last_idle_count_at_ms = host._clock_ms()
                host._logger.info(f"主控批次自然终止（{steps} 步），上次计数后有发言或公屏产出，不计空转，静默让出")
                return False
            if host._lead_empty_turns < host._lead_max_empty_turns:
                host._lead_empty_turns += 1
                host._last_idle_count_at_ms = host._clock_ms()
                messages.append(
                    {
                        "role": "user",
                        "content": "[自主推进] 当前仍有待处理的目标或未完成待办。请自主处理提问/暂停目标、"
                        "推进下一项待办或更新待办清单；若确实需要等待外部条件再直接结束本轮。\n"
                        + json_text(
                            {
                                "goals_needing_you": host._goal_records.notes_for(actionable),
                                "open_todos": [t.content for t in host._mc_state.todos if t.status != "done"],
                            }
                        ),
                    }
                )
                host._logger.info(
                    f"主控态仍有待推进事项（第 {host._lead_empty_turns}/{host._lead_max_empty_turns} 次提醒），继续推进"
                )
                return True
            # 连续无行动达到防空转上限：挂起等外部事件，绝不死循环烧 LLM，也不发 undelivered
            host._lead_idle_waiting = True
            host._lead_idle_wakeup_at = None
            host._logger.warning(
                f"主控态连续 {host._lead_empty_turns} 轮未调用工具，触发防空转保护，挂起等待外部事件唤醒"
            )
            return False

        # 无在跑目标且无未完成待办：进入有界短休眠或纯事件等待（保持未交付，不发 undelivered）
        host._lead_empty_turns += 1
        # 这里也是一次空轮计数：刷新计数时刻，之前积累的发言不再为之后的分支 2 豁免
        host._last_idle_count_at_ms = host._clock_ms()
        host._lead_idle_waiting = True
        if host._lead_idle_wakeup_s > 0 and host._lead_empty_turns < host._lead_max_empty_turns:
            host._lead_idle_wakeup_at = host._clock() + host._lead_idle_wakeup_s
            host._logger.info(
                f"主控批次暂告一段落（{steps} 步），进入有界等待（{host._lead_idle_wakeup_s:.0f}s 或外部事件唤醒）"
            )
        else:
            host._lead_idle_wakeup_at = None
            host._logger.info(
                f"主控批次无行动自然终止（{steps} 步，连续空轮 {host._lead_empty_turns}），挂起纯等外部事件唤醒"
            )
        return False


class DelegationBatchTermination:
    """委派态终止语义：按委派记录事实收口（自动了结、交付提醒、停了没交付）。"""

    async def end_without_tool_calls(
        self,
        host: "MinecraftAgent",
        messages: List[Dict[str, Any]],
        content: str,
        steps: int,
        reminded: bool,
    ) -> bool:
        """模型这一轮没调用工具：按委派态终止语义收尾。返回 True 表示给过提醒、继续推进。"""
        # 批次收口先看记录事实：活已经全做完只是没交付的，自动了结（场 65 的委派滞留 running 兜底），
        # 了结后走既有的安静收尾；记录已终态时这里是空操作，不影响交付路径
        self._maybe_auto_finish_delegations(host)
        if host._interaction_only:
            # 只回应互动的一批：回完就收尾，不代发停了没交付（不然别人蹲一下主播就念一遍），也不为原任务催促
            host._logger.info(f"回应互动后收尾（{steps} 步），任务状态原样留着")
            return False
        pending = host._goals.tracked_ids()
        # obtain 装好炉先走、回炉计时还没响，或主动挂了未到期的 maicraft:timer：到点会发 [计时] 叫醒模型。
        # 这时不调工具结束一轮和后台目标在跑一样是在等——不催、不挂起上报主播，也不代发成"停了没交付"
        cooking = host._furnace_waits.waiting()
        active_timers = host._wait_progress.active_timers()
        actionable = host._goal_records.actionable_goal_ids()
        if actionable or (not pending and not cooking and not active_timers and host._unfinished_todos()):
            return await self._continue_after_no_progress(
                host, messages, reminded, "仍有目标在等你回答或被暂停，或还有未完成待办"
            )
        if pending:
            # 让出等目标事件：记录此刻位置与目标动作基线，开始站桩监视（超限且无位移/步数进展才叫醒核对）
            await host._stand_for_goals(pending)
            host._logger.info(f"任务批次自然终止（{steps} 步），{len(pending)} 个后台目标在跑，静默让出")
        elif host._drawing_builder.in_progress() or host._drawing_builder.has_unconsumed_notice():
            # 图纸在后台生成（或刚完成、通知还没进对话）：完成/失败会以 [系统] 通知叫醒，
            # 不能判成"停了没交付"
            host._logger.info(f"任务批次自然终止（{steps} 步），图纸生成中，静默让出等通知")
        elif cooking:
            host._logger.info(f"任务批次自然终止（{steps} 步），{len(cooking)} 台炉子在烧、到点会叫醒，静默让出")
        elif active_timers:
            next_rem_s = active_timers[0].remaining_seconds(host._clock())
            host._logger.info(
                f"任务批次自然终止（{steps} 步），{len(active_timers)} 个活跃计时器等待中"
                f"（最近约 {next_rem_s:.0f}s 后到点），静默让出"
            )
        elif not host._task_run_state.reported and not host._delegations.finished_ids:
            # 这一批不在做哪件委派（交付后被计时到点、Mod 挂出的决策叫醒开的新任务，或没经委派的指令）：
            # 没有可结算的委派，安静收尾；代发"停了没交付"会把已经交付的那件改写成没交付
            host._task_run_state.finished = True
            host._logger.info(f"任务批次自然终止（{steps} 步），这一批不在做委派，安静收尾")
        elif not host._task_run_state.reported and not host._task_run_state.delivery_reminded:
            # 在做委派却没调交付就停：先提醒一次做完就交付、没做成就报卡住，让它自己把结果交出来；
            # 停下前那句只是它自己的说法，不转给主播（免得她照着说成做好了）
            host._task_run_state.note_delivery_reminder()
            reminder = DELIVERY_REMINDER_WHILE_WAITING if host._open_question else DELIVERY_REMINDER
            messages.append({"role": "user", "content": reminder})
            host._logger.info(f"在做委派却没交付就停（{steps} 步），先提醒一次交付或报卡住")
            return True
        elif not host._task_run_state.reported and host._open_question:
            # 卡住时问主播的问题还没人答（这一批是计时、决策或连接恢复叫醒接着做的）：她眼里最有用的仍是
            # "等我拿主意"，重新挂回等定夺、记录回到 waiting_for_decision，不记成停了没交付——记成没交付她会
            # 以为那件事结束了，就不去回答那个问题。不再发上报：问题她已经收到过一次
            host._task_run_state.suspended = True
            host._open_question_reholds += 1
            host._delegations.hold(host._open_question)
            host._logger.info(
                f"任务批次自然终止（{steps} 步），卡住时问的问题还没人答，重新挂回等定夺"
                f"（第 {host._open_question_reholds} 次）"
            )
        elif not host._task_run_state.reported:
            # 提醒过还是没调 minecraft_report 就停了：做完只认交付，这里不替它交付成"任务完成"。
            # 主播那边收到"停了没交付"，不会对观众说做好了；任务照旧算结束，下条指令开新任务。
            # 模型停下前的最后一句只写进记录摘要（看板与下播核对查得到），不当交付结果发给主播
            last_words = content.strip()
            await host._emit_report("undelivered", UNDELIVERED_REPORT_MESSAGE)
            host._task_run_state.finished = True
            summary = "停了但没交付结果" + (f"；停下前最后一句：{last_words}" if last_words else "")
            host._delegations.finish("undelivered", summary=summary)
            host._logger.info(f"任务批次自然终止（{steps} 步），没交付结果，记录记停了没交付")
        return False

    async def _continue_after_no_progress(
        self, host: "MinecraftAgent", messages: List[Dict[str, Any]], reminded: bool, reason: str
    ) -> bool:
        """先带着当前目标状态提示模型推进；仍不行动就挂起上报，等主播指令。"""
        if reminded:
            host._logger.warning(f"Minecraft 任务无新进展：{reason}")
            await host._suspend_with_report(f"模型未推进需要行动的任务：{reason}；已保留原目标和待办，等待继续指令")
            return False
        messages.append(
            {
                "role": "user",
                "content": "[任务尚需行动] "
                + reason
                + "。回答目标提出的问题、继续或取消被暂停的目标、推进下一项待办；确实无法推进时用 escalation 上报。\n"
                + json_text(
                    {"goals_needing_you": host._goal_records.notes_for(host._goal_records.actionable_goal_ids())}
                ),
            }
        )
        return True

    def _maybe_auto_finish_delegations(self, host: "MinecraftAgent") -> None:
        """批内目标全部终态且待办清空时，给在途委派自动写终态（执行方零交付的记录兜底）。

        场 65 实证：执行方做完委派的活后可以不调 minecraft_report 交付，委派记录停在
        running，串行队列只认在途单终态投递下一件，后面的排队件永远送不出去。这里按
        记录事实兜底：本批目标全部终态、待办清空、没有在等的回炉计时，就把本批委派写
        成终态，摘要用目标回执的干巴原文。批级局限：一个委派拆多目标时自动终态是粗粒
        度兜底——批内任一目标没做成即整单 failed，精确语义仍以 LLM 的交付语为准。

        判定挂在批次收口（``end_without_tool_calls`` 入口，模型停止参与之时）而非目标
        终态那一刻：目标刚收尾时不知道模型是否还要下达下一个目标，收口时点上的"全部终
        态"才是这一批真的做完了。目标里有 cancelled 的不自动了结：取消是执行方自己的
        决断，整单成败它最清楚，交给交付 / 报卡住 / 停了没交付的既有路径收场。LLM 的
        交付上报保留且幂等：记录已终态时 ``DelegationRecords.finish`` 空清单即空操作，先
        于本兜底发生的交付照常写终态、发上报，晚到的交付不重复写、叙述通路照常。
        """
        if host._task_run_state.reported or host._task_run_state.suspended:
            return
        if host._goals.tracked_ids():
            return
        if host._unfinished_todos() or host._furnace_waits.waiting() or host._wait_progress.active_timers():
            return
        finished = host._delegations.finished_ids
        if not finished:
            return
        results = host._goal_records.recent_finished()
        if not results:
            return
        statuses = {str(entry.get("status")) for entry in results}
        if "cancelled" in statuses:
            return
        status = "succeeded" if statuses <= {_AUTO_FINISH_DONE_STATUS} else "failed"
        summary = "执行方未交付上报，按批内目标回执自动了结：" + "；".join(
            f"目标 {entry.get('goal_id')}（{entry.get('ability')}）{entry.get('status')}：{entry.get('summary')}"
            for entry in results
        )
        host._delegations.finish(status, summary=summary)
        host._logger.info(f"批内目标全部终态且无待办，本批 {len(finished)} 件委派自动记 {status}")
