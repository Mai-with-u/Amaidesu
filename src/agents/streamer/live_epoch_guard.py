"""场次生命周期守护：开播计数、在途收尾数与开播初始化位的唯一持有者。

主播 Agent 防场次竞态靠三个计数器"对答案"，过去散在构造器里声明、在
事件回调与各决策方法里直接读写，竞态保护的正确性论证只存在于注释，
代码上是多处读同一副本。本模块把它们收拢为属主，公开面收敛为动词：

- 开播计数（session epoch）：每收到一次 live.started 加一（:meth:`advance_epoch`）。
  下播回调要等道别那一轮跑完（等模型好几秒）才清场，这期间若已开了新场次，
  新场次的开播回调已经清过一次场、对话与备忘录都归新场次了；下播回调与后台
  收尾据此比对道别前后的计数（:meth:`is_epoch_stale` / :meth:`is_epoch_current`），
  变了就不再清场，免得把新场次刚记下的东西抹掉。
- 在途收尾数（closings in flight）：正在收尾的下播回调数，进回调加一
  （:meth:`enter_close`，返回当时的开播计数作快照）、道别跑完减一
  （:meth:`leave_close`）。开播回调据此判断内存里那份备忘录是开播前写下的
  （带进新场次），还是上一场还没来得及清掉的（不带）；主从交权、流程单变更、
  进房欢迎与主动发言判定据此识别"收播道别期"（:attr:`is_closing`）——道别
  那一轮要等模型好几秒，这期间不该再向游戏交主控权、不该推进流程单、
  不该触发新一轮主动发言。
- 开播初始化位（live start in progress）：live.started 回调在流程单恢复、
  存档同步、记忆摘要刷新完成前置位（:meth:`begin_live_start`），完成复位
  （:meth:`end_live_start`）。这期间并发的候选游戏就绪通知、流程单变更、
  主动发言判定不得抢跑——交权与首轮判定要等初始化末尾统一执行，
  否则会拿"未进存档"的旧记忆摘要提前交权、或在半成品状态下开主动轮。

守卫只管计数与判定，不持锁：三个计数器的读写都发生在事件回调与决策
循环的单线程事件循环内，无跨任务共享的可变窗口，原实现亦无锁。
"""

from __future__ import annotations

__all__ = ["LiveEpochGuard"]


class LiveEpochGuard:
    """持有场次生命周期三个计数器，提供开播/收尾/续场判定的统一入口。"""

    def __init__(self) -> None:
        # 开播计数：每收到一次 live.started 加一，见模块 docstring 的竞态场景
        self._session_epoch: int = 0
        # 正在收尾的下播回调数（进回调加一、道别跑完减一）
        self._closings_in_flight: int = 0
        # 开播初始化进行中位：live.started 回调的初始化段落置位、收尾复位
        self._live_start_in_progress: bool = False

    # ---- 开播初始化位 ----

    def begin_live_start(self) -> None:
        """标记开播初始化进行中：放在 live.started 回调第一个 await 之前。"""
        self._live_start_in_progress = True

    def end_live_start(self) -> None:
        """标记开播初始化完成：回调收尾复位，此后并发通知与主动判定恢复放行。"""
        self._live_start_in_progress = False

    @property
    def is_live_starting(self) -> bool:
        """开播初始化是否进行中：进行中不得抢跑交权、切权与主动发言轮。"""
        return self._live_start_in_progress

    # ---- 开播计数 ----

    def advance_epoch(self) -> None:
        """开播计数加一：live.started 回调里调用，旈权标随即失效。"""
        self._session_epoch += 1

    @property
    def session_epoch(self) -> int:
        """当前开播计数（只读观察：开窗时快照进轮次上下文等处）。"""
        return self._session_epoch

    def is_epoch_current(self, epoch: int) -> bool:
        """快照计数是否仍是当前场次：道别期间没开新场次为 True。

        后台收尾据此决定清不清遮名，出声前检查据此决定台词是否作废。
        """
        return self._session_epoch == epoch

    def is_epoch_stale(self, epoch: int) -> bool:
        """快照计数是否已落后（道别期间开了新场次）：下播回调据此不再清场。"""
        return self._session_epoch != epoch

    # ---- 在途收尾数 ----

    def enter_close(self) -> int:
        """登记一场下播收尾开始：在途数加一，返回当时的开播计数作快照。

        快照与在途数在同一同步段内取得，保证道别轮比对的计数不早于登记时刻。
        """
        self._closings_in_flight += 1
        return self._session_epoch

    def leave_close(self) -> None:
        """登记一场下播收尾结束：道别跑完（含出错）后调用，在途数减一。"""
        self._closings_in_flight -= 1

    @property
    def is_closing(self) -> bool:
        """是否处于收播道别期：道别等模型期间不该交权、推进流程单或开主动轮。"""
        return self._closings_in_flight > 0
