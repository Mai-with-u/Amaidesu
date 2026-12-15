"""当前游戏任务的推进状态标志簇。

把散在 MinecraftAgent 实例上的"当前正在推进的这一件任务"状态——已交付、挂起等定夺、
本批是否已上报、本批是否给过交付提醒——收拢为一个对象，由批次循环与终止策略共同读写。
委派记录、在跑目标等其他任务相关状态不在此处（各归其主）。

历史代码（agent.py、agent_lead.py、agent_reporting.py 等）经 ReActMixin 上的同名
私有属性读写，属性代理到本对象；本对象是新代码（批次管线与终止策略）的直接读写面。
"""

from __future__ import annotations


class TaskRunState:
    """当前任务的推进状态：是否已交付、是否挂起等主播定夺、本批是否已上报、是否给过交付提醒。

    跨批次持久：挂起等主播、已交付的形态要跨批保留，等主播新指令开新任务才翻转；
    仅批级标志（reported / delivery_reminded）随每批开始复位。
    """

    def __init__(self) -> None:
        self.finished: bool = True
        self.suspended: bool = False
        self.reported: bool = False
        self.delivery_reminded: bool = False

    def waiting_for_streamer(self) -> bool:
        """手里没有在办的任务：已交付或挂起等主播定夺。"""
        return self.finished or self.suspended

    def begin_batch(self) -> None:
        """开新批：上报与交付提醒是批级标志，随批复位。"""
        self.reported = False
        self.delivery_reminded = False

    def start_new_instruction(self) -> None:
        """读到开新任务的指令（已交付时的委派/递话）：交付与挂起状态清零，进入在办。"""
        self.finished = False
        self.suspended = False

    def clear_suspension(self) -> None:
        """被计时到点、Mod 决策等叫醒续做：不再挂起，接着原任务做。"""
        self.suspended = False

    def note_delivery_reminder(self) -> None:
        """自然停下且在做委派、还没调交付：本批给过一次"还没交付"提醒。"""
        self.delivery_reminded = True
