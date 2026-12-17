"""实况解说闸门：直播解说放行与否的全部判定状态与判定逻辑收在一处。

主控游戏侧发来的实况解说从素材到出声要过一连串闸门：候场/维护拦截之外的
三类去重与拦截——死亡代际拦截（生成于角色死亡之前的普通解说不得死前"时间
倒流"播报）、同轮二连发防抖（同一游戏推理轮次不重复解说，高价值转折可豁免）、
短间隔重复摘要防抖与最小出声间隔防抖——过去这些闸门的锚点状态（同轮号、
上次摘要、上次出声时刻、同轮锚点、死亡代际号、最近死亡时刻、未完播语句
编号）散在主播 Agent 构造器里声明、在主从簇各方法里读写，死亡代际比对一
处逻辑重复五次、候场拦截重复四次。本模块把这些状态与判定收拢为属主：

- :class:`CommentaryGate` 持有全部闸门状态：死亡事件到达时 :meth:`note_death`
  推进死亡代际；场次切换/下播时 :meth:`reset` 清空锚点；转折事件（死亡、
  未完播、切主控）时 :meth:`release_round` 释放同轮去重；解说出声经
  :meth:`admit` 取得一次 :class:`CommentaryAdmission` 受理凭据，在其上做
  各闸判定并在出声后 :meth:`CommentaryAdmission.record_spoken` 落锚点。
- :class:`CommentaryAdmission` 是一次解说受理的在途凭据：构造于串行锁内、
  进锁前已捕获死亡代际号，死亡拦截判定（入口、润色后、出口前共用）与
  同轮/防抖判定、锚点落位都挂在其上，保证同一笔解说全程比对同一代际。

候场/维护拦截与直播态检查读的是主播 Agent 的流程状态，不属本模块：
调用方在进入闸门前自行拦截。
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Optional, Tuple

from src.modules.agents.lead import (
    CommentaryRequest,
    RoundCommentaryAnchor,
    record_spoken_commentary_anchor,
)
from src.modules.logging import get_logger

__all__ = [
    "SAME_ROUND_NORMAL_EXEMPT_MAX",
    "CommentaryAdmission",
    "CommentaryGate",
    "commentary_summaries_duplicate",
    "should_exempt_same_round_commentary",
]

# 同一游戏推理轮次内，普通解说因“新玩家互动 / 澄清误操作 / 放弃改道 / 故障定位”获豁免放行的次数上限；
# 高紧急度（urgency="high"）与显式纠偏（correction=True）不计入本上限，仍始终穿透
SAME_ROUND_NORMAL_EXEMPT_MAX = 2

# 同轮高价值状态转折与澄清线索（不含日常延续/复读）：用于识别单轮长任务中途的误拆澄清、放弃改道、故障定位与致谢。
# 属主播侧解说策略词表，经绑定向 LeadCoordinator 注入，通用协调器不内置
_SAME_ROUND_TURN_CUES: Tuple[str, ...] = (
    "误拆",
    "拆错",
    "弄错",
    "搞错",
    "看错",
    "说错",
    "澄清",
    "抱歉",
    "不好意思",
    "误会",
    "其实不是",
    "原来不是",
    "不是故意",
    "放弃",
    "不补了",
    "不修了",
    "不做了",
    "算了",
    "先撤",
    "改去",
    "改做",
    "换方案",
    "转去",
    "停手",
    "定位到",
    "找到原因",
    "查明",
    "故障",
    "问题出在",
    "原因在于",
    "原来是",
    "卡死了",
    "卡住",
    "转速不够",
    "过载",
    "接反",
    "断电",
    "缺料",
    "材料不够",
    "没材料",
    "没法继续",
    "谢谢",
    "多亏",
    "感谢",
    "帮了大忙",
)


def commentary_summaries_duplicate(incoming: str, reference: str) -> bool:
    """判断两条解说摘要是否属于实质重复（归一化相等、互相包含或双字切分重合度达到阈值）。"""
    left = "".join(ch for ch in (incoming or "").lower() if ch.isalnum())
    right = "".join(ch for ch in (reference or "").lower() if ch.isalnum())
    if not left or not right:
        return False
    if left == right or left in right or right in left:
        return True
    if len(left) < 4 or len(right) < 4:
        return False
    left_bg = {left[i : i + 2] for i in range(len(left) - 1)}
    right_bg = {right[i : i + 2] for i in range(len(right) - 1)}
    smaller = min(len(left_bg), len(right_bg))
    return smaller > 0 and (len(left_bg & right_bg) / smaller) >= 0.6


def should_exempt_same_round_commentary(
    req: CommentaryRequest,
    anchor: Optional[RoundCommentaryAnchor],
) -> bool:
    """判定同轮后续解说是否满足高价值转折/澄清/玩家互动豁免条件。

    判定顺序（兼顾防复读与不误吞关键澄清）：
    1. ``urgency == "high"`` 或 ``correction=True`` 无条件放行；
    2. 其余普通解说须受单轮放行上限 ``SAME_ROUND_NORMAL_EXEMPT_MAX`` 约束，且摘要不得与同轮已播报内容实质重复；
    3. 满足其一即豁免：携带同轮尚未覆盖过的新 ``about_player``（玩家互动/致谢/澄清），或摘要体现明确的状态转折
       （误拆澄清、放弃改道、故障根因定位或致谢补救）；普通同轮续说/重复唠叨仍被拦截。

    属主播侧默认策略：经 ``LeadCoordinator.bind_same_round_exempt_predicate`` 注入协调器，
    使词表与阈值的调整不触碰通用协调层。
    """
    if req.urgency == "high" or req.correction:
        return True
    if anchor is None:
        return True
    if anchor.normal_exempt_count >= SAME_ROUND_NORMAL_EXEMPT_MAX:
        return False
    summary = (req.summary or "").strip()
    if not summary:
        return False
    if any(commentary_summaries_duplicate(summary, prev) for prev in anchor.summaries):
        return False
    about_key = (req.about_player or "").strip().lower()
    if about_key and about_key not in anchor.about_players:
        return True
    return any(cue in summary for cue in _SAME_ROUND_TURN_CUES)


class CommentaryGate:
    """持有实况解说全部闸门状态，并提供死亡代际、同轮去重与防抖的统一判定。"""

    def __init__(
        self,
        *,
        clock: Callable[[], int],
        lead_coordinator_provider: Callable[[], Any] = lambda: None,
    ) -> None:
        self._clock = clock
        self._get_lead_coordinator = lead_coordinator_provider
        self._logger = get_logger("StreamerAgent.CommentaryGate")
        # 同轮/短间隔防抖锚点：最近一笔已播报解说的轮次、语句、摘要与时刻
        self._last_commentary_round_id: str = ""
        self._last_commentary_utterance_id: str = ""
        self._last_commentary_summary: str = ""
        self._last_commentary_spoken_ms: Optional[int] = None
        self._last_commentary_anchor: Optional[RoundCommentaryAnchor] = None
        # 同轮去重代际号：每次释放同轮锚点（死亡转折、未送达、切主控、重置）单调递增，
        # 用于阻断在途解说（generate / dispatch / remember_round 挂起期间）事后锁死轮次
        self._commentary_dedup_epoch: int = 0
        # 死亡时间线代际号与最近死亡时刻：收到角色死亡事件时递增并记时刻，
        # 用于拦截生成于死前、尚未完成润色/出口的普通实况解说，杜绝死后时间倒流播报死前险情
        self._death_epoch: int = 0
        self._last_death_ms: int = 0
        # 记录近期未实际完播（dropped / failed）的 utterance_id，防止同步或在途抢跑导致刚丢弃的解说仍锁定同轮去重
        self._undelivered_utterance_ids: deque[str] = deque(maxlen=16)
        # 解说受理串行锁：避免短时间内两笔解说同时调 Replyer 撞词
        self._lock = asyncio.Lock()

    @property
    def last_commentary_round_id(self) -> str:
        """最近一笔已播报解说所属的游戏推理轮次号（只读观察，测试与诊断用）。"""
        return self._last_commentary_round_id

    @property
    def last_commentary_summary(self) -> str:
        """最近一笔已播报解说的原始要点摘要（只读观察）。"""
        return self._last_commentary_summary

    @property
    def last_commentary_spoken_ms(self) -> Optional[int]:
        """最近一笔已播报解说的出声时刻（毫秒；未播过为 None）。"""
        return self._last_commentary_spoken_ms

    def note_death(self, event_ts_ms: int) -> None:
        """记录一次角色死亡：递增死亡代际号并刷新最近死亡时刻。"""
        self._death_epoch += 1
        self._last_death_ms = max(self._last_death_ms, event_ts_ms)

    def clear_death_time(self) -> None:
        """仅清掉最近死亡时刻（换存档等"上一个存档的死亡与本场无关"场景），不动代际号。"""
        self._last_death_ms = 0

    def reset(self) -> None:
        """清空全部闸门锚点并推进去重代际号，供开播、下播及主控切换共用。"""
        self._commentary_dedup_epoch += 1
        self._last_commentary_round_id = ""
        self._last_commentary_utterance_id = ""
        self._last_commentary_summary = ""
        self._last_commentary_spoken_ms = None
        self._last_commentary_anchor = None
        self._undelivered_utterance_ids.clear()
        self._last_death_ms = 0

    def release_round(self, *, reason: str, game: str = "") -> None:
        """释放实况解说的同轮去重与短间隔防抖锚点（含协调器层同轮记录），允许后续补救或转折解说放行。"""
        # 无论本地锚点此刻是否已写，均递增代际号以阻断在途解说（generate / dispatch / remember_round 挂起期间）事后锁轮
        self._commentary_dedup_epoch += 1
        prev_round_id = self._last_commentary_round_id
        prev_utterance_id = self._last_commentary_utterance_id
        has_local = bool(
            prev_round_id
            or prev_utterance_id
            or self._last_commentary_summary
            or self._last_commentary_spoken_ms is not None
        )
        if has_local:
            self._logger.debug(
                f"释放实况解说同轮去重锚点（reason={reason}, round_id={prev_round_id!r}, "
                f"utterance_id={prev_utterance_id!r}）"
            )
            self._last_commentary_round_id = ""
            self._last_commentary_utterance_id = ""
            self._last_commentary_summary = ""
            self._last_commentary_spoken_ms = None
            self._last_commentary_anchor = None
        # 同步释放 LeadCoordinator 层的同轮去重记录，防止游戏侧再次提交同轮解说时被协调器前置门禁拦截
        release_fn = getattr(self._get_lead_coordinator(), "release_commentary_round", None)
        if callable(release_fn) and (prev_round_id or game):
            release_fn(game=game, round_id=prev_round_id)

    def note_undelivered_utterance(self, utterance_id: str, status: str) -> None:
        """播放队列直连回调：当该轮最近一次已派发解说语音被硬打断（dropped）或失败（failed）未实际完播时释放同轮去重。"""
        uid = (utterance_id or "").strip()
        if not uid:
            return
        if self._last_commentary_utterance_id and uid == self._last_commentary_utterance_id:
            self.release_round(reason=f"utterance_{status}")
            return
        # 记录未完播编号，防止 dispatch / remember_round 在途期间已丢弃/失败时仍误锁同轮去重；无关旧句绝不清现行锚点
        self._undelivered_utterance_ids.append(uid)

    @asynccontextmanager
    async def admit(self) -> AsyncIterator["CommentaryAdmission"]:
        """受理一笔解说：进锁前捕获死亡代际号，串行锁内发出受理凭据。

        锁保证同一时刻只有一笔解说在做闸门判定与调 Replyer；死亡代际号在
        进锁前捕获，等锁期间到达的死亡同样能被入口闸拦下。
        """
        entry_death_epoch = self._death_epoch
        async with self._lock:
            yield CommentaryAdmission(gate=self, entry_death_epoch=entry_death_epoch)


class CommentaryAdmission:
    """一笔解说从进闸到出声的受理凭据：全程比对同一份死亡/去重代际快照。"""

    def __init__(self, *, gate: CommentaryGate, entry_death_epoch: int) -> None:
        self._gate = gate
        self._entry_death_epoch = entry_death_epoch
        self._dedup_epoch_before = gate._commentary_dedup_epoch

    def stale_before_death(self, request_ts_ms: int) -> bool:
        """入口闸：解说生成于最近一次死亡之前，或等锁期间角色已死亡。"""
        gate = self._gate
        return gate._death_epoch != self._entry_death_epoch or (
            gate._last_death_ms > 0 and request_ts_ms > 0 and request_ts_ms < gate._last_death_ms
        )

    def died_since_entry(self) -> bool:
        """润色/出口各闸共用：进闸之后角色是否死亡过。"""
        return self._gate._death_epoch != self._entry_death_epoch

    def same_round_hit(self, req_round_id: str, req: CommentaryRequest) -> Tuple[bool, bool]:
        """同轮二连发判定：返回 (命中不可豁免的重复, 已按同轮高价值豁免放行)。"""
        gate = self._gate
        if not req_round_id or req_round_id != gate._last_commentary_round_id:
            return (False, False)
        anchor = gate._last_commentary_anchor or RoundCommentaryAnchor(
            round_id=req_round_id,
            summaries=[gate._last_commentary_summary] if gate._last_commentary_summary else [],
        )
        if should_exempt_same_round_commentary(req, anchor):
            return (False, True)
        return (True, False)

    def duplicate_recent_summary(self, summary: str, now_ms: int, min_interval_ms: int) -> bool:
        """短间隔重复摘要防抖：距上次出声不足最小间隔且摘要实质重复。"""
        gate = self._gate
        return (
            min_interval_ms > 0
            and gate._last_commentary_spoken_ms is not None
            and (now_ms - gate._last_commentary_spoken_ms) < min_interval_ms
            and commentary_summaries_duplicate(summary, gate._last_commentary_summary)
        )

    @property
    def last_spoken_ms(self) -> Optional[int]:
        """最近一笔已播报解说的出声时刻（防抖日志里换算间隔用）。"""
        return self._gate._last_commentary_spoken_ms

    def undelivered_in_flight(self, utterance_id: str) -> bool:
        """出声语句是否在在途期间已被判未完播；是则移出未完播记录并返回 True。"""
        undelivered = self._gate._undelivered_utterance_ids
        if utterance_id in undelivered:
            undelivered.remove(utterance_id)
            return True
        return False

    def dedup_epoch_changed(self) -> bool:
        """在途期间是否发生过同轮去重释放（死亡转折/主控切换/重置等）。"""
        return self._gate._commentary_dedup_epoch != self._dedup_epoch_before

    def notify_coordinator_round_released(self, *, game: str, round_id: str) -> None:
        """在途期间同轮去重已被释放时，同步通知协调器防止本句事后锁死轮次。"""
        release_fn = getattr(self._gate._get_lead_coordinator(), "release_commentary_round", None)
        if callable(release_fn):
            release_fn(game=game, round_id=round_id)

    def record_spoken(
        self,
        *,
        spoken_at_ms: int,
        summary: str,
        utterance_id: str,
        req: CommentaryRequest,
        used_normal_exempt: bool,
    ) -> None:
        """出声后落同轮/短间隔防抖锚点（仅解说不算出声时不得调用）。"""
        gate = self._gate
        gate._last_commentary_spoken_ms = spoken_at_ms
        gate._last_commentary_summary = summary
        gate._last_commentary_utterance_id = utterance_id
        req_round_id = (req.round_id or "").strip()
        if req_round_id:
            gate._last_commentary_round_id = req_round_id
            gate._last_commentary_anchor = record_spoken_commentary_anchor(
                gate._last_commentary_anchor,
                req,
                used_normal_exempt=used_normal_exempt,
            )
