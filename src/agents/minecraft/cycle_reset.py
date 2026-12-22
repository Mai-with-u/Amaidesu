"""跨周期复位登记表：集中定义"清哪个字段、怎么清、属于哪档生命周期"。

Minecraft Agent 有五个生命周期入口需要把手上的状态清干净（接主控、交主控、委派收手、
开新任务、换存档）。此前各入口各自手写一份清理清单，子集互不相同：新增一个需要跨周期
复位的状态字段要改多处，漏一处即状态跨周期泄漏。本模块把清理项收成一张登记表，每个
字段登记一行（字段 → 清理动作 → 适用 scope），执行器按入口声明的 scope 组合跑表。

scope 取五档（盘点五入口后划定）：
- 开新任务（``RESET_SCOPE_NEW_TASK``）：上一个任务已交付，新指令开新任务时的重开清理。
- 收手（``RESET_SCOPE_RELEASE``）：放下正在办的活（委派收手），任务状态与等待类状态回到空闲。
- 接主控（``RESET_SCOPE_LEAD_TAKE``）：切入游戏自主主控态时的清理，含接手侧的置位（进入主控态、
  主控节奏重启、领航故障计数清零）。
- 交主控（``RESET_SCOPE_LEAD_GIVE``）：退出主控态时的清理。接与交对同一字段的方向不同（如
  ``_in_lead_mode`` 置 True 还是 False、交接上下文换新还是清空）、且两入口若干字段的
  清理相对顺序不同，因此拆成两档而不是共用一档。
- 换存档（``RESET_SCOPE_WORLD_SWITCH``）：角色切到另一个存档时清旧世界状态。这些字段（社交规矩、
  附近玩家、位置基线等）只在此入口出现。

表内每行只做一次执行；同一字段在不同入口的清理动作或相对顺序不同时，登记两行并以
互斥的 scope 区分（如 ``_set_open_question`` 在收手与接主控各一行），保证每个入口对
每个字段恰好执行一次、且相对顺序与收口前逐条一致。

过渡形态说明：本表是收口组织形态的过渡方案，长期归宿是各状态簇升格为属主对象
（如 TaskRunState 之于任务推进标志），届时"周期复位"变成对各属主对象按生命周期
调用各自的复位方法，本表随之退役。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Dict, Tuple

from src.modules.logging import get_logger

if TYPE_CHECKING:  # 仅为类型注解引用，运行时不导入（避免与宿主模块循环导入）
    from src.agents.minecraft.agent import MinecraftAgent

logger = get_logger("minecraft_cycle_reset")

# 开新任务：上一个任务已交付，新指令开新任务（``_start_new_task``）
RESET_SCOPE_NEW_TASK = "new_task"
# 收手：放下正在办的活，回空闲（``release_delegation``）
RESET_SCOPE_RELEASE = "release"
# 接主控：切入游戏自主主控态（``enter_lead``）
RESET_SCOPE_LEAD_TAKE = "lead_take"
# 交主控：退出游戏自主主控态（``yield_lead``）
RESET_SCOPE_LEAD_GIVE = "lead_give"
# 换存档：角色切到另一个存档（``_on_world_identified`` 的 switched 分支）
RESET_SCOPE_WORLD_SWITCH = "world_switch"

# 各入口声明的 scope 组合（键为入口名，供日志与断言用）
ENTRY_SCOPES: Dict[str, Tuple[str, ...]] = {
    "enter_lead": (RESET_SCOPE_LEAD_TAKE,),
    "yield_lead": (RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_RELEASE),
    "release_delegation": (RESET_SCOPE_RELEASE,),
    "start_new_task": (RESET_SCOPE_NEW_TASK,),
    "world_identified": (RESET_SCOPE_WORLD_SWITCH,),
}


@dataclass(frozen=True)
class ResetRow:
    """登记表的一行：清哪个字段、怎么清、属于哪档生命周期。"""

    # 字段或状态簇名（供 diff 审阅与日志定位，不参与执行）
    field: str
    # 清理动作：接收宿主 Agent 实例，原地清零/复位
    action: Callable[["MinecraftAgent"], None]
    # 适用 scope 集合：执行器只跑与入口 scope 组合相交的行
    scopes: frozenset


def _clear_task_flags(host: "MinecraftAgent") -> None:
    """任务推进状态回空闲：已交付、未挂起（经 TaskRunState 对象读写）。"""
    host._task_run_state.finished = True
    host._task_run_state.suspended = False


# 复位登记表。行顺序即执行顺序：每个入口命中的行的相对顺序与收口前该入口的手写
# 清理清单逐条一致；改动某行位置前先对照五个入口的原清单核对相对顺序约束。
CYCLE_RESET_ROWS: Tuple[ResetRow, ...] = (
    # ---- 换存档：旧世界的社交规矩先清，随后换存档管线会按新存档重读 ----
    ResetRow("社交规矩缓存", lambda host: host._social_rules.clear(), frozenset({RESET_SCOPE_WORLD_SWITCH})),
    # ---- 主控交接共用的待发窗与挂起缓存（接主控、交主控） ----
    ResetRow(
        "待刷游戏公屏合并窗",
        lambda host: host._chat_gate.clear_pending_windows(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "玩家别名缓存时刻",
        lambda host: setattr(host, "_player_alias_cache_at", None),
        frozenset({RESET_SCOPE_LEAD_TAKE}),
    ),
    ResetRow(
        "待刷公屏文本",
        lambda host: host._pending_chat_texts.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "待刷公屏玩家",
        lambda host: host._pending_chat_players.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "待刷公屏发送者",
        lambda host: host._pending_chat_senders.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "待附地标闪念",
        lambda host: setattr(host, "_pending_place_flash", None),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "待联想环节意图（主控交接）",
        lambda host: host._pending_intent_texts.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "权威承诺表缓存",
        lambda host: host._commitment_ledger_cache.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK, RESET_SCOPE_WORLD_SWITCH}),
    ),
    ResetRow(
        "已展示承诺表",
        lambda host: host._shown_commitment_ledger.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK, RESET_SCOPE_WORLD_SWITCH}),
    ),
    ResetRow(
        "承诺表脏标记",
        lambda host: setattr(host, "_commitment_ledger_dirty", False),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK}),
    ),
    ResetRow(
        "背包读数缓存",
        lambda host: host._inventory_readings_cache.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK, RESET_SCOPE_WORLD_SWITCH}),
    ),
    ResetRow(
        "已展示背包读数",
        lambda host: host._shown_inventory_readings.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK, RESET_SCOPE_WORLD_SWITCH}),
    ),
    ResetRow(
        "背包读数脏标记",
        lambda host: setattr(host, "_inventory_readings_dirty", False),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK}),
    ),
    ResetRow(
        "世界设施短目录",
        lambda host: host._clear_known_places_state(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_NEW_TASK, RESET_SCOPE_WORLD_SWITCH}),
    ),
    # ---- 换存档：旧世界的位置、附近玩家与坐标基线 ----
    ResetRow("上次位置", lambda host: setattr(host, "_last_position", None), frozenset({RESET_SCOPE_WORLD_SWITCH})),
    ResetRow("上次维度", lambda host: setattr(host, "_last_dimension", ""), frozenset({RESET_SCOPE_WORLD_SWITCH})),
    ResetRow("附近玩家", lambda host: setattr(host, "_nearby_players", ()), frozenset({RESET_SCOPE_WORLD_SWITCH})),
    ResetRow("在线玩家", lambda host: setattr(host, "_online_players", ()), frozenset({RESET_SCOPE_WORLD_SWITCH})),
    ResetRow(
        "附近玩家 UUID", lambda host: setattr(host, "_nearby_player_uuids", ()), frozenset({RESET_SCOPE_WORLD_SWITCH})
    ),
    ResetRow(
        "近期玩家 UUID 滑窗", lambda host: host._recent_player_uuids.clear(), frozenset({RESET_SCOPE_WORLD_SWITCH})
    ),
    # ---- 开新任务/换存档：上一环节的联想意图 ----
    ResetRow(
        "待联想环节意图（开新任务/换存档）",
        lambda host: host._pending_intent_texts.clear(),
        frozenset({RESET_SCOPE_NEW_TASK, RESET_SCOPE_WORLD_SWITCH}),
    ),
    # ---- 开新任务：上一单的阶段待办与目标终态（主控开局保留待办，便于承接跨场进度） ----
    ResetRow(
        "上一单阶段待办",
        lambda host: host._mc_state.clear_todos_for_new_task() if not host._in_lead_mode else None,
        frozenset({RESET_SCOPE_NEW_TASK}),
    ),
    ResetRow("已结束目标记录", lambda host: host._goal_records.clear_finished(), frozenset({RESET_SCOPE_NEW_TASK})),
    # ---- 收手/交主控：站桩监视先续批再清计时 ----
    ResetRow(
        "站桩监视续批",
        lambda host: host._wait_progress.resume(),
        frozenset({RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_RELEASE}),
    ),
    ResetRow(
        "站桩计时器",
        lambda host: host._wait_progress.clear_timers(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_RELEASE}),
    ),
    ResetRow(
        "收手纪元",
        lambda host: setattr(host, "_release_epoch", host._release_epoch + 1),
        frozenset({RESET_SCOPE_LEAD_TAKE}),
    ),
    # ---- 炉子回炉等待 ----
    ResetRow(
        "回炉等待清单",
        lambda host: host._furnace_waits.clear(),
        frozenset({RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_RELEASE, RESET_SCOPE_NEW_TASK}),
    ),
    # ---- 开新任务：上一场的通知与节流痕迹、站桩监视整体重置 ----
    ResetRow("近期游戏通知", lambda host: host._recent_chat_notices.clear(), frozenset({RESET_SCOPE_NEW_TASK})),
    ResetRow("系统公屏节流计数", lambda host: host._system_chat_throttle.clear(), frozenset({RESET_SCOPE_NEW_TASK})),
    ResetRow("站桩监视重置", lambda host: host._wait_progress.reset(), frozenset({RESET_SCOPE_NEW_TASK})),
    # ---- 收手：不再有在等主播回答的问题 ----
    ResetRow("在等主播的问题（收手）", lambda host: host._set_open_question(""), frozenset({RESET_SCOPE_RELEASE})),
    # ---- 交主控：唤醒队列清空 ----
    ResetRow("唤醒队列（交主控）", lambda host: host._wake_queue.clear(), frozenset({RESET_SCOPE_LEAD_GIVE})),
    # ---- 接主控：唤醒队列清空后进干净开局 ----
    ResetRow("唤醒队列（接主控）", lambda host: host._wake_queue.clear(), frozenset({RESET_SCOPE_LEAD_TAKE})),
    ResetRow(
        "主播发声回执缓冲",
        lambda host: host._spoken_echo_buffer.clear(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow(
        "静默提醒解说豁免标记",
        lambda host: setattr(host, "_pending_silence_nudge_commentary", False),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_RELEASE}),
    ),
    ResetRow(
        "连续静默提醒计数",
        lambda host: host._reset_silence_nudge_streak(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    # ---- 接主控：置位与接手侧复位 ----
    ResetRow("进入游戏主控态", lambda host: setattr(host, "_in_lead_mode", True), frozenset({RESET_SCOPE_LEAD_TAKE})),
    ResetRow("主控节奏重启", lambda host: host._solo_pacing.enter_lead(), frozenset({RESET_SCOPE_LEAD_TAKE})),
    ResetRow(
        "主控 LLM 连续失败计数",
        lambda host: setattr(host, "_lead_llm_consecutive_failures", 0),
        frozenset({RESET_SCOPE_LEAD_TAKE}),
    ),
    ResetRow(
        "主控连不上重试计数",
        lambda host: setattr(host, "_lead_llm_unreachable_retries", 0),
        frozenset({RESET_SCOPE_LEAD_TAKE}),
    ),
    ResetRow(
        "主控不可用已上报标记",
        lambda host: setattr(host, "_lead_unavailable_notified", False),
        frozenset({RESET_SCOPE_LEAD_TAKE}),
    ),
    ResetRow(
        "主控防空转与短休眠状态",
        lambda host: host._reset_lead_idle_state(),
        frozenset({RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow("在等主播的问题（接主控）", lambda host: host._set_open_question(""), frozenset({RESET_SCOPE_LEAD_TAKE})),
    # ---- 任务推进状态回空闲 ----
    ResetRow("任务推进状态（接主控）", _clear_task_flags, frozenset({RESET_SCOPE_LEAD_TAKE})),
    ResetRow(
        "交接摘要（接主控）",
        lambda host: setattr(host, "_pending_handover_summary", ""),
        frozenset({RESET_SCOPE_LEAD_TAKE}),
    ),
    ResetRow(
        "交接摘要（交主控）",
        lambda host: setattr(host, "_pending_handover_summary", ""),
        frozenset({RESET_SCOPE_LEAD_GIVE}),
    ),
    ResetRow("任务推进状态（收手/交主控）", _clear_task_flags, frozenset({RESET_SCOPE_LEAD_GIVE, RESET_SCOPE_RELEASE})),
)


async def apply_cycle_reset(host: "MinecraftAgent", scopes: Tuple[str, ...]) -> None:
    """按入口声明的 scope 组合跑登记表：命中行依表序逐条执行清理动作。

    各表行动作均为同步内存清零，执行器整趟不落 await，一个入口的清理是原子一段。
    """
    scope_set = frozenset(scopes)
    executed = 0
    for row in CYCLE_RESET_ROWS:
        if not (row.scopes & scope_set):
            continue
        row.action(host)
        executed += 1
    logger.debug(f"周期复位完成（scopes={sorted(scope_set)}, rows={executed}）")
