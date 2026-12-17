"""WakeQueue 直测：队列项协议（谁能开批、谁能被替换、谁能被撤）一处验证。"""

from __future__ import annotations

from src.agents.minecraft.state import InteractionNotice, MinecraftInstruction, WakeEvenIdle
from src.agents.minecraft.wake_queue import SkyNotice, WakeQueue, can_wake_idle, opens_task


def test_opens_task_dispatches_by_item_kind_and_task_state() -> None:
    """开批判定：指令永远开任务；闲着也叫醒的通知只在已交付时开；普通与天色通知永远不开。"""
    instruction = MinecraftInstruction("t1", "建房子")
    wake = WakeEvenIdle("", "计时到点")
    notice = ("", "目标结束了")
    sky = SkyNotice("", "天黑了")
    assert opens_task(instruction, task_finished=True)
    assert opens_task(instruction, task_finished=False)
    assert opens_task(wake, task_finished=True)
    assert not opens_task(wake, task_finished=False), "挂起或进行中时只是接着原任务读的通知"
    assert not opens_task(notice, task_finished=True)
    assert not opens_task(notice, task_finished=False)
    assert not opens_task(sky, task_finished=True)


def test_can_wake_idle_agrees_with_opens_task_on_both_idle_states() -> None:
    """闲着叫醒判定与开批判定同源：两种闲着状态任一能开即能叫醒。"""
    assert can_wake_idle(MinecraftInstruction("t1", "建房子"))
    assert can_wake_idle(WakeEvenIdle("", "计时到点"))
    assert not can_wake_idle(("", "目标结束了"))
    assert not can_wake_idle(SkyNotice("", "天黑了"))


def test_drop_task_removes_only_matching_entries() -> None:
    """按任务号撤单：只撤该任务的条目，返回是否撤到；其他任务的与无任务号的都不动。"""
    queue = WakeQueue()
    queue.push_instruction("t1", "建房子")
    queue.push_notice("目标结束了")
    queue.push_instruction("t2", "去挖矿")
    queue.push_wake_even_idle("计时到点")
    assert queue.drop_task("t1")
    assert [(item[0], item[-1]) for item in queue] == [
        ("", "目标结束了"),
        ("t2", "去挖矿"),
        ("", "计时到点"),
    ]
    assert not queue.drop_task("t1"), "没有该任务的条目时返回 False"
    assert not queue.drop_task(""), "空任务号不参与撤单，普通通知不被误撤"


def test_replace_sky_notice_keeps_only_latest_by_identity() -> None:
    """天色替换按对象身份撤下旧条目：同文新条目不会让旧条目躲过替换，队列里只留最新一条。"""
    queue = WakeQueue()
    queue.push_notice("目标结束了")
    queue.replace_sky_notice("天黑了")
    queue.replace_sky_notice("天黑了")  # 两次天色逐字相同也只留一条
    assert len(queue) == 2, "普通通知 + 最新一条天色"
    assert [item[-1] for item in queue] == ["目标结束了", "天黑了"]
    latest = queue.items[-1]
    assert isinstance(latest, SkyNotice)
    queue.pop()
    queue.pop()
    assert len(queue) == 0


def test_drop_sky_notice_removes_pending_sky_only() -> None:
    """撤天色：只撤还没被读到的天色条目，其他消息原样保留。"""
    queue = WakeQueue()
    queue.push_notice("目标结束了")
    queue.replace_sky_notice("开始下雨了")
    queue.drop_sky_notice()
    assert [item[-1] for item in queue] == ["目标结束了"]
    queue.drop_sky_notice()  # 没有挂着的天色时撤单是空操作
    assert len(queue) == 1


def test_clear_drops_everything_including_pending_sky() -> None:
    """清空队列：天色记录一并复位，之后替换不会试图撤已清掉的旧条目。"""
    queue = WakeQueue()
    queue.push_instruction("t1", "建房子")
    queue.replace_sky_notice("天黑了")
    queue.clear()
    assert len(queue) == 0 and not queue
    queue.replace_sky_notice("天亮了")
    assert [item[-1] for item in queue] == ["天亮了"]


def test_can_wake_reports_whether_idle_agent_would_open_a_batch() -> None:
    """能否开批：只有指令与闲着也叫醒的通知算数，普通通知与天色不算。"""
    queue = WakeQueue()
    queue.push_notice("目标结束了")
    queue.replace_sky_notice("天黑了")
    assert not queue.can_wake()
    queue.push_wake_even_idle("计时到点")
    assert queue.can_wake()


def test_interaction_wakes_an_idle_agent_but_never_opens_a_task() -> None:
    """互动通知闲着也叫醒，但不论任务交没交付都不开任务：回一个动作不是一件要交付的活。"""
    interaction = InteractionNotice("", "[互动] 玩家 Alex 看着你蹲起 4 下")
    assert can_wake_idle(interaction)
    assert not opens_task(interaction, task_finished=True)
    assert not opens_task(interaction, task_finished=False)


def test_interaction_only_holds_while_no_instruction_or_timer_is_queued() -> None:
    """只有互动通知（夹着普通通知、天色）时这一批只回应互动；排进指令或计时到点，就照常开任务或续任务。"""
    queue = WakeQueue()
    assert not queue.interaction_only(), "空队列不是"
    queue.push_notice("目标 3 结束了")
    queue.replace_sky_notice("天黑了")
    assert not queue.interaction_only() and not queue.can_wake()
    queue.push_interaction("[互动] 玩家 Alex 看着你蹲起 4 下")
    assert queue.interaction_only() and queue.can_wake()
    queue.push_wake_even_idle("计时到点")
    assert not queue.interaction_only(), "计时到点要照常开任务或续任务"

    with_instruction = WakeQueue()
    with_instruction.push_interaction("[互动] 玩家 Alex 看着你蹲起 4 下")
    with_instruction.push_instruction("t1", "建房子")
    assert not with_instruction.interaction_only()


def test_replace_latest_swaps_pending_notice_and_keeps_position() -> None:
    """按标签替换普通通知：同一条目的位置不动、只换正文，返回是否替换到。"""
    queue = WakeQueue()
    queue.push_notice("目标结束了")
    queue.push_tagged_notice("[流程单超时提醒]", "已进行 5 分钟")
    queue.push_wake_even_idle("计时到点")
    assert queue.has_pending("[流程单超时提醒]")
    assert queue.replace_latest("[流程单超时提醒]", "已进行 10 分钟")
    assert [item[-1] for item in queue] == ["目标结束了", "已进行 10 分钟", "计时到点"]
    assert not queue.has_pending("没有这个标签")


def test_replace_latest_reports_false_after_item_consumed() -> None:
    """标签对应的条目被消费后即除名：再替换返回 False，has_pending 也不再到。"""
    queue = WakeQueue()
    queue.push_tagged_notice("[直播间静默提醒]", "静默 30 秒")
    queue.pop()
    assert not queue.has_pending("[直播间静默提醒]")
    assert not queue.replace_latest("[直播间静默提醒]", "静默 60 秒")
    assert len(queue) == 0


def test_replace_latest_keeps_instruction_shape_and_task_id() -> None:
    """按标签替换玩家指令：元素形态维持 MinecraftInstruction，任务号原样保留。"""
    queue = WakeQueue()
    queue.push_tagged_instruction("[主控交接简报]", "t9", "旧简报")
    assert queue.replace_latest("[主控交接简报]", "新简报")
    replaced = queue.items[0]
    assert isinstance(replaced, MinecraftInstruction)
    assert replaced.task_id == "t9" and replaced.content == "新简报"


def test_repush_same_tag_replaces_pending_item_in_place() -> None:
    """同标签连续投递：未读的上一条被原地替换（位置不动），正文逐字相同也按对象身份替换，不误伤其他条目。"""
    queue = WakeQueue()
    queue.push_notice("目标结束了")
    queue.push_tagged_notice("[节奏提醒]", "换个口味")
    queue.push_tagged_notice("[节奏提醒]", "换个口味")  # 正文逐字相同也只留一条
    assert [item[-1] for item in queue] == ["目标结束了", "换个口味"]
    queue.push_tagged_notice("[节奏提醒]", "换个口味的最新版")
    assert [item[-1] for item in queue] == ["目标结束了", "换个口味的最新版"], "原地替换不堆积"
    assert len(queue) == 2


def test_clear_and_drop_task_remove_tagged_records() -> None:
    """清空与撤单后标签记录同步清掉：清空后 has_pending 不再到；撤单不误撤空任务号的带标签条目。"""
    queue = WakeQueue()
    queue.push_tagged_notice("[流程单超时提醒]", "已进行 5 分钟")
    queue.push_instruction("t1", "建房子")
    assert queue.drop_task("t1")
    assert queue.has_pending("[流程单超时提醒]"), "带标签通知任务号为空，不参与按任务号撤单"
    queue.clear()
    assert not queue.has_pending("[流程单超时提醒]")
    assert not queue.replace_latest("[流程单超时提醒]", "已进行 10 分钟")
