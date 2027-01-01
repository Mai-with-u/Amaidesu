"""主播回复器：按复古提示词格式生成纯文本台词。

system 只放稳定的两块：人设块（名字、直播身份、性格、说话风格、口吻示例）在前、占大头，
提炼过的直播说话规矩在后；整段每轮逐字一致，请求前缀缓存靠它命中。
user 是一条：她更早说过、聊天记录里已经看不到的几句，最近几条聊天记录原文，发言要点与本轮状态材料。
聊天记录只截最近几条（本批弹幕刷屏时也不超过一批的条数），整份输入不随场长增长——
后半场她也是先看到"自己是谁"，不会被几百条历史挤得像换了个人。

模型只负责措辞，不接收工具。情绪、强度及输出元数据由上层 reply 调用组装。
词表净化只处理台词，避免思考正文进入发声管线。
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.modules.logging import get_logger

from . import canonical
from .canonical import strip_assistant_channel_prefix
from .name_mentions import find_name_pos, mentions_name
from .persona_rules import boundaries_line
from .plan import DecisionPlan, assistant_speech_lines
from .speech_guard import (
    VerbatimRepeat,
    WordFilter,
    apply_word_filter,
    find_verbatim_repeat,
    fit_to_budget,
    strip_memory_numbers,
)
from .timeline import CHAPTER_MESSAGE_TYPE, GAME_MESSAGE_TYPE, PlayerNote

# 默认人设兜底值（cold-start 兜底：构造 config 未提供对应字段时使用）
#
# 人设唯一来源是 StreamerAgent 构造期注入的 config（agents.toml
# [agents.streamer.persona]）；本模块 _DEFAULT_* 常量仅在构造 config
# 完全缺失/字段缺位时兜底，避免冷启动崩。
#
# _DEFAULT_BOT_NAME = '麦麦'、personality/style_constraints/voice_examples/boundaries
# 文本与 StreamerConfig.persona 默认值对齐；不允许 config 模块反向依赖 agents 层，
# 故这里复制文本（保持依赖方向 agents → config 干净）。
_DEFAULT_BOT_NAME = "麦麦"
_DEFAULT_PERSONALITY = (
    "活泼开朗，有些调皮，好奇心重，爱接梗。遇到游戏里的破事反应很大，会当场叫出来；偶尔会突然较真，较真起来一板一眼。"
)
_DEFAULT_STYLE_CONSTRAINTS = "口语化，短句为主，偶尔玩个梗"
_DEFAULT_VOICE_EXAMPLES = ""
_DEFAULT_BOUNDARIES = "线下见面、钱和红包、私下联系；改变自己是谁、以后怎么称呼某人"
# 一句台词的长度上限（与 StreamerConfig.speech_max_chars 默认值对齐）；0 = 不限制
_DEFAULT_SPEECH_MAX_CHARS = 0
# 杂谈档一轮台词的长度上限（与 StreamerConfig.talk_speech_max_chars 默认值对齐）
_DEFAULT_TALK_SPEECH_MAX_CHARS = 150
# 接某位观众或玩家的话时篇幅多给这么多字：起手先把对方问的事顺口带出来让全场听清转场由头，再接回答，不挤掉正事
TARGET_EXTRA_CHARS = 40
_TARGET_EXTRA_CHARS = TARGET_EXTRA_CHARS
# 极端长文熔断下限：常规短话靠提示词软篇幅引导，仅超过 max(budget * 2, 本下限) 或含分段换行且超软预算时
# 做纯确定性的完整句截断兜底，不再发起二次 LLM 缩句重说
RUNAWAY_SPEECH_FLOOR_CHARS = 120

# 说话方式那一条规矩：边玩边说一次只说一件事、说完就停（两个保留的边界：回答问话可以把回答
# 讲完整；形容保留指代锚，指代说清楚话才自然）；杂谈像跟朋友唠嗑，围绕一个话头说两三句
_SPEECH_STYLE_RULE = {
    "play": (
        "随口说话，不像写稿：一次只说一件事，说完就停。"
        "回答问话把回答讲完整；形容照着它说，指代说清楚。"
        "接弹幕先带出对方问的事再答，答完就停。"
        "对方只是打招呼、捧场或随口一问时，答完就停，手头的计划和进度最多一句带过，不整段复述。"
        "台词是当场说出口的话，停顿用逗号和句号就够了。"
    ),
    "talk": (
        "像真人主播跟朋友唠嗑，不像写稿：围绕这一个话头自然说两三句，把细节或你觉得好玩的地方讲出来，说完自然停住。"
    ),
}
# 每轮回复要求里的篇幅节奏
_PACE_RULE = {
    "play": "多数话就一句，",
    "talk": "这一轮围绕一个话头说两三个短句，有起头、有细节、有你自己的反应，",
}
# 游戏专属的规矩与要求：没启用游戏时整条省略，纯杂谈场不出现游戏用语。
# 措辞总长受系统提示词预算约束（人设占比下限 + 输入上限），加句前先跑预算测试。
_GAME_RULE_LINE = (
    "- 干活的是自己，用第一人称；游戏里的行动和处境都是自己的经历，以自己为主体。"
    "同伴听不见直播，提他们用第三人称。"
    "观众看到的世界里只有自己一个人，说出来都是自己的动作或打算，不能让人听出还有第二个行动者。\n"
)
_GAME_HEADING = "\n\n## 游戏里刚有人说的话\n\n"
_GAME_TURN_RULES = (
    "游戏里有人搭话时，按游戏聊天和发言要点说，别当成观众弹幕或冷场。\n"
    "不念原始游戏状态读数（如血量、坐标、倒计时或零散库存计数），用处境口语带过；"
    "但物品、设备与机关自带型号或规格的专有名称必须原样保留，不要改写或换算其中的数字；"
    "观众主动问起或数字本身构成笑点与剧情时可照实说。\n"
)
# 游戏实况解说专用边界：游戏侧已把原始读数压成现场要点，回复器只按要点自然口播，
# 原样保留专有规格名不做二次数字改译，如实保留归属与主线打算、向同伴的报备信息；
# 否定/时态保真与面向直播间观众的第三人称转述由输入模板的每轮要求统一承载，这里不再重复
_COMMENTARY_GAME_TURN_RULES = (
    "发言要点里写到的物品、设备与机关专有名称（包括自带型号或规格的写法）必须原样保留，不要改写或换算其中的数字；"
    "如实保留归属，同伴协助过的成果不说成独自完成；"
    "要点里带出的主线打算或向同伴的报备信息要一并保留，不要顺手裁掉；"
    "只按这条现场要点用自然口语讲给观众听，不额外发挥。\n"
)
# 解说推测段（发言要点 speculation 字段非空时才拼进输入）的转述规则：猜想跟着要点一并讲出，
# 且保持还没确认的口气、不当已查证的结论讲；推测为空时整段不渲染，输入里也不出现 speculation 字样
_COMMENTARY_SPECULATION_RULE = (
    "这是你还没查证的猜想，要跟着这条要点一并讲出来，不要顺手裁掉；讲到它时保持还没确认的口气，不当已经查证的结论讲"
)
# 聊天记录只带最近这么多条原文（与 StreamerConfig.replier_history_items 默认值对齐）；0 = 带整份历史
_DEFAULT_HISTORY_ITEMS = 14

# "更早一点你说过的话"最多从这么多句里挑：与本回合历史同一份语料，取最近的几句，
# 让她开口前看清哪些话刚说过（聊天记录里已经看得到的那几句不重复列）
_RECENT_SPEECH_LINES = 6
# 这一段的保底行数：游戏聊天与玩家条目把预算挤光时也至少留两句——她刚说过的话是
# 防逐字复读的唯一原料，最忙的窗口（玩家连续在游戏公屏说话、游戏事件刷屏）恰恰是
# 复读风险最高的窗口，那一段不能被挤没了
_RECENT_SPEECH_FLOOR = 2

# 单列她更早说过的话时用的小标题：这几句都滑出了聊天记录，比下面的记录早，标题点明时间，
# 免得她以为这些话是接在最新弹幕后面说的
_RECENT_SPEECH_HEADING = "## 更早一点你说过的话（比下面的聊天记录早）"

# 游戏里最近找她的人那一段的标题：谁说的话、谁做的事以这一段为准
_GAME_PEOPLE_HEADING = "## 游戏里最近找你的人（谁说的、谁做的以此为准）"
# 玩家条目整段至多几条（最近的）、较早条目的正文至多几个字：满批时整份输入只剩个位数 token 的余量。
# 本回合刚在游戏公屏说的话（游戏聊天里也有）从游戏聊天那一段拿掉；其中她要接的那一句（回应对象说的，
# 没有回应对象时是最新的一句）给得长一些，同窗别的玩家说的和较早条目一样截短——几位玩家同窗各说
# 一句长话时，全文照给会让满批超预算
_PEOPLE_LINES_MAX = 3
_PEOPLE_NOTE_MAX_CHARS = 18
_PEOPLE_FRESH_MAX_CHARS = 40
# 游戏聊天一段：有玩家条目时，没进条目的游戏公屏话（条目只留最近 3 条，多出来的、认不出是谁的）只报句数——
# 满批加三条玩家条目时整份输入贴近上限；没有玩家条目时留最近几句、每句截短，并和"更早一点你说过
# 的话"合计至多 :data:`_RECENT_SPEECH_LINES` 行（游戏聊天占几行，她更早说过的话就少几行，
# 她的原话另有 :data:`_RECENT_SPEECH_FLOOR` 行保底，由输入上限里的固定占位承担）
_GAME_CHAT_LINES_MAX = 3
_GAME_CHAT_LINE_MAX_CHARS = 30
# 她已经回应过的条目：正文截得更短、行尾标"已接过"，她知道这件事接过了，换话题时不再谢一遍
_PEOPLE_ANSWERED_MAX_CHARS = 10
_ANSWERED_MARK = "（已接过）"
# 有玩家条目时，玩家条目和"更早一点你说过的话"合计至多几行：玩家条目优先（同一位玩家送礼、跳、
# 开口三件事要一起在），她更早说过的话用剩下的行数，但保底留 _RECENT_SPEECH_FLOOR 行；
# 没有玩家条目时那一段照常（游戏聊天占几行让几行，同样不破保底）
_PEOPLE_AND_SPEECH_LINES = 3

# 发言要点里没有特定回应对象时的 target 写法（Planner 没填，或填的消息 ID 查不到原话）
_NO_TARGET = "（无特定目标，面向全体观众）"

# 游戏记录条目（游戏里程碑、长汇报）进聊天记录时正文最多留这么多字：
# 她只需要知道游戏里出了什么事，汇报全文会把十几条记录的预算吃掉一大半
_GAME_NOTE_MAX_CHARS = 80

# 复古消息布局：稳定人设放进 system，历史与本轮要求合并进单条 user。
_REPLIER_SYSTEM_TEMPLATE = "amaidesu_replier_system"
_REPLIER_TEMPLATE = "amaidesu_replier"

# Replier 绑定的 LLM profile（封闭六成员之一）。绑定由代码显式声明，
# 配置不承载绑定、无静默兜底——回复器固定走 replier 档位。
REPLIER_PROFILE = "replier"

# 断网类失败（全部端点连不上）判死前的重试默认值：连接类故障多为几十秒内自愈的网络抖动，
# 间隔拉到抖动典型时长之上、轮数有界（默认总窗口约 90 秒）；余额/鉴权类故障重试无意义，
# 不走此路径。不进配置 Schema——没有真实调参需求前保持构造参数注入（测试传 0 免真实等待）
_UNREACHABLE_RETRY_INTERVAL_S = 15.0
_UNREACHABLE_MAX_RETRIES = 6


@dataclass(frozen=True)
class _DialogueEntry:
    """聊天记录里的一条（历史行或本批弹幕，经 canonical 同形序列化）。

    ``content`` 是 canonical 原文（观众行带 ``[id:…]`` 后缀），只用来判断本批弹幕
    是否已在记录里；渲染给模型时再去掉消息 ID 标签。
    """

    role: str
    content: str
    message_id: str
    message_type: str


class _SeenMessages:
    """判断一条本批弹幕是否已经出现在某段聊天记录里。

    有消息 ID 时按 ID 精确匹配；没有 ID 时按 canonical 原文逐条计数匹配——两条同文
    无 ID 的弹幕各占一个名额，不会被合并成一条。
    """

    def __init__(self, entries: Sequence[_DialogueEntry]) -> None:
        self._texts: Counter[Tuple[str, str]] = Counter((entry.role, entry.content) for entry in entries)
        self._ids = {entry.message_id for entry in entries if entry.role == "user" and entry.message_id}

    def claim(self, entry: _DialogueEntry) -> bool:
        """这条弹幕已在记录里就返回 True（无 ID 的同文名额随之用掉一个）。"""
        if entry.message_id and entry.message_id in self._ids:
            return True
        key = (entry.role, entry.content)
        if self._texts[key] > 0:
            self._texts[key] -= 1
            return True
        return False

    def remember(self, entry: _DialogueEntry) -> None:
        """刚补进记录的弹幕记下 ID：同一批里同 ID 的重复投递只补一次。"""
        if entry.message_id:
            self._ids.add(entry.message_id)


@dataclass(frozen=True)
class CommentaryNameGuard:
    """解说通路的同伴称呼保护参数：上层（实况解说调用方）只提供名单与活跃同伴事实，
    张冠李戴检测与重试决策由 Replier 的解说通路统一执行。

    ``summary`` 是本轮实况解说要点原文（判定"谁在要点里"用）；
    ``speculation`` 是随要点附带的推测文本（同样参与"谁在要点里"判定，空串表示本条无推测）；
    ``mentioned_names`` 是要点涉及的同伴称呼名单（名字来源由调用方解析好）；
    ``name_aliases`` 是各同伴已登记熟人别名表（原账号名 → 别名列表）；
    ``players_by_key`` 是当前活跃游戏同伴的按键分组名单（识别"错叫成另一位同伴"需要全名单）。
    """

    summary: str = ""
    speculation: str = ""
    mentioned_names: Tuple[str, ...] = ()
    name_aliases: Mapping[str, Sequence[str]] = field(default_factory=dict)
    players_by_key: Mapping[str, Sequence[Any]] = field(default_factory=dict)


class Replier:
    """消费决策与对话上下文，只生成台词，不决定情绪或调用工具。"""

    def __init__(
        self,
        config: Dict[str, Any],
        llm_service: Any,
        prompt_service: Any,
        word_filter: Optional["WordFilter"] = None,
        unreachable_retry_interval_s: float = _UNREACHABLE_RETRY_INTERVAL_S,
        unreachable_max_retries: int = _UNREACHABLE_MAX_RETRIES,
    ) -> None:
        """初始化 Replier。

        Args:
            config: 配置字典（兼容 StreamerConfig 的子集字段），读取人设
                    bot_name / personality / style_constraints / voice_examples / boundaries
                    （由 StreamerAgent 构造期从 [agents.streamer.persona] 注入）、
                    speech_max_chars（一句台词的字数上限）与 history_items
                    （聊天记录带最近几条原文，0 = 带整份历史）；
                    LLM profile 绑定不读配置，固定 REPLIER_PROFILE 常量。
            llm_service: LLM 管理器（使用 profile 指定的高质量客户端）。
            prompt_service: 提示词管理器（渲染 amaidesu_replier_system /
                    amaidesu_replier 两个模板，分别承载 system 稳定段与本轮变化段）。
            word_filter: 敏感词过滤器（输出端净化入口；None 表示不净化）。
            unreachable_retry_interval_s: 断网类失败（全部端点连不上）重试前等待的秒数；
                    0 表示立即重试（测试用）。
            unreachable_max_retries: 断网类失败在 silent 降级前的最多重试轮数；
                    余额/鉴权等其他故障类型不重试。
        """
        self._config: Dict[str, Any] = config or {}
        # LLM profile 绑定是模块级显式常量（REPLIER_PROFILE），不读配置、无兜底；
        # 保留为实例属性以兼容日志输出（仅展示用）。
        self.profile: str = REPLIER_PROFILE
        self._bot_name: str = self._config.get("bot_name", _DEFAULT_BOT_NAME)
        self._personality: str = self._config.get("personality", _DEFAULT_PERSONALITY)
        self._speech_max_chars: int = int(self._config.get("speech_max_chars", _DEFAULT_SPEECH_MAX_CHARS))
        self._talk_speech_max_chars: int = int(
            self._config.get("talk_speech_max_chars", _DEFAULT_TALK_SPEECH_MAX_CHARS)
        )
        # 结构化人物设定档案（本地文件渲染出的整段，末尾已带 talk/profile.py 渲染器附的守则）：
        # 整场静态，拼在"你是谁"末尾吃前缀缓存
        profile_text = str(self._config.get("persona_profile", "") or "").strip()
        self._persona_profile_section: str = f"\n\n{profile_text}" if profile_text else ""
        # 有没有启用游戏：支持布尔值或无参查询回调（运行期随工具表装配态动态生效）
        raw_has_game = self._config.get("has_game", True)
        self._has_game_source: Any = raw_has_game if callable(raw_has_game) else bool(raw_has_game)
        self._history_items: int = max(0, int(self._config.get("history_items", _DEFAULT_HISTORY_ITEMS)))
        # 人设块与规矩块里的可选段在构造期一次渲染好：人设整场不变，system 每轮逐字一致
        self._style_section: str = _style_section(self._config.get("style_constraints", _DEFAULT_STYLE_CONSTRAINTS))
        self._voice_examples_section: str = _voice_examples_section(
            self._config.get("voice_examples", _DEFAULT_VOICE_EXAMPLES)
        )
        self._boundaries_rule: str = _boundaries_rule(self._config.get("boundaries", _DEFAULT_BOUNDARIES))

        self._llm_service = llm_service
        self._prompt_service = prompt_service
        self._word_filter = word_filter
        # 断网类失败判死前重试的间隔与轮数：构造注入（测试传 0 免真实等待），不读配置
        self._unreachable_retry_interval_s: float = max(0.0, float(unreachable_retry_interval_s))
        self._unreachable_max_retries: int = max(0, int(unreachable_max_retries))
        self.logger = get_logger("Replier")

    async def generate(
        self,
        plan: DecisionPlan,
        batch: List[Any],
        history: Optional[List[Any]] = None,
        rundown: Optional[str] = None,
        on_delta: Optional[Any] = None,
        game_chat: Optional[List[str]] = None,
        state_facts: str = "",
        recent_speeches: Optional[Sequence[str]] = None,
        remembered: str = "",
        game_people: Sequence[PlayerNote] = (),
        reply_to: str = "",
        speech_mode: str = "play",
        target_familiarity: str = "",
        keep_names: Sequence[str] = (),
        name_aliases: Optional[Mapping[str, Sequence[str]]] = None,
        commentary: bool = False,
        name_guard: Optional[CommentaryNameGuard] = None,
    ) -> Optional[Dict[str, Any]]:
        """按一条 system 与一条 user 的复古布局请求纯文本台词。

        ``speech_mode`` 是本轮说话档位：``play`` 边玩边说（一轮一事，上限 ``speech_max_chars``），
        ``talk`` 杂谈唠嗑（两三句，上限 ``talk_speech_max_chars``）；接某位观众或玩家的话时
        两档上限都多给一点，开头的称呼或接话钩子不能被删减挤掉。

        ``history`` 传整场对话（时间线投影）：要回应的那条原话按整份历史查，
        聊天记录只截最近 ``history_items`` 条原文。``recent_speeches`` 是她已经
        说过的台词（旧→新，与发言闸同一份语料），最近几句里聊天记录看不到的，
        单列在聊天记录前面（"更早一点你说过的话"）。
        游戏聊天、目标原文与流程单保持可见；不发送 tools 或 JSON 输出约束。
        ``state_facts`` 是状态跃迁事实块（客观事实底稿，规则式提取器产出），
        以"当前状态（客观事实）"分节进 user；空串时占位为"（无）"。
        ``game_people`` 是最近几分钟游戏里玩家找她的条目，``reply_to`` 是这一句回应的玩家名
        （没有特定玩家时为空），台词据此把话和举动归到对的人头上。
        ``name_guard`` 是解说通路的同伴称呼保护参数（见 :class:`CommentaryNameGuard`）：
        传入时台词出口前做张冠李戴检测，误叫成另一位活跃同伴时隔绝近期口播重调一次纠偏，
        重试仍错则返回带 ``name_guard_dropped`` 标记的空台词结果，由上层翻译成丢弃回执。
        返回台词与请求历史指针，供上层组装发声数据；失败或空台词返回 None。
        """
        # 防御：Planner 已裁决 should_reply=True 才会进入此处；False 直接放弃。
        if not plan.should_reply:
            self.logger.debug("DecisionPlan.should_reply=False，Replier 跳过生成")
            return None

        mode = "talk" if speech_mode == "talk" else "play"
        # 付费事件（礼物/醒目留言/上舰）自带观众昵称，连同显式传入的 keep_names 一并列为必填观众称呼，
        # 保证初稿、熔断截断与复读重说均保留观众昵称且绝不走游戏同伴模板
        paid_names = _paid_viewer_names(batch)
        explicit_keep_names = _collect_keep_names("", [*keep_names, *paid_names])
        # 汇总本轮必须硬保的观众/玩家称呼（支持多位进房观众合并称呼如 "A、B" 与显式 keep_names）
        required_names = _collect_keep_names(reply_to, explicit_keep_names)
        # 归一化目标用户已登记别名表：初稿或截断后若已用任一别名点名，不再句首机械补拼原账号名；
        # 解说通路传入 name_guard 时别名表以保护参数携带的为准（调用方不再单独传 name_aliases）
        normalized_aliases = _normalize_name_aliases(
            name_guard.name_aliases if name_guard is not None else name_aliases
        )
        has_target = bool(plan.target or reply_to or required_names)
        budget = self._budget_for(mode, has_target=has_target)
        system_prompt = self._render_system_prompt(mode)
        turn_input = self._render_turn_input(
            plan,
            batch,
            rundown,
            history=history,
            game_chat=game_chat,
            state_facts=state_facts,
            recent_speeches=recent_speeches,
            remembered=remembered,
            game_people=game_people,
            reply_to=reply_to,
            mode=mode,
            budget=budget,
            target_familiarity=target_familiarity,
            keep_names=explicit_keep_names,
            commentary=commentary,
        )

        draft = await self._generate_and_guard_draft(
            system_prompt=system_prompt,
            turn_input=turn_input,
            budget=budget,
            required_names=required_names,
            explicit_keep_names=explicit_keep_names,
            normalized_aliases=normalized_aliases,
            recent_speeches=recent_speeches,
            history=history,
            on_delta=on_delta,
        )
        if draft is None:
            return None
        speech, request_id = draft

        # 解说通路同伴称呼保护：初稿若漏叫要点涉及的同伴、反而错叫成另一位活跃同伴，
        # 隔绝近期口播上下文并强调准确称呼后重调一次纠偏；重试仍错则整句安全丢弃
        # （name_guard_dropped 标记由上层翻译成具体丢弃回执原因）
        if name_guard is not None:
            misattributed = _find_misattributed_players(
                speech,
                name_guard.summary,
                name_guard.mentioned_names,
                name_guard.name_aliases,
                name_guard.players_by_key,
                speculation=name_guard.speculation,
            )
            if misattributed:
                self.logger.warning(
                    f"解说台词疑将同伴称呼张冠李戴（要点涉及 {list(name_guard.mentioned_names)}，"
                    f"台词误提 {misattributed}），隔绝近期口播上下文重调纠偏"
                )
                retry_plan = plan.model_copy(
                    update={
                        "reply_guidance": (
                            f"{plan.reply_guidance}；注意准确叫出要点涉及的游戏同伴"
                            f"（{'、'.join(name_guard.mentioned_names)}），不要套用近期别的同伴名称"
                        )
                    }
                )
                retry_turn_input = self._render_turn_input(
                    retry_plan,
                    batch,
                    rundown,
                    history=[],
                    game_chat=game_chat,
                    state_facts=state_facts,
                    recent_speeches=(),
                    remembered=remembered,
                    game_people=game_people,
                    reply_to=reply_to,
                    mode=mode,
                    budget=budget,
                    target_familiarity=target_familiarity,
                    keep_names=explicit_keep_names,
                    commentary=commentary,
                )
                retry_draft = await self._generate_and_guard_draft(
                    system_prompt=system_prompt,
                    turn_input=retry_turn_input,
                    budget=budget,
                    required_names=required_names,
                    explicit_keep_names=explicit_keep_names,
                    normalized_aliases=normalized_aliases,
                    recent_speeches=(),
                    history=[],
                    on_delta=None,
                )
                if retry_draft is None:
                    return None
                speech, request_id = retry_draft
                retry_misattributed = _find_misattributed_players(
                    speech,
                    name_guard.summary,
                    name_guard.mentioned_names,
                    name_guard.name_aliases,
                    name_guard.players_by_key,
                    speculation=name_guard.speculation,
                )
                if retry_misattributed:
                    self.logger.warning(
                        f"解说重试后仍将同伴称呼张冠李戴（期望 {list(name_guard.mentioned_names)}，"
                        f"误提 {retry_misattributed}），安全丢弃"
                    )
                    return {"speech": "", "llm_request_id": request_id, "name_guard_dropped": True}

        result = {
            "speech": speech,
            "llm_request_id": request_id,
        }

        # 敏感词净化只影响台词
        result = self._apply_word_filter(result)
        if result is None:
            self.logger.warning("Replier 输出被 word filter 丢弃（drop_on_match=True）")
            return None

        self.logger.info(f"Replier 生成回复: speech={result.get('speech', '')[:50]!r}")
        return result

    async def _generate_and_guard_draft(
        self,
        *,
        system_prompt: str,
        turn_input: str,
        budget: int,
        required_names: Sequence[str],
        explicit_keep_names: Sequence[str],
        normalized_aliases: Mapping[str, Sequence[str]],
        recent_speeches: Optional[Sequence[str]],
        history: Optional[List[Any]],
        on_delta: Optional[Any],
    ) -> Optional[Tuple[str, Optional[str]]]:
        """发起一次台词生成并完成出口前的常规保护管线（熔断截短、保名补回、近逐字复读重说）。

        返回 ``(台词, 请求历史指针)``；LLM 失败、空台词或重说仍撞车时返回 ``None``。
        解说通路的张冠李戴检测与重试决策不在此处（见 ``generate`` 的 ``name_guard``）。
        """
        messages: List[Dict[str, Any]] = [{"role": "user", "content": turn_input}]

        # 断网类失败（全部端点连不上）先隔有界间隔重试整轮调用：连接类故障多为几十秒内自愈的网络
        # 抖动，与余额/鉴权不同类；轮数耗尽才走下方 silent 降级。这层重试只管网络熬等，与外层
        # generate 的 name_guard 纠偏重试各管各的触发条件与轮数上限（后者只在台词成功且称呼错配时
        # 重调一次）：失败不会触发纠偏、纠偏不放大网络重试，两层互不吞并也互不放大
        retries = 0
        while True:
            try:
                self.logger.info(f"Replier 生成回复中 (client={self.profile})")
                response = await self._llm_service.generate(
                    messages,
                    system=system_prompt,
                    profile=self.profile,
                    on_delta=on_delta,
                )
            except Exception as e:
                self.logger.exception(f"Replier LLM 调用异常: {e}")
                return None

            if response.ok or response.fault_kind != "unreachable" or retries >= self._unreachable_max_retries:
                break
            retries += 1
            self.logger.warning(
                f"回复器全模型连不上（重试 {retries}/{self._unreachable_max_retries}），"
                f"{self._unreachable_retry_interval_s:.0f} 秒后再试: {response.error or '未知错误'}"
            )
            if self._unreachable_retry_interval_s > 0:
                await asyncio.sleep(self._unreachable_retry_interval_s)

        if not response.ok:
            self.logger.warning(f"Replier LLM 返回失败: {response.error or 'unknown'}, silent 降级")
            return None

        speech = _plain_text_speech(response.content)
        # 发言要点里的编号已经洗过，她仍写出 档#N、约#N 说明有别的漏口：去掉并记警告，念出来观众听不懂
        speech, numbers = strip_memory_numbers(speech)
        if numbers:
            self.logger.warning(f"Replier 台词里出现 {numbers} 处记忆编号，已去掉: {speech[:50]!r}")
        if not speech:
            self.logger.warning("Replier 返回空台词，本轮不发声")
            return None
        request_id = response.request_id or None

        # 极端长文熔断：常规口播靠提示词软篇幅引导，不再触发二次 LLM 缩句重说；
        # 仅在明显失控（超过 max(budget * 2, 120) 或含分段换行且超软预算）时用纯确定性完整句截断兜底，
        # 同时硬保必须保留的观众/玩家称呼，零额外 LLM 推理调用
        if is_runaway_speech(speech, budget):
            original_len = len(speech)
            speech = _truncate_with_names(
                speech,
                budget=budget,
                keep_names=required_names,
                name_aliases=normalized_aliases,
            )
            self.logger.info(
                f"台词触发极端长文熔断（{original_len} 字，软预算 {budget}，熔断阈值 {runaway_limit_for(budget)}）："
                f"确定性截短至 {len(speech)} 字"
            )

        # 显式观众称呼（进房欢迎、付费礼物/醒目留言/上舰）：即使初稿未触发熔断，
        # 若模型既未点原账号名也未点任一已登记熟人别名才补回句首，避免欢迎或致谢沦为泛称或重复硬拼
        if explicit_keep_names:
            missing_explicit = _missing_keep_names(
                speech,
                explicit_keep_names,
                name_aliases=normalized_aliases,
            )
            if missing_explicit:
                speech = _restore_names_budget_safe(
                    speech,
                    missing_explicit,
                    budget=budget,
                    keep_names=required_names,
                    name_aliases=normalized_aliases,
                )

        # 近逐字复读机械兜底：初稿把更早某句话几乎原样又说了一遍时，打回让回复器换个说法重说一次，
        # 不直接吞掉这轮发言；重说仍撞车才退回给规划器换话题
        earlier_lines = list(recent_speeches) if recent_speeches is not None else assistant_speech_lines(history)
        repeat = find_verbatim_repeat(speech, earlier_lines)
        if repeat is not None:
            rephrased, request_id = await self._rephrase_verbatim(
                system_prompt=system_prompt,
                turn_input=turn_input,
                draft=speech,
                repeat=repeat,
                earlier_lines=earlier_lines,
                request_id=request_id,
                budget=budget,
                keep_names=required_names,
                name_aliases=normalized_aliases,
            )
            if not rephrased:
                return None
            speech = rephrased

        return speech, request_id

    async def _rephrase_verbatim(
        self,
        *,
        system_prompt: str,
        turn_input: str,
        draft: str,
        repeat: VerbatimRepeat,
        earlier_lines: Sequence[str],
        request_id: Optional[str],
        budget: int,
        keep_names: Sequence[str] = (),
        name_aliases: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> Tuple[str, Optional[str]]:
        """初稿命中近逐字复读时，带着本轮输入与撞车初稿让表达模型换个说法重说一次。"""
        self.logger.info(f"Replier 初稿命中近逐字复读（重合度 {repeat.ratio:.2f}），打回重说: {repeat.sentence!r}")
        names = _collect_keep_names("", keep_names)
        budget_note = f"，不超过 {budget} 字" if budget > 0 else ""
        names_note = f"以下称呼必须完整保留：{'、'.join(names)}。" if names else ""
        retry_prompt = (
            f"刚才这句「{repeat.sentence}」你前面已经几乎一字不差地说过了（前面说的是「{repeat.earlier}」）。"
            f"顺着上面的本次回复要求，换一个不一样的切入点和措辞重新说{budget_note}，不要加发言要点里没有的事。"
            f"{names_note}只输出台词。"
        )
        retry_messages = [
            {"role": "user", "content": turn_input},
            {"role": "assistant", "content": draft},
            {"role": "user", "content": retry_prompt},
        ]
        # 断网类失败与主生成路径同款：隔有界间隔重试整轮调用，轮数耗尽才走下方放弃本句；
        # 余额/鉴权等其他故障重试无意义，立即放弃
        retries = 0
        while True:
            try:
                response = await self._llm_service.generate(retry_messages, system=system_prompt, profile=self.profile)
            except Exception as exc:
                self.logger.warning(f"Replier 近逐字重说异常，放弃本句: {exc}", exc=True)
                return "", request_id

            if response.ok or response.fault_kind != "unreachable" or retries >= self._unreachable_max_retries:
                break
            retries += 1
            self.logger.warning(
                f"回复器全模型连不上（重说重试 {retries}/{self._unreachable_max_retries}），"
                f"{self._unreachable_retry_interval_s:.0f} 秒后再试: {response.error or '未知错误'}"
            )
            if self._unreachable_retry_interval_s > 0:
                await asyncio.sleep(self._unreachable_retry_interval_s)

        if not response.ok:
            self.logger.warning(f"Replier 近逐字重说失败，放弃本句: {response.error or 'unknown'}")
            return "", request_id
        request_id = response.request_id or request_id
        rephrased, _ = strip_memory_numbers(_plain_text_speech(response.content))
        if not rephrased:
            self.logger.warning("Replier 近逐字重说返回空台词，放弃本句")
            return "", request_id
        if is_runaway_speech(rephrased, budget):
            rephrased = fit_to_budget(rephrased, budget)
        if names:
            missing = _missing_keep_names(rephrased, names, name_aliases=name_aliases)
            if missing:
                rephrased = _restore_names_budget_safe(
                    rephrased,
                    missing,
                    budget=budget,
                    keep_names=names,
                    name_aliases=name_aliases,
                )
        still_repeat = find_verbatim_repeat(rephrased, earlier_lines)
        if still_repeat is not None:
            self.logger.info(
                f"Replier 重说后仍近逐字复读（重合度 {still_repeat.ratio:.2f}），退回规划器: {still_repeat.sentence!r}"
            )
            return "", request_id
        return rephrased, request_id

    # ==================== prompt 渲染（人设注入核心） ====================

    def budget_for(self, mode: str, *, has_target: bool) -> int:
        """只读查询本轮台词软长度预算（复用内部 _budget_for 单一事实源；0 表示不限制）。"""
        return self._budget_for(mode, has_target=has_target)

    def _budget_for(self, mode: str, *, has_target: bool) -> int:
        """本轮台词软长度上限：按档位取基础上限，接某位观众或玩家的话时多给一点；0 = 不限制。"""
        base = self._talk_speech_max_chars if mode == "talk" else self._speech_max_chars
        if base <= 0:
            return 0
        return base + _TARGET_EXTRA_CHARS if has_target else base

    def _game_enabled(self) -> bool:
        """当前是否挂有游戏（回调异常时按有游戏保底，不误删游戏规矩）。"""
        if callable(self._has_game_source):
            try:
                return bool(self._has_game_source())
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"读取游戏启用状态失败（按有游戏处理）: {exc}", exc=True)
                return True
        return bool(self._has_game_source)

    def _render_system_prompt(self, mode: str = "play") -> str:
        """渲染 system 提示词（全程稳定段）：人设块在前，说话规矩在后。

        人设分离承诺：人设字段均读构造期注入的自身人设（StreamerAgent 从
        config.persona 单点构建），可选段在构造期渲染好。"被问到时不否认自己是 AI"
        写死在模板的规矩块里，运营者改人设删不掉。稳定段每轮渲染结果逐字一致——
        请求前缀缓存命中靠它。
        """
        # 说话档位只换规矩里的一条，人设块整段不变，同一档位内仍逐字一致
        return self._prompt_service.render(
            _REPLIER_SYSTEM_TEMPLATE,
            bot_name=self._bot_name,
            personality=self._personality,
            style_section=self._style_section,
            voice_examples_section=self._voice_examples_section,
            boundaries_rule=self._boundaries_rule,
            persona_profile_section=self._persona_profile_section,
            speech_style_rule=_SPEECH_STYLE_RULE.get(mode, _SPEECH_STYLE_RULE["play"]),
            game_rule_line=_GAME_RULE_LINE if self._game_enabled() else "",
        )

    def _render_turn_input(
        self,
        plan: DecisionPlan,
        batch: List[Any],
        rundown: Optional[str] = None,
        *,
        history: Optional[List[Any]] = None,
        game_chat: Optional[List[str]] = None,
        state_facts: str = "",
        recent_speeches: Optional[Sequence[str]] = None,
        remembered: str = "",
        game_people: Sequence[PlayerNote] = (),
        reply_to: str = "",
        mode: str = "play",
        budget: Optional[int] = None,
        target_familiarity: str = "",
        keep_names: Sequence[str] = (),
        commentary: bool = False,
    ) -> str:
        """她更早说过的话、最近几条聊天记录与本轮材料合并成一条 user。

        常规路径：先按整份历史 + 本批查出要回应的那条原话（截取不能让较早的目标查不到）
        → 截出最近几条原文、补上本批里还看不到的弹幕 → 去掉记录里已经看得到的台词，
        剩下的单列在聊天记录前面（它们都比记录早）→ 与发言要点、状态材料一起渲染。

        游戏实况解说路径（``commentary=True``）：净化盲人回复器输入面，剥离过时流程单与无关上下文，
        只保留防复读最近口播、本轮这一条干净解说要点及必要的 ``reply_to`` / ``keep_names``。
        """
        if commentary:
            # 实况解说输入净化：剥离过时流程单、无关历史与游戏公屏碎片，只留最近口播防复读 + 本轮单条干净解说要点
            return self._prompt_service.render(
                _REPLIER_TEMPLATE,
                plan=_render_plan_text(
                    plan,
                    target_text="",
                    reply_to=reply_to,
                    reply_to_spoke=False,
                    target_familiarity="",
                    keep_names=keep_names,
                    commentary=True,
                ),
                game_people_section="",
                dialogue_prompt="（暂无聊天记录）",
                recent_speech_section=_recent_speech_section(
                    recent_speeches,
                    (),
                    max_lines=_RECENT_SPEECH_LINES,
                ),
                remembered_section="",
                bot_name=self._bot_name,
                turn_context="本轮是游戏实况解说，只围绕发言要点里这一条现场情况自然讲给观众听，不展开要点之外的事。",
                game_chat="",
                game_heading="",
                game_turn_rules=_COMMENTARY_GAME_TURN_RULES if self._game_enabled() else "",
                pace_rule=_PACE_RULE.get(mode, _PACE_RULE["play"]),
                rundown="（当前无流程单）",
                state_facts=state_facts.strip() or "（无）",
                length_rule=_length_rule(
                    self._speech_max_chars if budget is None else budget,
                    mode,
                    has_target=bool(plan.target or reply_to or keep_names),
                ),
            )

        full_history = list(history or [])
        # 流程单上下文：None / 空串时用占位文本，与 Planner 对齐
        rundown_render = rundown if rundown else "（当前无流程单）"
        # 要回应的那条原话在截取之前按整份历史查：被回应的弹幕可能已滑出最近几条
        target_message = canonical.find_target_message(plan.target, batch, full_history)
        target_text = _strip_id_tag(
            _strip_mention_tag(target_message), canonical.normalize_message_id(plan.target or "")
        )
        # 玩家条目截短封顶，本回合在游戏公屏说的那句从游戏聊天一段拿掉（条目里已有、还带着是谁说的）。
        # 游戏聊天整段都挪进了条目时写"见下一段"：写"无"会和下一段里刚在游戏公屏说的话对不上
        chat_before = list(game_chat or [])
        # 发言要点的 target 不是弹幕、而是指着一句游戏聊天（那句的原文片段或说话人）：那一句的原话一定给到，
        # 哪怕说话人认不出、或是挤不进条目的第 4 位玩家；回应对象（to_player）的条目同样一定在
        unresolved = _unresolved_target(plan.target)
        pinned_chat = "" if target_text or unresolved == _NO_TARGET else _chat_line_for(unresolved, chat_before)
        people_lines, game_chat = _people_lines(game_people, chat_before, reply_to=reply_to, pinned_chat=pinned_chat)
        game_chat_text = _game_chat_text(
            game_chat,
            has_people=bool(people_lines),
            had_chat=bool(chat_before),
            pinned=pinned_chat if pinned_chat in game_chat else "",
        )
        # 没有玩家条目时游戏聊天列出几句，她更早说过的话就让出几行：满批时整份输入不超
        chat_rows = 0 if people_lines else min(len(game_chat), _GAME_CHAT_LINES_MAX)
        # 玩家条目一段占的行数：条目本身，加上有已接过的条目时多出的那句规矩
        people_rows = len(people_lines) + (1 if _has_answered(people_lines) else 0)
        entries = self._dialogue_entries(full_history, batch)
        dialogue_lines = [self._render_entry(entry) for entry in entries]
        # 去重比对按台词原文：canonical 行带的通道标注前缀在这里剥掉，与 speech_history 同域
        shown_speeches = [
            strip_assistant_channel_prefix(entry.content).strip() for entry in entries if entry.role == "assistant"
        ]
        return self._prompt_service.render(
            _REPLIER_TEMPLATE,
            plan=_render_plan_text(
                plan,
                target_text=target_text,
                reply_to=reply_to,
                # 回应对象这一窗在游戏公屏开过口：说"他刚在游戏公屏跟你说话"；只冲她做了事的说"刚在游戏里找过你"
                reply_to_spoke=any(note.said and note.who == reply_to for note in game_people),
                target_familiarity=target_familiarity,
                keep_names=keep_names,
            ),
            # 游戏里最近找她的人：玩家的话与举动单列，谁说的、谁做的一眼分清（较早的截短、整段封顶）
            game_people_section=_game_people_section(people_lines) if self._game_enabled() else "",
            dialogue_prompt="\n".join(dialogue_lines) or "（暂无聊天记录）",
            # 有玩家条目时，她更早说过的话只用玩家条目一段剩下的行数：玩家条目从这一段让出预算，
            # 但她的原话保底留两句（防逐字复读的原料，最忙时也不能归零）；满批时整份输入略超的
            # 余量由这一段的两行短句兜住
            recent_speech_section=_recent_speech_section(
                recent_speeches,
                shown_speeches,
                max_lines=max(
                    _RECENT_SPEECH_FLOOR,
                    (
                        max(0, _PEOPLE_AND_SPEECH_LINES - people_rows)
                        if people_lines
                        else _RECENT_SPEECH_LINES - chat_rows
                    ),
                ),
            ),
            remembered_section=_remembered_section(remembered),
            bot_name=self._bot_name,
            turn_context=(
                "本轮有新观众消息，请结合聊天记录与回复指引接话。"
                if batch
                else (
                    "本轮没有新观众消息；有游戏聊天时按游戏情况说，否则这是主动发言。"
                    if self._game_enabled()
                    else "本轮没有新观众消息，这是你的主动发言，围绕当前话头或流程单自然展开。"
                )
            ),
            # 没启用游戏：游戏聊天一节连同标题整段省略，纯杂谈场不出现游戏用语
            game_chat=game_chat_text if self._game_enabled() else "",
            game_heading=_GAME_HEADING if self._game_enabled() else "",
            game_turn_rules=_GAME_TURN_RULES if self._game_enabled() else "",
            pace_rule=_PACE_RULE.get(mode, _PACE_RULE["play"]),
            rundown=rundown_render,
            state_facts=state_facts.strip() or "（无）",
            # 长度预算先在提示里说清，多数台词一次就落在预算内；接观众或玩家时放宽到两三句短话以容纳起手亮话头
            length_rule=_length_rule(
                self._speech_max_chars if budget is None else budget,
                mode,
                has_target=bool(plan.target or reply_to or keep_names),
            ),
        )

    def _dialogue_entries(self, history: List[Any], batch: List[Any]) -> List[_DialogueEntry]:
        """截出给她看的聊天记录：最近几条原文，再补上本批里还看不到的弹幕。

        history_items > 0：前情提要、前情目录这类章节层条目是摘要不是原文，不带；
        弹幕、她说过的话、游戏记录合计取最近 history_items 条。本批补进来的弹幕
        占用记录名额——记录总行数不超过 max(history_items, 本批条数)：一批弹幕刷屏
        （满批 20 条）时窗口相应变短，先保住触发她开口的这批弹幕，整份输入不超预算。
        history_items = 0 是回退开关：整份历史（含章节层）原样给她看，不限行数。
        """
        batch_entries = [_batch_entry(item) for item in batch]
        if self._history_items <= 0:
            return _merge_batch([], list(history), batch_entries)
        originals = [turn for turn in history if getattr(turn, "message_type", "") != CHAPTER_MESSAGE_TYPE]
        limit = max(self._history_items, len(batch_entries))
        window_size = self._history_items
        # 窗口截短可能让本批里原本看得到的弹幕滑出去、改为补在最前面，补位行数随之变化，
        # 所以按"超出几行就再截几行"收敛；窗口为 0 时只剩本批弹幕，行数必然不超过本批条数
        while True:
            cut = max(0, len(originals) - window_size)
            entries = _merge_batch(originals[:cut], originals[cut:], batch_entries)
            overflow = len(entries) - limit
            if overflow <= 0 or window_size == 0:
                return entries
            window_size = max(0, window_size - overflow)

    def _render_entry(self, entry: _DialogueEntry) -> str:
        """一条记录渲染成一行：去掉消息 ID 与提及标注；前情提要与游戏记录原样成行，游戏记录截短。

        消息 ID 只对 Planner 有用（它按 ID 指定要回应哪条）；要回应的原话已单独给出，
        她这边看 ID 只是噪声。提及标注同样只给决策判据用，不进回复器。
        """
        content = entry.content
        if entry.role == "user":
            content = _strip_id_tag(_strip_mention_tag(content), entry.message_id)
        if entry.message_type == GAME_MESSAGE_TYPE:
            return _clip_game_note(content)
        if entry.message_type == CHAPTER_MESSAGE_TYPE:
            return content
        if entry.role == "assistant":
            return f"{self._bot_name}(你)说：{content}"
        nickname, separator, body = content.partition(": ")
        return f"{nickname}说：{body}" if separator else content

    # ==================== 敏感词净化（输出端） ====================

    def _apply_word_filter(
        self,
        result: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """敏感词净化（Replier 回复器内部净化；判定与词表收拢在 speech_guard）。

        Args:
            result: 待净化的台词 dict（含 speech 与请求历史指针）

        Returns:
            净化后的 result；``drop_on_match=True`` 且命中时返回 None（丢弃整条）。
            无 word_filter 注入时直接返回原 result（无净化）。
        """
        if result is None:
            return result
        speech = result.get("speech", "")
        if not isinstance(speech, str):
            return result
        cleaned_speech = apply_word_filter(speech, self._word_filter)
        if cleaned_speech is None:
            return None
        # 原 dict 复制以避免污染其他引用
        new_result = dict(result)
        new_result["speech"] = cleaned_speech
        return new_result


# ============================================================================
# 模块级辅助函数
# ============================================================================


#: 正文里的思考段：闭合的整段去掉；只有开头没有结尾的，从开头起全是思考，整段都不能念
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_THINK_UNCLOSED = re.compile(r"<think>.*", re.DOTALL)

#: 口吻示例每行开头的列表记号：运营者写成列表时去掉，渲染时统一加
_EXAMPLE_MARKS = "-*•· \t"
#: 合并称呼分隔符（如多位进房观众 "A、B" 或逗号分隔名单）
_NAME_SPLIT_RE = re.compile(r"[、，,]+")
#: 纯 ASCII 字母/数字/下划线别名判定：此类短别名必须按词边界匹配，避免 "a" 在 "haha" 等普通英文词里误命中
_ASCII_WORD_ALIAS_RE = re.compile(r"^[a-z0-9_]+$")
#: 付费事件消息类型（礼物/醒目留言/上舰）：批次含此类事件时自动提取送礼/付费观众昵称进保名名单
_PAID_MESSAGE_TYPES: frozenset[str] = frozenset({"gift", "super_chat", "guard"})


def _paid_viewer_names(batch: Sequence[Any]) -> List[str]:
    """从本轮消息批提取付费事件（礼物/醒目留言/上舰）的观众昵称（保序去重），供初稿与缩句硬保称呼。"""
    names: List[str] = []
    seen: set[str] = set()
    for msg in batch or ():
        msg_type = str(getattr(msg, "message_type", "") or "").strip()
        if msg_type not in _PAID_MESSAGE_TYPES:
            continue
        user = getattr(msg, "user", None)
        raw_name = getattr(user, "name", None) if user is not None else None
        cleaned = raw_name.strip() if isinstance(raw_name, str) else ""
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(cleaned)
    return names


def _collect_keep_names(reply_to: str, keep_names: Sequence[str] = ()) -> List[str]:
    """从 ``reply_to``（支持多位观众合并称呼如 ``A、B``）与 ``keep_names`` 提取保序去重的必填称呼名单。"""
    raw_items: List[str] = []
    if isinstance(reply_to, str) and reply_to.strip():
        raw_items.extend(_NAME_SPLIT_RE.split(reply_to))
    for item in keep_names:
        if isinstance(item, str) and item.strip():
            raw_items.extend(_NAME_SPLIT_RE.split(item))
    result: List[str] = []
    seen: set[str] = set()
    for part in raw_items:
        cleaned = part.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def collect_keep_names(reply_to: str, keep_names: Sequence[str] = ()) -> List[str]:
    """从 ``reply_to``（支持多位观众/同伴合并称呼如 ``A、B``）与 ``keep_names`` 提取保序去重的必填称呼名单。"""
    return _collect_keep_names(reply_to, keep_names)


def _normalize_name_aliases(
    name_aliases: Optional[Mapping[str, Sequence[str]]],
) -> Dict[str, Tuple[str, ...]]:
    """将目标用户的已登记别名映射归一为「小写原名 → 去空去重别名元组」，供点名判定忽略大小写比对。"""
    if not name_aliases:
        return {}
    normalized: Dict[str, Tuple[str, ...]] = {}
    for raw_name, raw_aliases in name_aliases.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        key = raw_name.strip().lower()
        cleaned: List[str] = []
        seen: set[str] = set()
        for alias in raw_aliases or ():
            if not isinstance(alias, str):
                continue
            item = alias.strip()
            if not item:
                continue
            item_key = item.lower()
            if item_key == key or item_key in seen:
                continue
            seen.add(item_key)
            cleaned.append(item)
        if cleaned:
            normalized[key] = tuple(cleaned)
    return normalized


def _alias_mentioned_in_text(lowered_text: str, alias: str) -> bool:
    """判断单个已登记别名是否出现在文本中：纯 ASCII 字母数字/下划线别名强制词边界，避免误命中普通英文单词片段。"""
    lowered_alias = alias.lower()
    if _ASCII_WORD_ALIAS_RE.fullmatch(lowered_alias):
        return re.search(rf"(?<![a-z0-9_]){re.escape(lowered_alias)}(?![a-z0-9_])", lowered_text) is not None
    return lowered_alias in lowered_text


def _is_name_mentioned(
    lowered_text: str,
    name: str,
    alias_map: Mapping[str, Sequence[str]],
) -> bool:
    """判断回复稿中是否已点名：命中原账号名或该用户任一已登记别名即视为已点名。"""
    key = name.lower()
    if key in lowered_text:
        return True
    return any(_alias_mentioned_in_text(lowered_text, alias) for alias in alias_map.get(key, ()))


def _missing_keep_names(
    text: str,
    keep_names: Sequence[str],
    *,
    name_aliases: Optional[Mapping[str, Sequence[str]]] = None,
) -> List[str]:
    """返回 ``keep_names`` 中既未出现原名也未出现已登记别名（忽略大小写）的称呼列表。"""
    lowered = (text or "").lower()
    alias_map = _normalize_name_aliases(name_aliases)
    return [name for name in keep_names if not _is_name_mentioned(lowered, name, alias_map)]


def _restore_missing_names(text: str, missing: Sequence[str]) -> str:
    """将重说或裁剪时丢失的称呼补回句首，避免观众或同伴昵称被压没只剩泛称。"""
    if not missing:
        return text
    body = text.lstrip("，, ")
    prefix = "、".join(missing)
    return f"{prefix}，{body}" if body else prefix


def _restore_names_budget_safe(
    base: str,
    missing: Sequence[str],
    *,
    budget: int,
    keep_names: Sequence[str],
    name_aliases: Optional[Mapping[str, Sequence[str]]] = None,
) -> str:
    """补回缺失称呼并防止外层 ``fit_to_budget`` 二次裁句误丢后句称呼。

    先用 ``name_aliases`` 复核 ``missing``：若回复稿已包含某用户的任一已登记熟人别名，
    则视同已点名不再句首硬拼原账号名。补回句首后若总长仍在预算内，直接返回；若超出预算，
    先试跑一次 ``fit_to_budget``：裁掉不含称呼的尾句即可保住全部称呼时采用该结果；
    若裁尾会丢掉后句里的称呼，则收敛为单句首句并把所有缺失称呼一并归入句首，
    确保单句结构不再被外层预算守卫二次截断丢名。
    """
    alias_map = _normalize_name_aliases(name_aliases)
    effective_missing = _missing_keep_names(base, missing, name_aliases=alias_map)
    if not effective_missing:
        return base
    restored = _restore_missing_names(base, effective_missing)
    if budget <= 0 or len(restored) <= budget:
        return restored
    refitted = fit_to_budget(restored, budget)
    if not _missing_keep_names(refitted, keep_names, name_aliases=alias_map):
        return refitted
    first_sentence = fit_to_budget(base, 1)
    return _restore_missing_names(
        first_sentence,
        _missing_keep_names(first_sentence, keep_names, name_aliases=alias_map),
    )


def runaway_limit_for(budget: int) -> int:
    """计算极端长文熔断阈值：budget <= 0 表示不限制（返回 0）；否则取 max(budget * 2, RUNAWAY_SPEECH_FLOOR_CHARS)。"""
    if budget <= 0:
        return 0
    return max(budget * 2, RUNAWAY_SPEECH_FLOOR_CHARS)


def is_runaway_speech(speech: str, budget: int) -> bool:
    """判定台词是否触发极端长文熔断：超过 ``runaway_limit_for(budget)``，或含分段换行且超过软预算。"""
    if budget <= 0:
        return False
    return len(speech) > runaway_limit_for(budget) or ("\n" in speech and len(speech) > budget)


def _truncate_with_names(
    speech: str,
    *,
    budget: int,
    keep_names: Sequence[str],
    name_aliases: Optional[Mapping[str, Sequence[str]]] = None,
) -> str:
    """极端长文熔断的纯确定性截断：按完整句截到软预算内，并硬保必须保留的观众/玩家称呼（含已登记别名）。"""
    fitted = fit_to_budget(speech, budget)
    if not keep_names:
        return fitted
    missing = _missing_keep_names(fitted, keep_names, name_aliases=name_aliases)
    if not missing:
        return fitted
    return _restore_names_budget_safe(
        fitted,
        missing,
        budget=budget,
        keep_names=keep_names,
        name_aliases=name_aliases,
    )


def _find_misattributed_players(
    speech: str,
    summary: str,
    mentioned_names: Sequence[str],
    name_aliases: Mapping[str, Sequence[str]],
    players_by_key: Mapping[str, Sequence[Any]],
    speculation: str = "",
) -> List[str]:
    """检查台词是否遗漏了要点涉及的同伴，反而错叫成未出现在要点里的另一位活跃同伴。

    仅当要点涉及名单里至少一位同伴（含已登记别名）在台词中完全缺席时才继续判定；
    随后收集"要点涉及的同伴"全集（显示名、canonical 名与要点或推测文本命中的同伴），
    台词中点到却不在此全集里的活跃同伴即张冠李戴嫌疑名单。
    """
    clean_speech = (speech or "").strip()
    if not clean_speech or not mentioned_names or not players_by_key:
        return []
    alias_lookup = {k.strip().lower(): tuple(v) for k, v in name_aliases.items() if k and v}
    omitted_any = False
    for target in mentioned_names:
        target_clean = (target or "").strip()
        if not target_clean:
            continue
        forms = (target_clean, *alias_lookup.get(target_clean.lower(), ()))
        if not any(mentions_name(form, clean_speech) for form in forms):
            omitted_any = True
            break
    if not omitted_any:
        return []

    expected_canonicals: set[str] = set()
    expected_display: set[str] = set()
    for target in mentioned_names:
        t_low = (target or "").strip().lower()
        if not t_low:
            continue
        expected_display.add(t_low)
        for player_obj in players_by_key.get(t_low, ()):
            canon = str(getattr(player_obj, "name", "") or "").strip().lower()
            if canon:
                expected_canonicals.add(canon)
    # 要点正文与随附推测文本都在扫描范围内：推测里点到的同伴同样算"要点涉及"
    guard_texts = [(summary or "").strip(), (speculation or "").strip()]
    for guard_text in guard_texts:
        if not guard_text:
            continue
        for key, group in players_by_key.items():
            if len(group) == 1 and find_name_pos(key, guard_text) >= 0:
                canon = str(getattr(group[0], "name", "") or "").strip().lower()
                if canon:
                    expected_canonicals.add(canon)

    misattributed: List[str] = []
    seen_wrong: set[str] = set()
    for key, group in players_by_key.items():
        if len(group) != 1:
            continue
        player_obj = group[0]
        canon = str(getattr(player_obj, "name", "") or "").strip()
        canon_low = canon.lower()
        if not canon or canon_low in expected_canonicals or canon_low in expected_display or key in expected_display:
            continue
        if find_name_pos(key, clean_speech) < 0:
            continue
        if key not in seen_wrong:
            seen_wrong.add(key)
            misattributed.append(key)
    return misattributed


def _length_rule(budget: int, mode: str, *, has_target: bool = False) -> str:
    """本轮回复要求里的字数要求：杂谈档两三句，边玩边说接话有目标时两三句短话以内、无目标一两句；预算 0 = 不写。"""
    if budget <= 0:
        return ""
    if mode == "talk":
        return f"不超过 {budget} 字，两三句。"
    if has_target:
        return f"不超过 {budget} 字，两三句短话以内。"
    return f"不超过 {budget} 字，可以是一两句。"


def _note_body(line: str) -> str:
    """条目行去掉行首 ``[时刻 游戏 游戏公屏]`` 之后的部分（"玩家 X：原话"），和游戏聊天行比对用。"""
    head, separator, body = line.partition("] ")
    return body if line.startswith("[") and separator else line


def _people_lines(
    game_people: Sequence[PlayerNote],
    game_chat: Sequence[str],
    *,
    reply_to: str = "",
    pinned_chat: str = "",
) -> Tuple[List[str], List[str]]:
    """玩家条目渲染成行，并把已经在条目里的游戏聊天行拿掉：返回（条目行, 剩下的游戏聊天行）。

    只留最近 :data:`_PEOPLE_LINES_MAX` 条，回应对象的条目被挤出去时换回来（见 :func:`_pick_notes`）。
    本回合刚在游戏公屏说的话里，她要接的那一句正文至多 :data:`_PEOPLE_FRESH_MAX_CHARS` 字，其余条目截到
    :data:`_PEOPLE_NOTE_MAX_CHARS` 字。要接的那一句：发言要点 target 指着的那句（``pinned_chat``）在条目里就是它，
    不在条目里（游戏聊天一段单列）时条目都截短；没有时是回应对象说的，再没有是最新的一句。
    没进条目的游戏聊天怎么写见 :func:`_game_chat_text`。满批时整份输入只剩个位数 token 的余量，
    几位玩家同窗各说一句长话原样列出会超。同一句不在两段里各出现一次。
    """
    chat_bodies = {_note_body(line) for line in game_chat}
    notes = _pick_notes([note for note in game_people if note.line], reply_to)
    fresh = [
        not note.answered and note.said and any(_note_body(note.line).startswith(chat) for chat in chat_bodies)
        for note in notes
    ]
    newest_fresh = list(reversed(range(len(notes))))
    if pinned_chat:
        pinned_body = _note_body(pinned_chat)
        focus = next((i for i in newest_fresh if fresh[i] and _note_body(notes[i].line).startswith(pinned_body)), None)
    else:
        # 回应对象本回合说的最近一句；没有回应对象（或他本回合没开口）时取最新的一句本回合游戏公屏话
        focus = next((i for i in newest_fresh if fresh[i] and notes[i].who == reply_to), None)
        if focus is None:
            focus = next((i for i in newest_fresh if fresh[i]), None)
    lines: List[str] = []
    shown_chat: set[str] = set()
    for index, note in enumerate(notes):
        body = _note_body(note.line)
        if fresh[index]:
            # 本回合游戏公屏话已经在条目里（带着是谁说的），游戏聊天一段不再重复
            shown_chat.update(chat for chat in chat_bodies if body.startswith(chat))
        head = note.line[: len(note.line) - len(body)]
        # 游戏公屏话截"玩家 X："之后的原话，动作条目截"玩家 X "之后的那件事：名字再长也不被截掉
        name, colon, said = body.partition("：")
        actor = f"玩家 {note.who} "
        if colon:
            prefix, text = f"{name}{colon}", said
        elif note.who and body.startswith(actor):
            prefix, text = actor, body[len(actor) :]
        else:
            prefix, text = "", body
        # 已接过的条目只留个大概（她回过了），行尾标出来；她要接的那一句给得长一些
        if note.answered:
            limit = _PEOPLE_ANSWERED_MAX_CHARS
        elif index == focus:
            limit = _PEOPLE_FRESH_MAX_CHARS
        else:
            limit = _PEOPLE_NOTE_MAX_CHARS
        clipped = text if len(text) <= limit else f"{text[:limit]}…"
        lines.append(f"{head}{prefix}{clipped}{_ANSWERED_MARK if note.answered else ''}")
    remaining = [line for line in game_chat if _note_body(line) not in shown_chat]
    return lines, remaining


def _pick_notes(notes: Sequence[PlayerNote], reply_to: str) -> List[PlayerNote]:
    """玩家条目留最近 :data:`_PEOPLE_LINES_MAX` 条；回应对象的条目都被挤出去时，换掉最早的一条、留下他最新的
    那条（仍按先后排）：发言要点要她回他，回复器却看不到他说了什么、做了什么，只能瞎接。"""
    picked = list(notes[-_PEOPLE_LINES_MAX:])
    if not reply_to or any(note.who == reply_to for note in picked):
        return picked
    his = next((note for note in reversed(notes[:-_PEOPLE_LINES_MAX]) if note.who == reply_to), None)
    return picked if his is None else [his, *picked[1:]]


def _chat_line_for(target: str, game_chat: Sequence[str]) -> str:
    """发言要点 target 指着的那句游戏聊天：target 是那句的原文片段或说话人名字，取含它的最新一句；对不上为空串。"""
    text = target.strip()
    if len(text) < 2:
        return ""
    return next((line for line in reversed(game_chat) if text in line), "")


def _game_chat_text(remaining: Sequence[str], *, has_people: bool, had_chat: bool, pinned: str = "") -> str:
    """游戏聊天一段的正文：有玩家条目时只报没列出的句数，没有时留最近几句、每句截短。

    发言要点 target 指着的那句（``pinned``，没进条目的）一定列出：有条目时单列在句数前面、给到
    :data:`_PEOPLE_FRESH_MAX_CHARS` 字；没有条目时它比最近几句早就换掉其中最早的一句。
    整段挪进了玩家条目时写"见下一段"：写"无"会和下一段里刚在游戏公屏说的话对不上。
    """
    if has_people:
        rest = [line for line in remaining if line != pinned]
        parts = [_clip_chat_line(pinned, _PEOPLE_FRESH_MAX_CHARS)] if pinned else []
        if rest:
            parts.append(f"（另有 {len(rest)} 句没列出；找你的人见下一段）")
        if parts:
            return "\n".join(parts)
        return "（见下一段）" if had_chat else "（无）"
    if not remaining:
        return "（无）"
    shown = list(remaining[-_GAME_CHAT_LINES_MAX:])
    if pinned and pinned not in shown:
        shown = [pinned, *shown[1:]]
    return "\n".join(_clip_chat_line(line) for line in shown)


def _clip_chat_line(line: str, limit: int = _GAME_CHAT_LINE_MAX_CHARS) -> str:
    """一句游戏聊天截短：说话人（冒号之前）留着，原话至多 ``limit`` 字。"""
    head, colon, said = line.partition("：")
    if not colon:
        return line if len(line) <= limit else f"{line[:limit]}…"
    return f"{head}{colon}{said if len(said) <= limit else said[:limit] + '…'}"


def _game_people_section(lines: Sequence[str]) -> str:
    """最近几分钟游戏里玩家的游戏公屏与动作条目连同归因规矩：整段前面留一个空行，没有条目时为空串（整段省略）。

    规矩只在有条目时出现，平常的决策回合不多占输入。几句规矩各对一种线上出过的错：发言要点里指她自己的
    "她"被当成刚点过名的女仆，玩家的游戏公屏话随之安到女仆头上；玩家扔来的东西说成天上掉的；全服游戏公屏里远处
    玩家在别处探险的环境感叹被她硬套到自己脚下工位。有她已回应过的条目时多一句，防止换话题时又谢一遍。
    """
    if not lines:
        return ""
    # 有游戏玩家条目时注入归因边界：按发言要点核实的归属与在场关系说，禁止默认把全服游戏公屏里的异地感叹认领到自己脚下
    rules = (
        '发言要点的"她"就是你；转述说清是谁，别安到女仆、宠物或观众头上；写明谁送的别说成来路不明；'
        "游戏公屏全服可见，谁那边的处境按发言要点说，没说在你身边就别往自己脚下套。"
    )
    # 有已接过的条目时才多一句：没有时这一句白占输入
    if _has_answered(lines):
        rules += "标着已接过的你回过了，发言要点没提就别再说一遍。"
    return f"\n\n{_GAME_PEOPLE_HEADING}\n\n" + "\n".join(lines) + f"\n{rules}"


def _has_answered(lines: Sequence[str]) -> bool:
    """条目行里有没有她已回应过的（行尾标着已接过）。"""
    return any(line.endswith(_ANSWERED_MARK) for line in lines)


def _remembered_section(remembered: str) -> str:
    """Planner 点名的那条旧事：整段前后各留一个空行，没有时为空串（整段省略）。"""
    text = (remembered or "").strip()
    return f"\n\n{text}\n" if text else ""


def _plain_text_speech(content: Any) -> str:
    """取纯文本台词，剔除闭合或未闭合的思考段，避免把推理念出来。"""
    if not isinstance(content, str):
        return ""
    text = _THINK_UNCLOSED.sub("", _THINK_BLOCK.sub("", content)).strip()
    return text


def _text(value: Any) -> str:
    """鸭子字段取值收敛：仅接受 str，其余（None/Mock 等）按空处理。"""
    return value if isinstance(value, str) else ""


def _history_entry(turn: Any) -> _DialogueEntry:
    """历史行（时间线条目 / live_chat 行）→ 聊天记录条目。"""
    message = canonical.turn_to_message(turn)
    return _DialogueEntry(
        role=message["role"],
        content=message["content"],
        message_id=_text(getattr(turn, "message_id", None)),
        message_type=_text(getattr(turn, "message_type", None)),
    )


def _batch_entry(item: Any) -> _DialogueEntry:
    """本批弹幕 → 聊天记录条目（与历史行同形，便于判重）。"""
    message = canonical.batch_item_to_message(item)
    return _DialogueEntry(
        role=message["role"],
        content=message["content"],
        message_id=_text(getattr(item, "message_id", None)),
        message_type=_text(getattr(item, "message_type", None)),
    )


def _merge_batch(
    earlier: Sequence[Any], window: Sequence[Any], batch_entries: Sequence[_DialogueEntry]
) -> List[_DialogueEntry]:
    """把本批弹幕合进截出的记录：本轮触发她开口的消息必须看得到。

    已落库的弹幕保留在历史里的原位置，避免挪到主播回复后面。本批弹幕不在截出的
    记录里时分两种：在更早的历史里（滑出了最近几条）就放到记录最前面，保持先后；
    还没落库就追加在末尾。
    """
    shown = [_history_entry(turn) for turn in window]
    visible = _SeenMessages(shown)
    older: Optional[_SeenMessages] = None
    lead: List[_DialogueEntry] = []
    tail: List[_DialogueEntry] = []
    for entry in batch_entries:
        if visible.claim(entry):
            continue
        # 更早的历史可能有几百条，只在确有弹幕不在窗口里时才建索引
        if older is None:
            older = _SeenMessages([_history_entry(turn) for turn in earlier])
        (lead if older.claim(entry) else tail).append(entry)
        visible.remember(entry)
    return [*lead, *shown, *tail]


def _strip_id_tag(content: str, message_id: str) -> str:
    """去掉 canonical 观众行末尾的 `` [id:…]`` 标签；没有 ID 时原样返回。"""
    if not message_id:
        return content
    return content.removesuffix(f" [id:{message_id}]")


#: canonical 行尾的提及标注（`` [提及…]``，规划器专用，拼在消息号之后）：剥标注要先于剥
#: 消息号，否则消息号的 removesuffix 对不上行尾
_MENTION_TAG_SUFFIX = re.compile(r" \[提及[^\]]*\]$")


def _strip_mention_tag(content: str) -> str:
    """去掉 canonical 行末尾的 `` [提及…]`` 标注；没有时原样返回。"""
    return _MENTION_TAG_SUFFIX.sub("", content, count=1)


def _clip_game_note(content: str) -> str:
    """游戏记录正文截到上限字数：行首的 ``[时刻 标签]`` 保留，正文超长的部分换成省略号。"""
    head, separator, body = content.partition("] ")
    if not (content.startswith("[") and separator):
        head, separator, body = "", "", content
    if len(body) <= _GAME_NOTE_MAX_CHARS:
        return content
    return f"{head}{separator}{body[:_GAME_NOTE_MAX_CHARS]}…"


def _recent_speech_section(
    recent_speeches: Optional[Sequence[str]],
    shown_speeches: Sequence[str],
    *,
    max_lines: int = _RECENT_SPEECH_LINES,
) -> str:
    """她最近说过的几句里、聊天记录里已经看不到的那些，单列成"更早一点你说过的话"一段。

    取发言闸同一份语料的最近几句（旧→新）；已经在聊天记录里的那几句不再重复列，
    免得同一句话在输入里出现两遍、像她说了两次。剩下的都滑出了聊天记录、比记录早，
    所以这一段放在聊天记录前面，标题点明时间——排在最新弹幕后面会让她以为
    这些话是刚接着弹幕说的。全都看得到（安静时最常见）或没有语料时整段省略。
    渲染结果前后各带一个空行，夹在开场白与聊天记录之间。
    """
    recent = [line.strip() for line in recent_speeches or () if isinstance(line, str) and line.strip()]
    visible = Counter(shown_speeches)
    missing: List[str] = []
    for line in recent[-max_lines:] if max_lines > 0 else []:
        if visible[line] > 0:
            visible[line] -= 1
            continue
        missing.append(line)
    if not missing:
        return ""
    return f"\n\n{_RECENT_SPEECH_HEADING}\n\n" + "\n".join(f"- {line}" for line in missing) + "\n"


def _style_section(style_constraints: Any) -> str:
    """人设块里的说话风格一段（带前导空行）；人设里没写时整段省略。"""
    style = _text(style_constraints).strip()
    return f"\n\n说话风格：{style}" if style else ""


def _voice_examples_section(voice_examples: Any) -> str:
    """人设块里的口吻示例一段（带前导空行）：先说明只学口吻、不照搬句子，再一行一句列出。

    运营者一行写一句；空行与行首的列表记号去掉。没写示例时整段省略。
    """
    lines = [line.strip().lstrip(_EXAMPLE_MARKS).strip() for line in _text(voice_examples).splitlines()]
    examples = [line for line in lines if line]
    if not examples:
        return ""
    return "\n\n下面几句只学口吻，不照搬句子：\n" + "\n".join(f"- {line}" for line in examples)


def _boundaries_rule(boundaries: Any) -> str:
    """规矩块末尾的边界栏一行"- 不答应的事：…"（带前导换行）；没写边界时整行省略、不留空行。

    措辞与多行折成一行的规则由 persona_rules 统一定义，三条说话通路写法一致。
    """
    line = boundaries_line(_text(boundaries))
    return f"\n- {line}" if line else ""


def _unresolved_target(target: Optional[str]) -> str:
    """要回应的原话查不到时，发言要点里 target 一行的写法。

    Planner 填的是昵称或片段时照旧给出，她据此对号；填的是消息 ID 写法（``[id:…]`` /
    ``id:…``）却查不到原话时（ID 写错，或那条已被折进前情提要）不再给 ID——ID 对她
    只是噪声，按面向全体观众说。没填时同样面向全体观众。
    """
    raw = (target or "").strip()
    if not raw or canonical.normalize_message_id(raw) != raw:
        return _NO_TARGET
    return raw


def _familiarity_line(target_familiarity: str) -> str:
    """被回应弹幕的发言人为老观众时，紧跟 target 原文附一行关系语气说明；陌生人或空串返回空串。"""
    if target_familiarity == "close":
        return "发言人关系: 常来的老熟人（语气自然松弛、像老朋友接茬调侃，少客套寒暄，起手引话时可自然直呼名字）\n"
    if target_familiarity == "regular":
        return "发言人关系: 眼熟的老观众（语气自然熟络，不必生分客套）\n"
    return ""


def _render_plan_text(
    plan: DecisionPlan,
    *,
    target_text: str = "",
    reply_to: str = "",
    reply_to_spoke: bool = True,
    target_familiarity: str = "",
    keep_names: Sequence[str] = (),
    commentary: bool = False,
) -> str:
    """把 DecisionPlan 渲染为发言要点文本；查到要回应的原话时直接给原话，不再给消息 ID。

    原话找不到时按 :func:`_unresolved_target` 给出 target（昵称或片段照旧，ID 写法不给）。
    没在回弹幕、在回应游戏里的某位玩家时，先写回应对象：写明是哪位玩家——不写的话，她会把这句
    游戏公屏话安到聊天记录里刚点过名的女仆、宠物头上。实况解说路径（``commentary=True``）中
    传入的 ``reply_to`` 仅表示要点里涉及的游戏同伴，明确标为面向观众的第三人称转述，不写成
    「刚在游戏里找过她」以免诱发对玩家当面喊话。Planner 另填了 target（如游戏公屏原话片段）
    时照旧跟在后面。当 ``reply_to`` 为空且传入显式观众保名名单 ``keep_names``（如进房欢迎或
    无消息 ID 的付费礼物）时，仅标明直播间观众昵称要求，绝不渲染「提及的游戏同伴」。
    ``speculation`` 非空时在要点尾部附推测段与口气规则；空串时整段省略，输入里不出现该字段。
    """
    unresolved = _unresolved_target(plan.target)
    explicit_keep = _collect_keep_names("", keep_names)
    if target_text:
        target_line = f"target 原文: {target_text}\n{_familiarity_line(target_familiarity)}"
    elif reply_to:
        if commentary:
            # 实况解说涉及游戏同伴时，显式锚定为面向直播间观众的第三人称转述，避免误当成对玩家当面回话
            target_line = f"本条解说涉及的游戏同伴: {reply_to}（面向直播间观众用第三人称转述，对方听不见直播口播）\n"
        else:
            # 直播口播面向观众、游戏玩家听不见：紧凑标明向观众转述用第三人称、不喊玩家“你”
            how = "刚在游戏公屏发言" if reply_to_spoke else "刚在游戏里找过她"
            target_line = f"提及的游戏同伴: {reply_to}（{how}；他听不见口播，向观众提他用第三人称，不喊「你」）\n"
        if unresolved != _NO_TARGET:
            target_line += f"target: {unresolved}\n"
    else:
        target_line = f"target: {unresolved}\n"
        if explicit_keep:
            target_line += (
                f"须点名的直播间观众: {'、'.join(explicit_keep)}（直播间观众，台词必须保留这些昵称，不省成泛称）\n"
            )
    speculation_text = (plan.speculation or "").strip()
    speculation_line = (
        f"speculation: {speculation_text}（{_COMMENTARY_SPECULATION_RULE}）\n" if speculation_text else ""
    )
    return (
        f"{target_line}"
        f"topic_summary: {plan.topic_summary or '（无特定话题）'}\n"
        f"reply_guidance: {plan.reply_guidance or '（无额外指引）'}\n"
        f"{speculation_line}"
    )
