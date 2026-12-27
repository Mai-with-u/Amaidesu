"""上下文预算：按模型窗口比例换算 token 预算与三条预算线。

预算由两方共同决定：窗口是模型属性（``[[llm_models]].context_window``），
用多大比例、上限多少是消费方 Agent 的策略。``max_tokens`` 设 0 表示不封顶，
预算直接等于窗口 × 比例，换模型窗口自动缩放。窗口未配置（0）时按保守的
128k 窗口换算——不知道模型能吃多少时，按上限发过去可能直接被拒收。

三条预算线的含义（都以预算为基准换算）：

- ``budget``：工作层的历史体积上限——历史涨到这里就得靠整理压回去，
  再往上就逼近窗口安全线；
- ``prepare``：提前整理线——越过这里就开始整理较早的旧记录，不等涨满预算；
- ``target``：整理后回落线——一次整理把工作层压回到这里，留出足够的追加空间，
  避免刚整理完又因几条新记录再整理一次。

"整理"指把较早的旧记录移出工作层、腾出的空间留给新记录，具体动作由消费方
实现：可按完整调用组把较早的组移进原文存档，模型按编号或关键词查询取回；
也可由后台把工作层最老的一段写成前情提要章，写好后的下一窗换上。
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, Field, model_validator

__all__ = ["BudgetLines", "ContextBudgetConfig", "UNKNOWN_WINDOW_TOKENS", "resolve_budget_lines"]

# 模型窗口未配置时假定的窗口：主流模型都不小于它，按它换算不会撞窗口
UNKNOWN_WINDOW_TOKENS = 128_000


class ContextBudgetConfig(BaseModel):
    """Agent 的上下文预算策略（嵌进各 Agent 的配置段，默认值由 Agent 各自给定）。"""

    window_ratio: float = Field(
        default=0.25,
        gt=0.0,
        le=1.0,
        title="窗口占比",
        description="预算占模型上下文窗口的比例；窗口未配置时按 128k 窗口换算",
    )
    max_tokens: int = Field(
        default=128_000,
        ge=0,
        title="预算上限",
        description="上下文预算的 token 上限（本地分词估算口径）；0 表示不封顶，预算按窗口比例",
    )
    prepare_ratio: float = Field(
        default=0.7,
        gt=0.0,
        le=1.0,
        title="提前整理线",
        description="超过预算的这一比例就开始整理较早的旧记录，不等涨满预算",
    )
    target_ratio: float = Field(
        default=0.4,
        gt=0.0,
        lt=1.0,
        title="整理后回落线",
        description="一次整理把工作层压回到预算的这一比例",
    )

    @model_validator(mode="after")
    def _check_order(self) -> "ContextBudgetConfig":
        """回落线必须低于提前整理线：否则一次整理刚把工作层压回回落线，就又越过提前线再次触发，整理连轴转。"""
        if self.target_ratio >= self.prepare_ratio:
            raise ValueError(
                f"target_ratio={self.target_ratio} 必须小于 prepare_ratio={self.prepare_ratio}："
                "整理后回落线不低于提前整理线时，刚整理完就会再次触发"
            )
        return self


@dataclass(frozen=True)
class BudgetLines:
    """一次请求装配时实际生效的三条预算线（token）。"""

    budget: int
    prepare: int
    target: int


def resolve_budget_lines(config: ContextBudgetConfig, window_tokens: int) -> BudgetLines:
    """按模型窗口与 Agent 策略算出本次生效的三条预算线。

    窗口每次装配现查：Dashboard 换了模型或改了窗口，下一次请求即按新窗口计。
    ``max_tokens`` 大于 0 时作为预算上限封顶；0 表示不封顶，预算只随窗口比例走。
    """
    window = window_tokens if window_tokens > 0 else UNKNOWN_WINDOW_TOKENS
    budget = int(window * config.window_ratio)
    if config.max_tokens > 0:
        budget = min(budget, config.max_tokens)
    return BudgetLines(
        budget=budget,
        prepare=int(budget * config.prepare_ratio),
        target=int(budget * config.target_ratio),
    )
