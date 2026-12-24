"""即时反应：游戏里出现高光目击、稀罕发现或意外阵亡时不经 Planner、几秒内当场出一句短反应（Agent 内部件，代码直连，不是工具）。

为什么拆出来：平时每句话都要走一整轮 Planner 加 Replier，眼前撞见强敌或稀有矿藏、意外开出宝物、
或角色突然阵亡这类高光瞬间只能事后讲段子。把这类第一时间的惊叹反应交给一条即时反应通路，日常轻微掉血、摔伤、
天色变换只留进现场背景而不出声大惊小怪，同时由主播 Agent 在高光目击与意外阵亡时同步唤醒 Planner 下发任务：

- 触发：主播 Agent 只把高光目击（强敌/罕见矿藏进入视野）、高光里程碑（开箱发现稀罕宝物）与非自选的意外阵亡
  转进来（:meth:`react`）。同一时刻只生成一句，生成期间来的由头攒着并成一次反应；按细类分桶冷却。
- 依据：系统提示词只有人设和几条规矩（含"被问到是不是真人时坦白自己是 AI"和人设里的边界栏），事实全在
  每次附上的事实快照里（现在的状态、手上的目标、刚发生的事、她刚说过的话）——实验里没有这份事实快照的即时反应会
  理直气壮地编现场。即时反应不带任何记忆：长期笔记和备忘录都不给，几秒内的一句反应用不上，带上只会让她在
  急事里翻旧账、拖长输入。
- 兜底：输出一到三行"情绪：台词"或"[沉默]"——情绪在一次反应里转了（先吓一跳再松口气）就拆成
  几行，每行一个情绪；没写情绪的行沿用上一行的。台词按句累计截到长度预算、过敏感词过滤。出声走发声
  分发器的反应通道：前一句没播完最多等一会儿，等不到整段作废；后面几行排在第一行后面，形象等轮到那句
  播放时再切表情。第一句真轮到播放时记一条日志，写明生成、等前一句、从事件到开始播各用了多久。

即时反应只对眼前的发现或意外做第一声反应，不替自己拍板承诺下一步行动：采掘、迎战、撤离等委派决定一律归紧随其后的 Planner。
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import dataclass
from functools import partial
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from src.modules.logging import get_logger
from src.modules.types.emotion_vocab import Emotion
from src.modules.utils.time_utils import now_ms

from .config import StreamerMouthConfig
from .mouth_reconcile import strip_duplicate_greetings
from .persona_rules import boundaries_line
from .scene_card import GoalLine, SceneInputs, build_scene_card
from .scene_token import SceneToken, SceneTokenIssuer
from .speech_dispatcher import SPEECH_PRIORITY_EMERGENCY, SPEECH_PRIORITY_HIGHLIGHT
from .speech_guard import VerbatimRepeat, WordFilter, find_verbatim_repeat, fit_to_budget, guard
from .tools.reply_tool import coerce_emotion

__all__ = [
    "HIGH_RISK_ATTACKED_COOLDOWN_MS",
    "HIGH_RISK_ATTACKED_KEY",
    "MOUTH_BODY_KINDS",
    "MOUTH_TEMPLATE",
    "Mouth",
    "SCENE_CHANGING_BODY_KINDS",
    "Trigger",
    "is_high_risk_attacked",
]

MOUTH_TEMPLATE = "amaidesu_mouth"

#: 身体侧真正值得即时反应当场开口的突发高光：视野撞见强敌/稀有矿藏，或角色意外阵亡（寻死回家在调用侧排除）
MOUTH_BODY_KINDS = frozenset({"rare_sighted", "died"})
#: 现场一下子变了的遭遇：读到就立即重读一句话现场
SCENE_CHANGING_BODY_KINDS = frozenset({"died", "respawned", "dimension_changed"})

#: 高危受击即时反应的独立冷却桶键名与默认冷却时长（毫秒：50 秒，防连续挨打刷屏）
HIGH_RISK_ATTACKED_KEY = "body:attacked_high_risk"
HIGH_RISK_ATTACKED_COOLDOWN_MS = 50_000

#: 高危环境或致命威胁词（爆炸、着火、岩浆、雷击、窒息/溺水、凋零等）
_HIGH_RISK_HAZARD_TERMS: Tuple[str, ...] = (
    "炸",
    "着火",
    "起火",
    "烧",
    "岩浆",
    "熔岩",
    "雷劈",
    "雷击",
    "窒息",
    "溺水",
    "凋零",
)
#: 高伤害或多连击白话特征（与游戏侧白话化口径一致，不把普通“摔了一下”算高危）
_HIGH_RISK_SEVERITY_TERMS: Tuple[str, ...] = (
    "血快没了",
    "掉了一大截血",
    "残血",
    "重伤",
    "好几下",
    "连着",
    "连打",
    "连击",
)


def is_high_risk_attacked(summary: str, *, attacker: str = "", hits: int = 0) -> bool:
    """判定一条 ``game.body.attacked`` 遭遇是否属于高危受击（纯函数，供即时反应分级放行）。

    触发条件（任一成立即为高危）：
    1. 存在明确敌对攻击者（``attacker`` 非空，如生物/敌对实体袭击）；
    2. 单次遭遇命中次数达到多连击（``hits >= 2``）；
    3. 叙事文本包含高危环境/致命威胁特征（爆炸、着火、岩浆、雷击、窒息等）或重伤/多连击白话。

    普通轻微摔伤（如“摔了一下”）或无攻击者的轻度单次刮擦返回 ``False``，继续保持静默只记背景。
    """
    if (attacker or "").strip():
        return True
    if int(hits or 0) >= 2:
        return True
    text = (summary or "").strip()
    if not text:
        return False
    if any(term in text for term in _HIGH_RISK_HAZARD_TERMS):
        return True
    if any(term in text for term in _HIGH_RISK_SEVERITY_TERMS):
        return True
    return False


#: 事件到了先等这么久再生成：同一瞬间连发的几条并成一个由头
_DEBOUNCE_S = 0.3
#: 从事件发生到出声超过这么久就不说了：再晚就成了事后讲故事，那是 Planner 的活
_MAX_REACTION_AGE_MS = 20_000
_SILENCE = "[沉默]"
# 行首中英文情绪标签候选（兼容可选外层括号 []【】()（） 与中英文冒号）：
# 英文仅剥除合法枚举、已知近义词、带空格/连字符的多词标签或括号小写标签，不误剥 PlayerA 等玩家名；
# 中文严格匹配受控情绪词表（未知情绪词归 neutral），绝不误剥“问题是：”“注意：”“大家：”等正常台词冒号
_EMOTION_LINE = re.compile(
    r"^\s*([\[【(（]?)\s*([A-Za-z][A-Za-z _-]{0,30}|[\u4e00-\u9fff]{1,6})\s*([\]】)）]?)\s*[：:]\s*(.*)$"
)
_EN_NEUTRAL_ALIASES: frozenset[str] = frozenset("calm relaxed chill normal plain quiet peaceful".split())
_EN_UNKNOWN_EMOTION_WORDS: frozenset[str] = frozenset(
    (
        "sigh gasp panic panicked laugh laughing giggle relief disbelief stunned dazed bitter "
        "shyly happily sadly angrily nervously excitedly awkwardly fear joy anger sorrow grief "
        "guilty ashamed jealous touched moved despair hopeful awe chuckle smile smiling grin "
        "pout pouting whine groan embarrassment frustration annoyance boredom"
    ).split()
)
_ZH_EMOTION_MAP: Dict[str, Emotion] = {
    **dict.fromkeys(
        "平静 淡定 普通 正常 平和 冷静 自然 淡然 释然 感慨 唏嘘 感叹 纠结 复杂 思索 嘀咕 嘟囔 小声 轻声".split(),
        Emotion.NEUTRAL,
    ),
    **dict.fromkeys(
        "开心 高兴 愉快 喜悦 快乐 欣喜 满足 庆幸 安心 松口气 松了口气 窃喜 暗喜 傻笑 微笑".split(), Emotion.HAPPY
    ),
    **dict.fromkeys("兴奋 激动 亢奋 狂喜 振奋 雀跃 期待".split(), Emotion.EXCITED),
    **dict.fromkeys("害羞 羞涩 不好意思 脸红 扭捏 娇羞 羞恼 娇嗔 羞愧".split(), Emotion.SHY),
    **dict.fromkeys("尴尬 窘迫 心虚 社死 难为情 汗颜".split(), Emotion.EMBARRASSED),
    **dict.fromkeys("无语 无奈 汗 麻了 叹气 吐槽 苦笑 干笑 冷汗 扶额 头大".split(), Emotion.SPEECHLESS),
    **dict.fromkeys(
        "害怕 紧张 惊恐 恐惧 慌张 惊慌 心慌 发怵 吓一跳 受惊 吓坏 慌神 发抖 胆怯 担心 担忧 焦虑".split(), Emotion.SCARED
    ),
    **dict.fromkeys("惊讶 吃惊 震惊 意外 诧异 愕然 好奇 呆住 怔住 惊呼 惊叹 傻眼".split(), Emotion.SURPRISED),
    **dict.fromkeys("困惑 疑惑 迷茫 懵 发懵 不解 纳闷 茫然 迷糊".split(), Emotion.CONFUSED),
    **dict.fromkeys("疲惫 累 困 心累 疲倦 困倦 乏力 犯困 无聊 倦怠".split(), Emotion.TIRED),
    **dict.fromkeys(
        "难过 伤心 委屈 沮丧 失落 悲伤 郁闷 遗憾 惋惜 心疼 叹息 低落 懊恼 懊悔 后悔 心酸 难受".split(), Emotion.SAD
    ),
    **dict.fromkeys("哭泣 大哭 流泪 哭 呜咽 泪目 崩溃 痛哭".split(), Emotion.CRYING),
    **dict.fromkeys("生气 愤怒 恼火 气愤 火大 暴躁 不爽 急眼 恼怒 气急 狂怒 抓狂 暴怒 咬牙".split(), Emotion.ANGRY),
    **dict.fromkeys("得意 骄傲 自豪 傲娇 坏笑 偷笑 调皮 戏谑 狡黠 自信 神气".split(), Emotion.SMUG),
    **dict.fromkeys("严肃 认真 专注 凝重 郑重 正经 果断 坚定 沉思".split(), Emotion.SERIOUS),
    **dict.fromkeys("嫌弃 厌恶 恶心 反感 鄙视".split(), Emotion.DISGUSTED),
    **dict.fromkeys("喜欢 喜爱 感动 宠溺 温柔 贴心 欣慰".split(), Emotion.LOVE),
}
_ZH_DEGREE_PREFIXES: Tuple[str, ...] = tuple("有点 有些 略微 超级 非常 特别 十分 略 微 好 超 很 太".split())


def _is_known_en_emotion_word(word: str) -> bool:
    """判断单个英文词是否属于合法情绪枚举、近义词或常见英文情绪词（排除 PlayerA 等玩家昵称）。"""
    lowered = word.strip().lower()
    if not lowered:
        return False
    coerced, note = coerce_emotion(lowered)
    if not note or coerced is not Emotion.NEUTRAL:
        return True
    return lowered in _EN_NEUTRAL_ALIASES or lowered in _EN_UNKNOWN_EMOTION_WORDS


def _parse_emotion_prefix(line: str) -> Optional[Tuple[Emotion, str, str]]:
    """识别并剥除行首中英文情绪标签，返回 ``(情绪枚举, 剩余台词, 改写说明)``；普通冒号台词返回 ``None``。

    触发条件与防误剥顺序：
    1. 先匹配行首可选成对括号与冒号；括号不成对时直接按普通台词放行。
    2. 若前缀为短中文词，仅当命中受控中文情绪词表（含可选程度副词）时剥除并映射枚举（无专属枚举词归 neutral），
       防止把“问题是：…”“注意：…”“大家：…”等正常口播句子误剥。
    3. 若前缀为英文，仅对已知英文情绪词、含空格/连字符的多词情绪标签或括号小写标签剥除收敛，
       防止把“PlayerA：…”“Player_abc：…”等玩家名误当成情绪标签吞掉。
    """
    match = _EMOTION_LINE.match(line)
    if match is None:
        return None
    open_bracket, raw_tag, close_bracket, rest = match.groups()
    if bool(open_bracket) != bool(close_bracket):
        return None
    tag = raw_tag.strip()
    rest_text = rest.strip()
    if not tag:
        return None
    if "\u4e00" <= tag[0] <= "\u9fff":
        mapped = _ZH_EMOTION_MAP.get(tag)
        if mapped is None:
            for prefix in _ZH_DEGREE_PREFIXES:
                if tag.startswith(prefix) and len(tag) > len(prefix):
                    mapped = _ZH_EMOTION_MAP.get(tag[len(prefix) :])
                    if mapped is not None:
                        break
        if mapped is None:
            return None
        return mapped, rest_text, f"{tag!r} 为中文情绪前缀，按 {mapped.value} 处理"
    if _is_known_en_emotion_word(tag):
        emotion, note = coerce_emotion(tag)
        return emotion, rest_text, note
    has_space_or_hyphen = " " in tag or "-" in tag
    tokens = [tok for tok in re.split(r"[\s_-]+", tag) if tok]
    has_emotion_token = any(_is_known_en_emotion_word(tok) for tok in tokens)
    is_bracketed_lower = bool(open_bracket) and tag == tag.lower()
    if has_space_or_hyphen or has_emotion_token or is_bracketed_lower:
        emotion, note = coerce_emotion(tag)
        return emotion, rest_text, note
    return None


#: 一次反应最多拆成几行（每行一个情绪）：再多就成了讲一段，那是 Planner 的活
_MAX_LINES = 3
#: 整行都包在括号里的是旁白或动作说明（"（挠头）"），不是要念出来的话
_STAGE_DIRECTION = re.compile(r"^[（(【\[].*[）)】\]]$")
#: 游戏事件写入即时反应背景的短窗去重时长（毫秒）：覆盖死亡/本能收场瞬间连发的多条同源重复文案
_GAME_NOTE_DEDUP_WINDOW_MS = 15_000
#: 死亡系统消息或游戏系统播报里的确凿死讯特征词（排除玩家游戏公屏，仅用于短窗内同源死亡记录去重折叠）
_DEATH_NOTE_MARKERS: Tuple[str, ...] = (
    "被杀死了",
    "杀死了",
    "被炸死了",
    "炸死了",
    "射死了",
    "摔死了",
    "被烧死了",
    "烧死了",
    "淹死了",
    "溺死了",
    "饿死了",
    "窒息而死",
    "窒息在墙里",
    "从高处摔落",
    "落地过猛",
    "试图在岩浆里游泳",
    "在岩浆中游泳",
    "掉出了这个世界",
    "坠落而死",
    "在火焰中燃烧",
    "浴火焚身",
    "被火焰烧死",
    "被雷劈死",
    "被魔法杀死",
    "被刺死了",
    "凋零了",
    "阵亡",
)
#: 无具体凶手/原因的泛称死亡文案（同窗内有更具体的死因说明时优先被替换）
_GENERIC_DEATH_TEXTS: frozenset[str] = frozenset({"死了", "死了：被杀死了", "角色死了", "角色死了（被杀死了）"})
#: 死亡状态副产物关键词（仅汇报任务中止/本能收场而未给具体死因，优先级严格低于带具体死因的死亡文案）
_DEATH_STATUS_ONLY_HINTS: Tuple[str, ...] = ("任务", "中止", "中断", "取消", "收场", "停了", "角色不在了")
#: 具体死因特征词（区别于纯任务中止说明或泛称“被杀死了”）
_SPECIFIC_DEATH_CAUSE_MARKERS: Tuple[str, ...] = tuple(marker for marker in _DEATH_NOTE_MARKERS if marker != "被杀死了")


def _normalize_game_note(text: str) -> str:
    """归一化游戏背景条目文本，供短窗去重比对。"""
    return " ".join((text or "").split())


def _is_player_chat_note(text: str) -> bool:
    """判断游戏背景条目是否为玩家游戏公屏发言（不参与系统死亡/本能收场去重折叠）。"""
    return text.startswith("玩家 ")


def _is_death_related_note(text: str) -> bool:
    """判断非玩家游戏公屏的游戏条目是否属于死亡或因角色死亡导致的本能收场系统消息。"""
    if text.startswith(("死了", "角色死了")):
        return True
    if text.startswith("急事处理完了") and "角色不在了" in text:
        return True
    if text.startswith("系统消息") and any(marker in text for marker in _DEATH_NOTE_MARKERS):
        return True
    return False


def _has_specific_death_cause(text: str) -> bool:
    """判断死亡文本是否包含具体死因（排除泛称“被杀死了”以及仅汇报任务中止/收场的状态副产物）。"""
    if text in _GENERIC_DEATH_TEXTS:
        return False
    if any(hint in text for hint in _DEATH_STATUS_ONLY_HINTS):
        return False
    if text.startswith("系统消息"):
        return "被杀死了" not in text and any(marker in text for marker in _SPECIFIC_DEATH_CAUSE_MARKERS)
    if text.startswith("死了："):
        detail = text.removeprefix("死了：").strip()
        return bool(detail) and detail != "被杀死了"
    if text.startswith(("角色死了（", "角色死了(")):
        detail = text[5:].rstrip("）)").strip()
        return bool(detail) and detail != "被杀死了"
    return False


def _death_note_priority(text: str) -> Tuple[int, int]:
    """比较同窗内多条死亡相关系统消息的信息完整度。

    优先级（从高到低）：
    - 3 档：含具体死因的明确死亡消息或系统死讯播报（如“死了：被蜘蛛杀死了”“系统消息：角色从高处摔落”）；
    - 2 档：明确死亡但无具体死因的泛称文案（如“死了：被杀死了”“角色死了”）；
    - 1 档：因死亡产生的状态/任务副产物（如“急事处理完了：角色不在了…”“角色死了（任务已中止）”）。
    """
    if text.startswith("急事处理完了") and "角色不在了" in text:
        return (1, len(text))
    if _has_specific_death_cause(text):
        return (3, len(text))
    if any(hint in text for hint in _DEATH_STATUS_ONLY_HINTS):
        return (1, len(text))
    return (2, len(text))


@dataclass(frozen=True)
class _Record:
    """即时反应自己留的一条最近记录：弹幕、她说过的话、白话的游戏条目。"""

    at_ms: int
    kind: str  # viewer / speech / game
    text: str
    sender: str = ""
    is_player_chat: bool = False


@dataclass(frozen=True)
class Trigger:
    """一个高光或突发由头：冷却按 ``key`` 分桶（如 ``sighting:boss`` / ``sighting:rare_ore`` / ``body:died`` / ``body:attacked_high_risk``）。"""

    at_ms: int
    key: str
    text: str
    urgent: bool = True
    refresh_scene: bool = False
    kind: str = ""
    cooldown_ms: Optional[int] = None
    game: str = ""


def _reaction_dispatch_level(triggers: Sequence[Trigger]) -> Tuple[int, bool]:
    """按触发由头判定即时反应语音优先级与是否开启二级硬打断。

    - 含非自选意外阵亡（``kind == "died"`` 或 ``key == "body:died"``）→ P3 紧急且允许二级硬打断
      （只掐断正在念的 P0 普通独白/解说，绝不掐断 P1 高光或 P2 观众回复）；
    - 其余高光目击 / 稀罕发现（``rare_sighted`` / ``milestone`` 等）→ P1 高光，仅走一级清待播不硬打断。
    """
    is_emergency = any(
        (trigger.kind == "died" and trigger.key != "body:died_intentional") or trigger.key == "body:died"
        for trigger in triggers
    )
    if is_emergency:
        return SPEECH_PRIORITY_EMERGENCY, True
    return SPEECH_PRIORITY_HIGHLIGHT, False


class Mouth:
    """即时反应：攒由头、拼事实快照、生成一句、兜底后经发声分发器出声。"""

    def __init__(
        self,
        config: StreamerMouthConfig,
        *,
        llm_service: Any,
        prompt_service: Any,
        speech: Any,
        room_state: Any,
        persona: Dict[str, str],
        speech_max_chars: int,
        word_filter: Optional[WordFilter],
        goals_provider: Callable[[], Sequence[GoalLine]],
        segment_provider: Callable[[], str],
        scene_reader: Callable[[], Awaitable[str]],
        is_live: Callable[[], bool],
        profile: str = "replier",
        clock: Callable[[], int] = now_ms,
        recent_speeches_provider: Optional[Callable[[], Sequence[str]]] = None,
        on_mouth_spoken: Optional[Callable[[str, int, str], None]] = None,
        on_mouth_missed: Optional[Callable[[Trigger], None]] = None,
    ) -> None:
        """依赖全部构造注入：LLM、提示词、发声分发器（``dispatch_reaction``）、房间态势（``last_speech_ms`` /
        ``activity_line`` / ``record_speech``），以及事实快照各段的数据来源。"""
        self._config = config
        self._llm = llm_service
        self._prompt = prompt_service
        self._speech = speech
        self._room_state = room_state
        self._persona = persona
        self._speech_max_chars = speech_max_chars
        self._word_filter = word_filter
        self._goals_provider = goals_provider
        self._segment_provider = segment_provider
        self._scene_reader = scene_reader
        self._is_live = is_live
        self._profile = profile
        self._clock = clock
        self._recent_speeches_provider = recent_speeches_provider
        self._on_mouth_spoken = on_mouth_spoken
        self._on_mouth_missed = on_mouth_missed
        self._logger = get_logger("StreamerAgent.Mouth")

        # 最近记录多留一些：游戏条目多时她说过的话也不至于被挤出去
        self._records: Deque[_Record] = deque(maxlen=max(30, config.history_items * 3))
        # 单独保留最近说过的台词：高频身体/游戏事件刷屏时，她刚说过的话仍保底留在事实快照与复读闸里
        self._speeches: Deque[str] = deque(maxlen=20)
        # 单独保留近期玩家游戏公屏发言：高频本能/系统日志刷满 _records 时仍保底进入事实快照
        self._player_chats: Deque[Tuple[int, str]] = deque(maxlen=6)
        self._pending: List[Trigger] = []
        # 同一游戏的危险反应从生成到音频首块共用一个场景失效令牌；发放与作废收拢在 scene_token
        self._scene_tokens = SceneTokenIssuer()
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        # 每类由头上次反应（或决定不说）的时刻：冷却期内同类只记进事实快照
        self._last_reacted: Dict[str, int] = {}
        self._scene_brief = ""
        self._scene_at_ms = 0

    # ---------------- 记录与触发（主播 Agent 调） ----------------

    def note_viewer(self, sender: str, text: str, at_ms: Optional[int] = None) -> None:
        self._records.append(_Record(at_ms or self._clock(), "viewer", text, sender))

    def note_speech(self, text: str, at_ms: Optional[int] = None) -> None:
        ts = at_ms or self._clock()
        self._records.append(_Record(ts, "speech", text))
        if text and text.strip():
            self._speeches.append(text.strip())

    def note_game(self, text: str, at_ms: Optional[int] = None, *, is_player_chat: bool = False) -> None:
        """记一条游戏侧背景事实；短窗内对完全相同或同源重复的死亡/本能收场系统消息去重，不误吞玩家游戏公屏。"""
        cleaned = _normalize_game_note(text)
        if not cleaned:
            return
        ts = at_ms if at_ms is not None else self._clock()
        player_chat = is_player_chat or _is_player_chat_note(cleaned)
        if player_chat:
            self._records.append(_Record(ts, "game", cleaned, is_player_chat=True))
            self._player_chats.append((ts, cleaned))
            return

        # 死亡瞬间会并发涌入多条同文或同源的本能收场/死亡系统消息：在短时间窗内查重并折叠，
        # 优先保留信息更全或最新的一条，避免把近期同伴游戏公屏与前序现场挤出事实快照
        incoming_death = _is_death_related_note(cleaned)
        existing_records = list(self._records)
        matched_indices: List[int] = []
        best_existing: Optional[_Record] = None
        for idx, rec in enumerate(existing_records):
            if rec.kind != "game" or rec.is_player_chat:
                continue
            if ts - rec.at_ms > _GAME_NOTE_DEDUP_WINDOW_MS or rec.at_ms - ts > _GAME_NOTE_DEDUP_WINDOW_MS:
                continue
            rec_norm = _normalize_game_note(rec.text)
            if rec_norm == cleaned or (incoming_death and _is_death_related_note(rec_norm)):
                matched_indices.append(idx)
                if best_existing is None or (
                    incoming_death
                    and _death_note_priority(rec_norm) >= _death_note_priority(_normalize_game_note(best_existing.text))
                ):
                    best_existing = rec

        if matched_indices:
            chosen_text = cleaned
            chosen_ts = ts
            if incoming_death and best_existing is not None:
                best_norm = _normalize_game_note(best_existing.text)
                if _death_note_priority(best_norm) > _death_note_priority(cleaned):
                    # 已有同窗死亡条目包含更具体死因时，保留更完整的文案并忽略泛称/本能收场副产物
                    chosen_text = best_norm
                    chosen_ts = max(ts, best_existing.at_ms)
            kept = [rec for idx, rec in enumerate(existing_records) if idx not in matched_indices]
            kept.append(_Record(chosen_ts, "game", chosen_text, is_player_chat=False))
            self._records.clear()
            self._records.extend(kept)
            return

        self._records.append(_Record(ts, "game", cleaned, is_player_chat=False))

    def react(
        self,
        key: str,
        text: str,
        *,
        urgent: bool = True,
        refresh_scene: bool = False,
        at_ms: Optional[int] = None,
        kind: str = "",
        cooldown_ms: Optional[int] = None,
        game: str = "",
    ) -> None:
        """记一个高光或突发由头并唤醒生成循环；不阻塞调用方（事件回调里直接调）。"""
        self._pending.append(Trigger(at_ms or self._clock(), key, text, urgent, refresh_scene, kind, cooldown_ms, game))
        self._wake.set()

    def end_danger(self, game: str) -> None:
        """角色换场时撤回旧的受击反应，保留死亡播报、目击和其他游戏的反应。"""
        self._pending = [t for t in self._pending if t.key != HIGH_RISK_ATTACKED_KEY or t.game != game]
        if self._scene_tokens.invalidate(game):
            self._last_reacted.pop(HIGH_RISK_ATTACKED_KEY, None)
        self._scene_brief, self._scene_at_ms = "", 0

    def reset(self) -> None:
        """场次边界：清掉上一场的记录、由头、冷却与现场，开播后从头记。"""
        self._records.clear()
        self._speeches.clear()
        self._player_chats.clear()
        self._pending.clear()
        self._scene_tokens.invalidate_all()
        self._last_reacted.clear()
        self._scene_brief, self._scene_at_ms = "", 0

    # ---------------- 生命周期 ----------------

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="StreamerAgent.Mouth")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        """单飞循环：被唤醒后稍等片刻把连发的由头并起来，一次只生成一句。"""
        while True:
            await self._wake.wait()
            await asyncio.sleep(_DEBOUNCE_S)
            self._wake.clear()
            triggers, self._pending = self._pending, []
            if not triggers:
                continue
            try:
                await self.react_once(triggers)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 一句反应失败不能拖垮即时反应
                self._logger.exception(f"即时反应生成失败: {exc}")

    # ---------------- 一次反应 ----------------

    def _cooldown_for(self, trigger: Trigger) -> int:
        """解析单条由头的有效冷却时长：显式冷却优先，其次高危受击独立桶默认，最后回落配置同类冷却。"""
        if trigger.cooldown_ms is not None:
            return max(0, int(trigger.cooldown_ms))
        if trigger.key == HIGH_RISK_ATTACKED_KEY:
            return max(self._config.same_kind_cooldown_ms, HIGH_RISK_ATTACKED_COOLDOWN_MS)
        return self._config.same_kind_cooldown_ms

    async def react_once(self, triggers: Sequence[Trigger]) -> Optional[str]:
        """对一批由头生成一句并出声；返回说出口的台词，没说返回 None。"""
        if not self._is_live():
            self._notify_missed(triggers)
            return None
        now = self._clock()
        fresh: List[Trigger] = []
        missed: List[Trigger] = []
        for trigger in triggers:
            if now - trigger.at_ms > _MAX_REACTION_AGE_MS:
                if trigger.kind == "died":
                    self._logger.info(f"死亡即时反应已过时效，不再作为当前事件播报（冷却键={trigger.key}）")
                missed.append(trigger)
                continue
            cooldown = self._cooldown_for(trigger)
            last_at = self._last_reacted.get(trigger.key)
            if last_at is not None and (now - last_at) < cooldown:
                if trigger.kind == "died":
                    self._logger.info(f"死亡即时反应在冷却期内，本次不重复播报（冷却键={trigger.key}）")
                missed.append(trigger)
                continue
            fresh.append(trigger)
        if not fresh:
            self._notify_missed(missed)
            return None
        for trigger in fresh:
            self._last_reacted[trigger.key] = now

        danger = next((t for t in fresh if t.key == HIGH_RISK_ATTACKED_KEY), None)
        scene_token: Optional[SceneToken] = None
        priority, allow_hard_interrupt = _reaction_dispatch_level(fresh)
        if danger is not None and not allow_hard_interrupt:
            scene_token = self._scene_tokens.issue(danger.game)

        await self._refresh_scene(force=any(trigger.refresh_scene for trigger in fresh))
        if scene_token is not None and scene_token.invalidated:
            self._notify_missed(fresh)
            return None
        started = self._clock()
        messages = self._messages(fresh)
        system_prompt = self._system_prompt()
        response = await self._llm.generate(messages, system=system_prompt, profile=self._profile)
        generated = self._clock()
        if scene_token is not None and scene_token.invalidated:
            self._logger.info("现场已变，放弃生成中的受击反应")
            self._notify_missed(fresh)
            return None
        if not response.ok:
            self._logger.warning(f"即时反应生成失败: {response.error or 'unknown'}")
            self._notify_missed(fresh)
            return None
        segments = self._parse(response.content or "")
        if not segments:
            self._logger.info(f"即时反应选择不说：由头={self._trigger_text(fresh)}")
            self._notify_missed(fresh)
            return None
        segments = self._guard(segments)
        if not segments:
            self._notify_missed(fresh)
            return None
        # 出口命中本场近逐字复读时，不直接吞掉整句：先把撞车原话退给表达模型换个说法重说一次，
        # 模型决定沉默或重说后仍撞车才放弃出声
        earlier_lines = self._earlier_speeches()
        repeat = find_verbatim_repeat("\n".join(line for _, line in segments), earlier_lines)
        if repeat is not None:
            segments, response, generated = await self._rephrase_verbatim(
                messages=messages,
                system_prompt=system_prompt,
                first_raw=response.content or "",
                repeat=repeat,
                earlier_lines=earlier_lines,
                fallback_response=response,
                fallback_generated=generated,
            )
            if not segments:
                self._notify_missed(fresh)
                return None
        text = "".join(line for _, line in segments)
        (first_emotion, first_text), rest = segments[0], segments[1:]
        event_at = min(trigger.at_ms for trigger in fresh)
        if self._clock() - event_at > _MAX_REACTION_AGE_MS:
            self._logger.info(f"反应生成太慢，已过时效，不说了: {text}")
            self._notify_missed(fresh)
            return None
        # 延迟日志等这句真轮到播放时再记：被前一句压着排队的那段也算进"从事件到开始播"
        on_started = partial(
            self._log_started, text, self._trigger_text(fresh), generated - started, event_at, self._clock()
        )
        if scene_token is not None and scene_token.invalidated:
            self._notify_missed(fresh)
            return None
        utterance_id = await self._speech.dispatch_reaction(
            first_text,
            emotion=first_emotion.value,
            emotion_intensity=0.7,
            wait_ms=self._config.reaction_ttl_ms,
            gap_ms=self._config.min_gap_ms,
            priority=priority,
            allow_hard_interrupt=allow_hard_interrupt,
            round_id=f"mouth_{started}",
            llm_request_id=response.request_id or None,
            on_started=on_started,
            scene_token=scene_token,
            follow_ups=[(line, emotion.value) for emotion, line in rest],
        )
        if utterance_id is None:
            self._notify_missed(fresh)
            return None
        spoken_at = self._clock()
        self._room_state.record_speech(spoken_at)
        if hasattr(self._room_state, "note_spoken"):
            self._room_state.note_spoken(text)
        if self._on_mouth_spoken is not None:
            trigger_summary = self._trigger_text(fresh)
            for _, seg_line in segments:
                self._on_mouth_spoken(seg_line, spoken_at, trigger_summary)
        return text

    def _notify_missed(self, triggers: Sequence[Trigger]) -> None:
        """把这次没有实际出声的由头交给宿主，供需要兜底的事件（如主动死亡说明）补位。"""
        callback = self._on_mouth_missed
        if callback is None:
            return
        for trigger in triggers:
            try:
                callback(trigger)
            except Exception as exc:  # noqa: BLE001 - 旁路回调失败不阻断即时反应循环
                self._logger.warning(f"即时反应未出声回调执行异常（已忽略）: {exc}", exc=True)

    def _log_started(self, text: str, trigger_text: str, generate_ms: int, event_at_ms: int, ready_at_ms: int) -> None:
        """这句轮到播放（交给 TTS）时记一条：生成用了多久、等前一句等了多久、从事件到开始播一共多久。"""
        now = self._clock()
        self._logger.info(
            f"即时反应：{text}（由头：{trigger_text}；生成 {generate_ms}ms，等前一句 {now - ready_at_ms}ms，"
            f"从事件到开始播 {now - event_at_ms}ms）"
        )

    # ---------------- 输入 ----------------

    def _system_prompt(self) -> str:
        """系统提示词只有人设和规矩：人设、说话风格、边界栏随人设配置变，"被问到是不是真人时坦白是 AI"
        写死在模板里；不带长期笔记（即时反应不拿任何记忆），整场内容不变，前缀稳定。"""
        return self._prompt.render(
            MOUTH_TEMPLATE,
            bot_name=self._persona.get("bot_name", "麦麦"),
            personality=self._persona.get("personality", ""),
            style_constraints=self._persona.get("style_constraints", ""),
            max_chars=str(self._speech_max_chars or 60),
            emotions="、".join(emotion.value for emotion in Emotion),
            boundaries_rule=self._boundaries_rule(),
        )

    def _boundaries_rule(self) -> str:
        """把人设里的边界栏接成规矩列表里的一行；人设里没写（空串或只有空白）时整行省略，不留空行。

        措辞与多行折成一行的规则都归 ``persona_rules``，三条说话通路（Planner、Replier、即时反应）同源，
        这里只补规矩列表自己的格式：开头的换行加列表记号。模板把返回值直接接在上一条规矩的句末，
        所以空串时那条规矩后面什么都不多，非空时多出一条独立的规矩行。
        """
        line = boundaries_line(self._persona.get("boundaries", ""))
        return f"\n- {line}" if line else ""

    @staticmethod
    def _trigger_text(triggers: Sequence[Trigger]) -> str:
        return "；".join(dict.fromkeys(trigger.text for trigger in triggers))

    def _messages(self, triggers: Sequence[Trigger]) -> List[Dict[str, str]]:
        """最近记录按对话排开（她说过的是 assistant），最后一条附事实快照与由头。"""
        messages: List[Dict[str, str]] = []
        recent = list(self._records)[-self._config.history_items :] if self._config.history_items else []
        for record in recent:
            if record.kind == "speech":
                messages.append({"role": "assistant", "content": record.text})
            elif record.kind == "viewer":
                messages.append({"role": "user", "content": f"弹幕 {record.sender}：{record.text}"})
            else:
                messages.append({"role": "user", "content": f"（游戏里：{record.text}）"})
        card = build_scene_card(self._scene_inputs(triggers), max_chars=self._config.card_max_chars)
        messages.append(
            {"role": "user", "content": f"【现场】\n{card}\n\n轮到你了：想说就说一句，没什么想说的就只输出{_SILENCE}"}
        )
        return messages

    def _scene_inputs(self, triggers: Sequence[Trigger]) -> SceneInputs:
        now = self._clock()
        try:
            goals = list(self._goals_provider())
        except Exception as exc:  # noqa: BLE001 - 某段读不到只省这一段
            self._logger.warning(f"读手上的目标失败: {exc}", exc=True)
            goals = []
        try:
            segment = self._segment_provider() or ""
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(f"读当前环节失败: {exc}", exc=True)
            segment = ""
        return SceneInputs(
            now_ms=now,
            trigger="刚才游戏里：" + self._trigger_text(triggers),
            scene_brief=self._scene_brief,
            scene_brief_ms=self._scene_at_ms,
            goals=goals,
            recent_events=[(record.at_ms, record.text) for record in self._records if record.kind == "game"],
            recent_player_chats=list(self._player_chats),
            segment_title=segment,
            # 观众进房名单只由规划器负责欢迎；即时反应不读进房名单，免得因游戏小事开口时顺嘴二次欢迎
            room_activity=self._room_state.activity_line(include_enters=False),
            recent_speeches=self._earlier_speeches(),
        )

    async def _refresh_scene(self, *, force: bool) -> None:
        """一句话现场最多按间隔重读一次；现场一下子变了（死亡、重生、换维度）时立即重读。"""
        now = self._clock()
        if not force and self._scene_brief and now - self._scene_at_ms < self._config.scene_refresh_ms:
            return
        try:
            brief = await self._scene_reader()
        except Exception as exc:  # noqa: BLE001 - 读不到就用旧的，事实快照里会写明是多久前看的
            self._logger.warning(f"读一句话现场失败: {exc}", exc=True)
            return
        if brief:
            self._scene_brief, self._scene_at_ms = brief, now

    # ---------------- 输出 ----------------

    def _parse(self, content: str) -> List[Tuple[Emotion, str]]:
        """取前几行非空输出，逐行拆成（情绪, 台词）；首行是"[沉默]"或没有输出时返回空列表。

        拆不出情绪的行沿用上一行的情绪（第一行按 neutral）——标签漏写只让表情少切一次，
        不丢台词；中途出现"[沉默]"就到此为止；整行包在括号里的旁白不念。
        """
        lines = [part.strip() for part in content.splitlines() if part.strip()]
        segments: List[Tuple[Emotion, str]] = []
        current = Emotion.NEUTRAL
        for line in lines:
            if len(segments) >= _MAX_LINES or _SILENCE in line or "【沉默】" in line:
                break
            parsed_prefix = _parse_emotion_prefix(line)
            if parsed_prefix is not None:
                # 识别到行首中英文情绪标签时更新当前行情绪并剥除标签前缀，防止“害羞：”之类直念进语音合成
                current, line, note = parsed_prefix
                if note:
                    self._logger.debug(f"即时反应情绪标签收敛（标签已剥除不念）: {note}")
            if line and not _STAGE_DIRECTION.match(line):
                segments.append((current, line))
        return segments

    def _earlier_speeches(self) -> List[str]:
        """本场最近已说出口的台词（含规划器台词与即时反应自己，旧→新），不被高频游戏事件挤掉。"""
        merged: List[str] = []
        if self._recent_speeches_provider is not None:
            try:
                for item in self._recent_speeches_provider():
                    cleaned = (item or "").strip()
                    if cleaned and (not merged or merged[-1] != cleaned):
                        merged.append(cleaned)
            except Exception as exc:  # noqa: BLE001 - 外部台词源异常时退回本地记录
                self._logger.warning(f"读本场已说台词失败，退回本地记录: {exc}", exc=True)
        for source in (self._speeches, (record.text for record in self._records if record.kind == "speech")):
            for item in source:
                cleaned = (item or "").strip()
                if cleaned and cleaned not in merged[-6:]:
                    merged.append(cleaned)
        return merged[-20:]

    async def _rephrase_verbatim(
        self,
        *,
        messages: List[Dict[str, str]],
        system_prompt: str,
        first_raw: str,
        repeat: VerbatimRepeat,
        earlier_lines: Sequence[str],
        fallback_response: Any,
        fallback_generated: int,
    ) -> Tuple[List[Tuple[Emotion, str]], Any, int]:
        """初稿与更早台词近逐字重合时，退回给表达模型换一句不同的短反应重说一次。"""
        self._logger.info(
            f"即时反应初稿命中近逐字复读（重合度 {repeat.ratio:.2f}），打回换说法重说: {repeat.sentence!r}"
        )
        retry_prompt = (
            f"刚才想说的「{repeat.sentence}」你前面已经几乎原样说过了（前面说的是「{repeat.earlier}」）。"
            f"对这次的由头换个不同的切入点重说一句，别重复刚才那句；实在没别的好说就只输出{_SILENCE}"
        )
        retry_messages = [
            *messages,
            {"role": "assistant", "content": first_raw},
            {"role": "user", "content": retry_prompt},
        ]
        try:
            retried = await self._llm.generate(retry_messages, system=system_prompt, profile=self._profile)
        except Exception as exc:  # noqa: BLE001 - 重说异常不炸主循环，按放弃这句处理
            self._logger.warning(f"即时反应近逐字重说调用异常，放弃本句: {exc}", exc=True)
            return [], fallback_response, fallback_generated
        generated = self._clock()
        if not retried.ok:
            self._logger.warning(f"即时反应近逐字重说失败，放弃本句: {retried.error or 'unknown'}")
            return [], retried, generated
        segments = self._parse(retried.content or "")
        if not segments:
            self._logger.info("即时反应近逐字打回后改选沉默")
            return [], retried, generated
        segments = self._guard(segments)
        if not segments:
            return [], retried, generated
        still_repeat = find_verbatim_repeat("\n".join(line for _, line in segments), earlier_lines)
        if still_repeat is not None:
            self._logger.info(
                f"即时反应重说后仍近逐字复读（重合度 {still_repeat.ratio:.2f}），放弃本句: {still_repeat.sentence!r}"
            )
            return [], retried, generated
        return segments, retried, generated

    def _guard(self, segments: List[Tuple[Emotion, str]]) -> List[Tuple[Emotion, str]]:
        """长度按句累计到预算、敏感词过滤；不过关返回空列表（直接丢弃不重试）。

        长度：第一句照常按预算截（截不出完整句时整句保留）；后面的句子放得下才要，放不下整句
        不要，不截成半句——跨行预算是即时反应自己的算法，逐行出口检查交给 speech_guard 的
        :func:`guard`（此处不截短，只查敏感词）。命中"整条丢弃"就整段丢。
        """
        budget = self._speech_max_chars
        welcomed = getattr(self._room_state, "welcomed_names", ())
        kept: List[Tuple[Emotion, str]] = []
        used = 0
        for emotion, raw_line in segments:
            # 已被任一出口欢迎过的人，即时反应不再顺嘴欢迎第二遍；只剩欢迎语的行直接略过
            line, stripped_greeting = strip_duplicate_greetings(raw_line, welcomed)
            if stripped_greeting and not line:
                self._logger.info(f"即时反应的台词仅含重复欢迎，已剥除: {raw_line!r}")
                continue
            if budget > 0:
                if not kept:
                    line = fit_to_budget(line, budget)
                elif used + len(line) > budget:
                    break
            verdict = guard(line, speech_max_chars=0, word_filter=self._word_filter)
            if verdict.text is None:
                self._logger.info("即时反应的台词命中敏感词，整段丢弃")
                return []
            kept.append((emotion, verdict.text))
            used += len(verdict.text)
        return kept
