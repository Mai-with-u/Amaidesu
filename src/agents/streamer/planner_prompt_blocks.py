"""提示词区块：Planner 系统提示词与各区块（玩法段、老梗栏、边界栏、记忆摘要）的渲染。

从 planner.py 拆出的提示词区块簇（PromptBlocks）：系统提示词整体渲染 +
注册就绪检查（工具注册了才在文案里点名它）。工具清单与主控状态查询经
构造器注入（来源是 ReferenceAssembler 的同名方法），方法逻辑与拆分前逐字一致。
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Tuple

from src.agents.streamer.persona_rules import boundaries_line
from src.modules.agents.control import PROVIDER_NAME as FRAMEWORK_PROVIDER
from src.modules.logging import get_logger


#: 社交事实工具的全名：注册了才在提示词里点名它（作废条款与主动窗行动选项）
SOCIAL_FACT_TOOL_NAME: str = "streamer_social_fact"
#: 场内记忆更正工具的全名：主动窗行动选项里只在注册时列出
MEMORY_CORRECT_TOOL_NAME: str = "streamer_memory_correct"
#: 形象动作工具的全名：注册了才在主动窗行动选项与无游戏玩法段里点名它（皮套平台名单为空时不注册）
AVATAR_ACT_TOOL_NAME: str = "avatar_act"

#: 作废条款里"记一条取代旧行的社交事实"那一步（模板变量 social_fact_step；工具没注册时为空串）
_SOCIAL_FACT_RETRACTION_STEP: str = (
    "若依据是本场游戏公屏里玩家说的话，再用 `streamer_social_fact` 把作废记成一条新事实，取代旧的那一行"
    "（观众弹幕的话不直接写跨场社交事实）。"
)


class PromptBlocks:
    """系统提示词渲染器：人设、行为准则、玩法段、老梗栏、边界栏与记忆摘要的装配与注册就绪检查。"""

    #: Planner 专用系统提示词模板名（零表达人设注入）
    TEMPLATE_NAME: str = "amaidesu_planner_react"
    #: 委派型游戏守则模板名：有能接收委派的 Agent 时追加进【当前游戏的玩法】
    DELEGATE_RULES_TEMPLATE: str = "amaidesu_planner_delegate_rules"
    #: 没有任何游戏工具清单时的玩法段基础句：明说舞台杂谈语境，模型不对不存在的游戏工具硬凑动作
    NO_GAME_RULES: str = (
        "当前没有启用任何游戏（舞台杂谈模式）：她在镜头前用虚拟形象和观众面对面聊天，没有游戏工具可用，"
        "不要安排她在游戏里动手，下文涉及游戏内行动、现场速览、背包与建筑的规则本场不适用；"
        "让她专心陪观众聊天。"
    )
    #: 无游戏玩法段的形象动作分句：avatar_act 注册了才追加
    NO_GAME_AVATAR_CLAUSE: str = "可配合情绪与偶尔的 avatar_act 肢体动作。"

    def __init__(
        self,
        *,
        prompt_service: Any,
        tool_registry: Any,
        behavior_style: str,
        personality: str,
        bot_name: str,
        boundaries: str,
        inside_jokes: str,
        persona_profile: str,
        brief_provider: Optional[Callable[[], str]],
        visible_guides: Callable[[], List[Tuple[str, str]]],
        active_game_lead_agent: Callable[[], Optional[str]],
        non_game_guide_providers: Tuple[str, ...],
    ) -> None:
        """装配渲染所需的显式依赖；工具清单与主控状态查询由 Planner 接线到参考装配模块。"""
        self._prompt_service = prompt_service
        self._tool_registry = tool_registry
        self._behavior_style = behavior_style or ""
        self._bot_name = bot_name or "麦麦"
        self._personality = personality or ""
        self._boundaries = boundaries or ""
        self._inside_jokes = inside_jokes or ""
        self._persona_profile = (persona_profile or "").strip()
        self._brief_provider = brief_provider
        self._visible_guides = visible_guides
        self._active_game_lead_agent = active_game_lead_agent
        self._NON_GAME_GUIDE_PROVIDERS = non_game_guide_providers
        self.logger = get_logger("Planner")

    def _render_system_prompt(self) -> Tuple[Optional[str], Optional[str]]:
        """渲染 ReAct 系统提示词，返回（提示词文本, 失败原因）。

        成功时失败原因为 None；失败时提示词为 None，失败原因随 outcome.error
        写进决策事件（本回合按 prompt_render_failed 静默收场）。
        """
        behavior_style_render = self._behavior_style or "（未配置行动准则，请依据直播间态势与对话历史自行决策）"
        # 人设是全程不变的稳定段，放系统提示词里吃前缀缓存；没配性格时如实说明，不编一个
        personality_render = self._personality or "（未配置性格描述，按直播间里她说过的话揣摩）"
        try:
            return (
                self._prompt_service.render(
                    self.TEMPLATE_NAME,
                    bot_name=self._bot_name,
                    personality=personality_render,
                    behavior_style=behavior_style_render,
                    boundaries_rule=self._boundaries_rule(),
                    inside_jokes=self._inside_jokes_block(),
                    game_rules=self._render_game_rules(),
                    social_fact_step=_SOCIAL_FACT_RETRACTION_STEP if self._social_fact_tool_ready() else "",
                ),
                None,
            )
        except Exception as e:
            self.logger.exception(f"渲染 Planner 系统提示词失败: {e}")
            return None, f"prompt_render_failed: {e}"

    def _social_fact_tool_ready(self) -> bool:
        """社交事实工具注册了没有：提示词里点名它的两处（作废条款、主动窗行动选项）只在注册时出现。"""
        return self._tool_registry is not None and self._tool_registry.has(SOCIAL_FACT_TOOL_NAME)

    def _memory_correct_tool_ready(self) -> bool:
        """场内记忆更正工具注册了没有：主动窗行动选项里只在注册时列出。"""
        return self._tool_registry is not None and self._tool_registry.has(MEMORY_CORRECT_TOOL_NAME)

    def _avatar_act_tool_ready(self) -> bool:
        """形象动作工具注册了没有：主动窗行动选项与无游戏玩法段里只在注册时点名它。"""
        return self._tool_registry is not None and self._tool_registry.has(AVATAR_ACT_TOOL_NAME)

    def _no_game_rules(self) -> str:
        """无游戏玩法段：基础句 + avatar_act 注册了才追加的形象动作分句。"""
        if self._avatar_act_tool_ready():
            return self.NO_GAME_RULES + self.NO_GAME_AVATAR_CLAUSE
        return self.NO_GAME_RULES

    def _inside_jokes_block(self) -> str:
        """人物设定档案与老梗栏渲染：都放进「她是谁」一节，整场不随表变化，与人设一起吃前缀缓存。"""
        blocks: List[str] = []
        if self._persona_profile:
            blocks.append(
                f"{self._persona_profile}\n\n"
                "（以上设定档案是她自己的真实底子：自我介绍环节、相关话头展开、或观众问起她的来历/外形/身份时"
                "自然拿来聊；平时聊别的事时不硬扯设定词。）"
            )
        text = self._inside_jokes.strip()
        if text:
            blocks.append("## 直播间老梗（运营者写的；观众提起时才接，别自己翻出来，冷场时也别拿来凑话）\n" + text)
        return "\n\n".join(blocks)

    def _boundaries_rule(self) -> str:
        """「她是谁」一节末尾、AI 声明之后的边界栏一行（带前导空行）；人设里没写时为空串。

        观众刷屏哄她许诺（"下次线下见""以后都叫你老公"）时，房管写发言要点也得替她守住：
        人设里列了她不答应的事，就在 AI 声明旁边多一行"不答应的事：…"，并提醒发言要点里
        别替她答应、碰到就让她婉拒。措辞与多行折成一行的规则归 persona_rules，三条说话
        通路同源；没写（空串或只有空白）时整行省略，模板里不留空行。AI 声明写死在模板里，
        不受这里影响。
        """
        line = boundaries_line(self._boundaries)
        return f"\n\n{line}（发言要点里别替她答应这些事，碰到就让她婉拒）" if line else ""

    def _brief_text(self) -> str:
        """系统提示词末尾的记忆摘要（每决策回合按台账快照重渲；表没变时逐字节相同），没有可记的事时为空串。"""
        if self._brief_provider is None:
            return ""
        try:
            return (self._brief_provider() or "").strip()
        except Exception as exc:
            # 记忆摘要读不到只省这一段，不挡决策
            self.logger.warning(f"读取记忆摘要失败，本场系统提示词省略记忆摘要: {exc}", exc=True)
            return ""

    def _render_game_rules(self) -> str:
        """拼装【当前游戏的玩法】：各工具清单的使用说明 + 委派型游戏的守则。

        说明来自注册表里对主播可见的各工具清单（每个游戏 Agent 自己说这款游戏是
        委派型还是遥控型、该调哪些工具）；框架的委派工具清单只在有能接收委派的
        Agent 时才给说明，这时再追加委派型游戏的完整守则（开始做事、补充要求、
        完成口径）。没有任何游戏说明时明说舞台杂谈模式，仍保留形象等非游戏说明。
        """
        guides = self._visible_guides()
        has_game = any(provider not in self._NON_GAME_GUIDE_PROVIDERS for provider, _text in guides)
        lines: List[str] = []
        if not has_game:
            lines.append(self._no_game_rules())
        lines.extend(f"- {text}" for _provider, text in guides)
        # 游戏自主主控态下 framework guide 已切换为观众建议说明，不再追加委派强杀守则
        if self._active_game_lead_agent() is None and any(provider == FRAMEWORK_PROVIDER for provider, _text in guides):
            lines.append(self._prompt_service.render(self.DELEGATE_RULES_TEMPLATE))
        return "\n".join(lines)
