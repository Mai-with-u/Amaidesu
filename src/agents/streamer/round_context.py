"""主播 Agent 各行为簇模块共享的决策回合上下文变量与跨簇常量。

上下文变量以任务为隔离单位：每个决策回合在自己的任务里设值、跑完复位，
并发轮次各看各的。放在独立模块是为了让各簇模块引用同一份而不互相依赖
（组装点 streamer_agent.py 依赖各簇，簇之间不反向依赖）。
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Optional, Tuple

from .session_scope import ClosingSession

# LLM profile 用途名（与 [llm_profiles.<name>] 三层结构对齐；model.toml 必填 6 成员）
_PROFILE_PLANNER = "planner"
_PROFILE_REPLIER = "replier"
# 出声前核对器独立档：缺省引用与表达档相同的模型但不下发思考强度，用户可在 model.toml 换小模型
_PROFILE_VERIFIER = "verifier"

# 运营递话提醒队列上限（条）。满时拒收递话（receive_prompt 返回 False，
# REST 侧映射 409）——必达语义不允许静默挤掉旧条目。
_REMINDER_QUEUE_MAX = 5

# 收播道别那一轮正在结束的那一场（其余时候为 None）。只在道别那一轮自己的调用链里看得见：
# _execute_round 开头设上、跑完（含出错）复位。回复器读历史（reply 工具 → _read_history）与
# 回忆工具取场次类型都在这条调用链上（同一任务，或这一轮派生的任务——派生任务创建时复制上下文），
# 读得到这一场；下播瞬间并发的常规轮次、调试轮次、道别期间新开场次的回调各在自己的任务里，
# 读到的是 None，照常按进行中场次走。不挂在 Agent 实例上，正是为了不漏给这些并发轮次
_CLOSING_SESSION: ContextVar[Optional[ClosingSession]] = ContextVar("streamer_closing_session", default=None)

# 本轮开窗时所在场次的开播计数（开窗时没在直播、或这一轮是道别轮时为 None）。说完要出声前
# 拿它比对：开窗时的那一场已经下播（不在直播了，或已换成下一场），这句就作废——下播后只有
# 道别那一轮能开口。与 _CLOSING_SESSION 同理放在上下文变量里，并发的轮次各看各的
_ROUND_LIVE_EPOCH: ContextVar[Optional[int]] = ContextVar("streamer_round_live_epoch", default=None)

# 本轮弹幕批里可获得"回礼豁免"的观众昵称（_execute_round 开头设上、跑完复位）：供出声前欢迎去重
# 识别本轮正在回复的观众，避免对刚被欢迎后发问候弹幕的观众正常回礼时被误剥首句；
# 提取口径见 decision_loop._reply_exempt_name_of（进房通知不豁免，普通弹幕仅问候/报到类豁免，
# 问候/报到判定的词表与规则属主在 name_mentions）
_ROUND_BATCH_NAMES: ContextVar[Tuple[str, ...]] = ContextVar("streamer_round_batch_names", default=())

# 结束工具登记的"本轮收场后结束"请求（轮内私有：_execute_round 开头清零、轮尾消费后随 token
# 复位）。结束工具的回调在本轮自己的任务上下文里执行，只有发起那一轮的轮尾读得到——并发的
# 常规轮次读不到，不会抢在收尾轮之前消费（实例属性形态曾有这个跨轮竞态）
_ROUND_WRAPUP_END_REQUESTED: ContextVar[bool] = ContextVar("streamer_round_wrapup_end_requested", default=False)
