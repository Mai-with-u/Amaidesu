"""场次状态：一场直播在生命周期中所处的档位（纯函数判定，非数据库表）。

场次行的原始列（结束时刻、整理完成时刻、重试次数、标已审时刻……）散落在
live_sessions 一行里，"这一场现在算什么状态"过去由展示层各算各的。本模块
把判定收敛为一个纯函数：仓储、读取模型、整理状态页都来问它，判定顺序只有
这一份。

状态全集（八档）：

- ``active``：进行中；
- ``residual``：异常退出留下的未结账场次（行存在但没有进行中的归属）；
- ``rehearsal``：彩排场，从不整理；
- ``settling``：已结束、还没整理完，自动重试尚未用尽（含排队、进行中、
  失败后等下次自动重试）；
- ``retries_exhausted``：整理自动重试用尽，等运营者在 WebUI 点「重新整理」；
- ``settled``：已整理完成；
- ``migration_marked``：升级前被 v24 迁移标成"已整理"（整理完成时刻等于
  结束时刻，从未真正整理）；
- ``reviewed``：已整理且运营者已标已审。

依赖方向：本模块只依赖同级的 session_kind，不 import 仓储与 Dashboard。
"""

from __future__ import annotations

from typing import Literal, Optional, Set, Tuple

from src.modules.types.session_kind import SESSION_KIND_REHEARSAL, SessionKind

SessionState = Literal[
    "active",
    "residual",
    "rehearsal",
    "settling",
    "retries_exhausted",
    "settled",
    "migration_marked",
    "reviewed",
]

SESSION_STATES: Tuple[SessionState, ...] = (
    "active",
    "residual",
    "rehearsal",
    "settling",
    "retries_exhausted",
    "settled",
    "migration_marked",
    "reviewed",
)

# 需要运营者处理的两档：整理重试用尽、异常退出未结账
NEEDS_ATTENTION_STATES: Tuple[SessionState, ...] = ("retries_exhausted", "residual")

# 下播整理的自动重试上限：用满后不再自动补跑，等运营者在 WebUI 点「重新整理」
# 把次数清零。整理执行器、仓储调度谓词与 WebUI 状态接口共用这一个数
MAX_SETTLE_ATTEMPTS = 3

# 列表页的聚合筛选项：八档状态之外，一次选中所有需要处理的两档
NEEDS_ATTENTION_FILTER = "needs_attention"

# 状态查询参数的合法取值（八档 + needs_attention 聚合项）
_STATE_FILTER_VALUES: Tuple[str, ...] = (*SESSION_STATES, NEEDS_ATTENTION_FILTER)


def derive_session_state(
    *,
    kind: SessionKind,
    ended_at_ms: Optional[int],
    is_active: bool,
    reviewed_at_ms: Optional[int],
    settled_at_ms: Optional[int],
    settle_attempts: int,
) -> SessionState:
    """按场次行的原始列判定状态。判定顺序即优先级，只在这里实现一次。"""
    if ended_at_ms is None:
        return "active" if is_active else "residual"
    if reviewed_at_ms is not None:
        return "reviewed"
    if kind == SESSION_KIND_REHEARSAL:
        return "rehearsal"
    if settled_at_ms is None:
        return "retries_exhausted" if settle_attempts >= MAX_SETTLE_ATTEMPTS else "settling"
    if settled_at_ms == ended_at_ms:
        return "migration_marked"
    return "settled"


def parse_session_state_filter(raw: Optional[str]) -> Optional[Set[SessionState]]:
    """把 ``state`` 查询参数解析成状态集合（筛选时逐行按集合判定）。

    ``needs_attention`` 展开为需要处理的两档；空串与 None 表示不按状态筛，
    返回 None。未知取值抛 ValueError，由调用方转成参数错误响应。
    """
    if raw is None or raw == "":
        return None
    value = raw.strip()
    if value == NEEDS_ATTENTION_FILTER:
        return set(NEEDS_ATTENTION_STATES)
    if value not in SESSION_STATES:
        raise ValueError(f"未知的状态筛选: {raw}")
    return {value}


__all__ = [
    "MAX_SETTLE_ATTEMPTS",
    "NEEDS_ATTENTION_FILTER",
    "NEEDS_ATTENTION_STATES",
    "SESSION_STATES",
    "SessionState",
    "derive_session_state",
    "parse_session_state_filter",
]
