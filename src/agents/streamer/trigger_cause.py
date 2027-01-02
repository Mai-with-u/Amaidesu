"""触发原因值对象：一次决策轮"为什么被触发"的类型化描述。

触发原因贯穿 Agent → 决策执行器 → Planner → 主动信号核对这条接缝。
词表由本模块的封闭枚举单点定义；若以自由字符串传递（``"proactive:rundown"``
/ ``"window_expired"`` 等），同一份词表要在多个组件里各抄一份、靠约定保持
一致。生产方（Agent）构造 :class:`TriggerCause`，消费方（文案翻译、豁免判断、
信号确认）按 :class:`TriggerKind` 判定。

对外可观测形态不变：``planner.decision.trigger_reason`` 等事件/结果视图里
的字符串由 :meth:`TriggerCause.to_reason_string` 派生，格式与既有字符串
逐字一致，Dashboard 与时间线消费方零改动。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional

__all__ = [
    "NO_INPUT_PROACTIVE_KINDS",
    "OPENING_SUPPRESSED_PROACTIVE_KINDS",
    "PROACTIVE_KINDS",
    "ROUND_TRIGGER_CAUSE",
    "TriggerCause",
    "TriggerKind",
    "TriggerSource",
    "TriggerWrapupPhase",
    "cause_for_batch_flush",
]


class TriggerKind(str, Enum):
    """触发原因种类（封闭枚举，成员覆盖现有全部触发词表）。

    - 批次刷新类（MessageBuffer.should_flush 产出）：弹幕聚合窗的四种刷新原因。
    - 主动发言类（ProactiveTrigger.should_trigger 产出 + 下播道别）：主动决策回合的触发源。
    - 控制台调试类（Dashboard 调试门面）：手动驱动一次决策。
    """

    # 批次刷新类
    FORCED = "forced"  # 批内含付费触发消息（SC / 礼物 / 上舰）
    BATCH_FULL = "batch_full"  # 弹幕攒满一批
    WINDOW_EXPIRED = "window_expired"  # 聚合窗口到期
    IDLE_COMPENSATION = "idle_compensation"  # 冷场补足一批
    # 主动发言类
    EXTERNAL = "external"  # 外部点播唤醒（Dashboard / API）
    SCHEDULE = "schedule"  # 定时主动开麦
    COLD = "cold"  # 冷场主动开麦
    REMINDER = "reminder"  # 运营递话催醒
    RUNDOWN = "rundown"  # 流程单推进（环节切换 / 超时提醒 / 持续产出）
    GAME = "game"  # 游戏 Agent 待定夺
    GAME_LEAD_IDLE_FALLBACK = "game_lead_idle_fallback"  # 游戏主控态长时间无声后的低频冷场兜底
    GAME_LEAD_SELF_WAKE = "game_lead_self_wake"  # 游戏主控态自醒间隔到点的主动思考轮（说不说由该轮按增量检验自定）
    SIGNOFF = "signoff"  # 收播道别
    RESUME = "resume"  # 断线续播（中断场次接回后的接回发言窗）
    WRAPUP = "wrapup"  # 准备下播（进入/取消：主播自行收尾并结束场次的阶段）
    # 控制台调试类
    DASHBOARD_DEBUG = "dashboard_debug"  # 控制台手动决策测试


class TriggerSource(str, Enum):
    """触发入口（这个触发原因从哪条链路来）。"""

    TICK = "tick"  # 后台 flush 循环 tick：批次聚合与主动发言判定的常规入口（默认）
    LIVE_END = "live_end"  # live.ended 回调：下播道别窗
    LIVE_START = "live_start"  # live.started 回调：断线续播的接回发言窗
    LIVE_WRAPUP = "live_wrapup"  # live.wrapup.* 回调：准备下播的进入/取消发言窗
    DASHBOARD = "dashboard"  # Dashboard 调试门面：手动驱动一次决策


#: 主动发言类触发种类：对外字符串带 ``proactive:`` 前缀的原因集合。
PROACTIVE_KINDS: frozenset[TriggerKind] = frozenset(
    {
        TriggerKind.EXTERNAL,
        TriggerKind.SCHEDULE,
        TriggerKind.COLD,
        TriggerKind.REMINDER,
        TriggerKind.RUNDOWN,
        TriggerKind.GAME,
        TriggerKind.GAME_LEAD_IDLE_FALLBACK,
        TriggerKind.GAME_LEAD_SELF_WAKE,
        TriggerKind.SIGNOFF,
        TriggerKind.RESUME,
        TriggerKind.WRAPUP,
    }
)

#: 没有任何新外部输入的主动触发种类（流程单推进、定时、冷场、游戏主控冷场兜底、游戏主控自醒、
#: 收播道别、断线续播、准备下播）：这些决策回合不给手上的游戏活补充要求（Planner 豁免判断用）。
NO_INPUT_PROACTIVE_KINDS: frozenset[TriggerKind] = frozenset(
    {
        TriggerKind.RUNDOWN,
        TriggerKind.SCHEDULE,
        TriggerKind.COLD,
        TriggerKind.GAME_LEAD_IDLE_FALLBACK,
        TriggerKind.GAME_LEAD_SELF_WAKE,
        TriggerKind.SIGNOFF,
        TriggerKind.RESUME,
        TriggerKind.WRAPUP,
    }
)

#: 开播抑制窗内被丢弃的主动触发种类：流程单推进、定时、冷场。开播后短窗口内这些来源的
#: 话题只能取自流程单环节任务或静态设定，说出口就是"把开场计划再讲一遍"；开场第一句
#: 归解说要点通道（游戏侧经既有解说要点链路提交），窗内这类自醒整轮丢弃。
#: 运营递话（必达）、外部点播（运营主动要）、游戏待定夺（内容推进）与游戏主控自醒/冷场
#: 兜底（间隔远超窗口，且情境文案已限定不碰游戏话题）不在其列，照常放行。
OPENING_SUPPRESSED_PROACTIVE_KINDS: frozenset[TriggerKind] = frozenset(
    {TriggerKind.RUNDOWN, TriggerKind.SCHEDULE, TriggerKind.COLD}
)

#: 批次刷新原因（MessageBuffer.should_flush 触发分支的返回值）→ 触发种类。
#: MessageBuffer 的判定返回值保持字符串形态（不触发分支附带折算明细等诊断
#: 文本），触发分支经此映射收成类型；词表唯一出处即此映射的键。
_BATCH_FLUSH_KINDS: Dict[str, TriggerKind] = {
    TriggerKind.FORCED.value: TriggerKind.FORCED,
    TriggerKind.BATCH_FULL.value: TriggerKind.BATCH_FULL,
    TriggerKind.WINDOW_EXPIRED.value: TriggerKind.WINDOW_EXPIRED,
    TriggerKind.IDLE_COMPENSATION.value: TriggerKind.IDLE_COMPENSATION,
}


class TriggerWrapupPhase(str, Enum):
    """准备下播轮的相位（进入轮 / 取消轮）。

    两段情境共用触发种类 :attr:`TriggerKind.WRAPUP`（对外原因串同为
    ``proactive:wrapup``，进出不可区分），相位只用于 Agent 与 Planner
    区分本轮是进入收尾还是恢复直播。
    """

    STARTED = "started"  # live.wrapup.started 触发的进入收尾轮
    CANCELLED = "cancelled"  # live.wrapup.cancelled 触发的恢复直播轮


@dataclass(frozen=True)
class TriggerCause:
    """一次决策轮的触发原因（kind × source 的不可变值对象）。"""

    kind: TriggerKind
    source: TriggerSource = TriggerSource.TICK
    # 准备下播轮的相位；仅 kind 为 WRAPUP 时有值，其余触发种类一律 None
    wrapup_phase: Optional[TriggerWrapupPhase] = None
    # 游戏侧已播出宣告的收尾词原文；仅准备下播进入轮且宣告已送达时有值，其余轮一律空串。
    # 规划器据此知道本场游戏事实的收尾宣告已由游戏侧提交播出，不再从速览自行复述游戏事实
    game_wrapup_announcement: str = ""

    def to_reason_string(self, *, proactive: bool) -> str:
        """派生对外观测字符串（``planner.decision.trigger_reason`` 等字段的原格式）。

        ``proactive`` 为本轮决策的主动发言标志；控制台调试原因的字符串形态
        随它分化（主动调试窗带前缀，普通测试窗用 ``dashboard:`` 前缀），
        其余种类与 proactive 无关。
        """
        if self.kind is TriggerKind.DASHBOARD_DEBUG:
            return "proactive:dashboard_debug" if proactive else "dashboard:debug_test"
        if self.kind in PROACTIVE_KINDS:
            return f"proactive:{self.kind.value}"
        return self.kind.value


def cause_for_batch_flush(reason: str) -> TriggerCause:
    """批次刷新原因字符串 → 触发原因（Agent 在 flush 分支构造 TriggerCause 用）。

    未知名抛错而非兜底：批次刷新原因是 MessageBuffer 与本模块的封闭内部
    契约，出现映射外的值即词表漂移，应当场暴露而不是静默落进错误文案。
    """
    kind = _BATCH_FLUSH_KINDS.get(reason)
    if kind is None:
        raise ValueError(f"未知的批次刷新触发原因: {reason!r}（合法值：{sorted(_BATCH_FLUSH_KINDS)}）")
    return TriggerCause(kind=kind)


# 本轮决策回合的触发原因（执行一轮的开头设上、跑完复位）。放在本模块而非宿主 Agent：
# Planner 读本轮相位（wrapup_phase）也要用它，同包内互引会绕成环；并发轮次各在自己的
# 任务上下文里，互相看不见对方的值
ROUND_TRIGGER_CAUSE: ContextVar[Optional[TriggerCause]] = ContextVar("streamer_round_trigger_cause", default=None)
