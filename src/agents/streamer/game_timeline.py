"""游戏事件时间线：游戏/身体/聊天事件的"写入 → 折叠 → 出口"全链承载。

主播侧的游戏事件链（写入与折叠、把时间线行反解析回事实、行标签字面量）
集中在本模块单一承载，生产代码零手写行标签字面量：

- **写入**：``record_*`` 方法接收结构化事件字段，内部做术语脱敏（任务号/观测
  引用等内部标识不进主播上下文），构造时间线行标签（``游戏·<type>`` /
  ``遭遇·<kind>`` / 委派行；标签不带游戏名，见 ``game_label``）并暂存结构化条目；
  本类外生产代码零手写标签字面量。
- **折叠**：待写阶段同摘要在折叠窗内连发时并入最近一条只记数（"另 N 次相同"）；
  条目一经决策回合边界写进时间线就不再改写。
- **出口**：``drain`` 在决策回合边界产出本批时间线行与本批状态跃迁事实块。事实块
  直接从结构化条目渲染（保留原钟点标记），不做"字符串行 → 正则 → 事实"的反解析。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Sequence, Tuple

from src.modules.utils.time_utils import now_ms

from .term_sanitizer import sanitize_internal_terms
from .timeline import GameEventBatch, PlayerNote, TimelineTurn, note_turn

__all__ = ["GameTimeline", "keep_recent_notes", "sole_speaker_name"]

# 游戏事件同摘要折叠窗（毫秒）：待写队列里连续到达、内容相同的条目并入一条只记数。
# 覆盖游戏/身体侧按重试节奏连发同一失败摘要的典型间隔（秒级到一分多钟）
_GAME_EVENT_FOLD_WINDOW_MS = 90_000

# 待写队列上限（条）。决策回合长期不发生时防无界增长；溢出丢最旧
_PENDING_GAME_EVENTS_MAX = 200

# 场次内同类事件压制名单：叙事价值低、一晚重复几十次的游戏进展类型，免费条数用完后不再写入。
# milestone 收录步进完成、换存档、生物倒下这类"干成了小事"的上报——头几条照常是新闻，之后不再逐条
# 进时间线；开箱发现稀罕宝物带 notable 高光标记，永不压制。实战发现新的高频低价值类型再加进本集合。
_THROTTLED_EVENT_TYPES = frozenset({"milestone"})

# 同类型事件免费写入条数：达到后的同类条目直接丢弃（不进待写队列）；场次边界清零重计
_REPEAT_EVENT_FREE_COUNT = 2

# 带产出语义的步进行（正文说清拿到了什么/做成了什么/收进背包）单独的免费条数：与纯位移步进
# （"走到了矿洞口"这类）分开计数——转圈测试连发几十条位移步进时，产出行有自己的额度不被挤出局。
# 这类行是规划器核对"最后一步产出了什么"的主要材料。实战发现新的产出句式再加进本元组。
_OUTPUT_STEP_MARKERS = ("拿到了", "做成了", "收进背包")
_OUTPUT_EVENT_FREE_COUNT = 8

#: 状态跃迁类事件种类：身体遭遇线（game.body.*）的死亡/重生/临时任务开始与结束，
#: 游戏进展线（game.*）的交付/升级上报（任务结束或卡住待定夺）
_STATE_KINDS = frozenset({"died", "respawned", "reflex_started", "reflex_finished", "report"})

#: 需要立即打断场外闲聊余温、优先处置眼下游戏处境的突发遭遇与待定夺事件种类
_URGENT_ENCOUNTER_KINDS = frozenset(
    {"attacked", "died", "respawned", "dimension_changed", "need_unhandled", "reflex_started", "rare_sighted"}
)
_URGENT_GAME_EVENT_TYPES = frozenset({"report", "error", "attention_required", "task_alert", "auto_cancel"})

#: 事件正文按关键词命中状态跃迁（睡觉/起床/死亡/重生/任务开始与结束常以这些词出现在
#: milestone / attention_required 条目里）；挨打、聊天、剧情叙述不含这些词，不进本块
_STATE_KEYWORDS: Tuple[str, ...] = ("睡", "醒", "起床", "倒下", "死亡", "重生", "交付", "完成", "开始做")

#: 状态行最多保留条数（防批次堆积把事实块变成转储）
_MAX_STATE_LINES = 8

#: 回执摘要里背包最多列出的物品种数
_MAX_INVENTORY_ITEMS = 8

#: 交给回复器的"游戏里最近找你的人"只留这么久以内的：送礼、搭话常在上一窗发生、这一窗才接话，
#: 只看本回合会漏掉；再早的多半已经接过，留着反倒让她把旧事当新事讲
_PLAYER_NOTE_WINDOW_MS = 10 * 60_000

#: 同上，最多留这么多条（同一位玩家连说几句各占一条）
_PLAYER_NOTES_MAX = 6


@dataclass
class _PendingEntry:
    """待写的一条结构化条目：时间线行（未折叠的底稿）+ 标签/正文字段 + 折叠计数。

    折叠只发生在待写阶段：条目一经决策回合边界写进时间线就不再改写，之后到达的
    相同摘要是新的一条。``label`` / ``body`` 供事实渲染按结构化字段挑选，不走反解析。
    """

    turn: TimelineTurn
    label: str  # 行标签（``游戏·<type>`` / ``遭遇·<kind>`` / 聊天行的游戏名）
    body: str  # 行正文（标签后的话，未附折叠计数说明）
    base: str  # 未附加折叠计数说明的行原文（折叠比较键）
    arrived_ms: int
    count: int = 1
    is_chat: bool = False  # 游戏聊天行：写入后其原话随本回合说话交给回复器
    # 聊天行是谁说的：核对过的玩家写 UUID，认不出是谁的玩家聊天写 "?"，系统消息与非聊天行为空；
    # 肢体动作遭遇行写冲她做动作的玩家 UUID
    speaker: str = ""
    game: str = ""
    # 玩家找她的条目：玩家名与给回复器看的那句（聊天是"玩家 X：原话"，动作是去掉怎么接口径的事实）
    who: str = ""
    note: str = ""
    # 游戏公屏消息号：只挂在规划器看的时间线行末尾（``[id:…]``），折叠比较与交给回复器的原话都不带它
    message_id: str = ""
    # 游戏公屏行提到的她的名字（采集器按文本判定的，空串 = 没提及）：落时间线时在规划器看的行尾挂 [提及…] 标注
    mention: str = ""


def keep_recent_notes(kept: Sequence[PlayerNote], fresh: Sequence[PlayerNote], at_ms: int) -> Tuple[PlayerNote, ...]:
    """上一窗留下的与本回合新到的合在一起，只留最近几分钟、最多几条（旧→新）。

    玩家扔来东西常在上一窗写入、这一窗才接话，所以不能只看本回合。
    """
    floor = at_ms - _PLAYER_NOTE_WINDOW_MS
    recent = [note for note in (*kept, *fresh) if note.timestamp_ms >= floor]
    return tuple(recent[-_PLAYER_NOTES_MAX:])


def mark_answered(
    notes: Sequence[PlayerNote],
    who: str,
    *,
    include_chat: bool = True,
    include_actions: bool = True,
) -> Tuple[PlayerNote, ...]:
    """按互动渠道把指定玩家的待接条目标成已接过，其他玩家的条目保持不变。

    玩家游戏公屏发言（``said=True``）只有在游戏公屏发送工具真实把文字发出去后才允许标已回；
    仅完成直播间口播时只消费投掷送礼等肢体动作（``said=False``），不把尚未在游戏聊天栏回字的话误标为已接过。
    """
    return tuple(
        replace(note, answered=True)
        if (
            note.who == who
            and not note.answered
            and ((note.said and include_chat) or (not note.said and include_actions))
        )
        else note
        for note in notes
    )


def sole_speaker_name(notes: Sequence[PlayerNote]) -> str:
    """这些条目里在游戏公屏开口的只有一位玩家时返回他的名字，否则空串（两位以上开口不猜在回谁）。"""
    names = {note.who for note in notes if note.said and note.who}
    return next(iter(names)) if len(names) == 1 else ""


def answering_player(
    written: str,
    topic_summary: str,
    round_notes: Sequence[PlayerNote],
    recent_notes: Sequence[PlayerNote] = (),
) -> str:
    """她这句在回应游戏里的哪位玩家：Planner 点名的（``written``）优先；没点名时，本回合唯一在游戏公屏开口、
    话题摘要里又提到的那位；都不成立时为空串。

    只要不在回弹幕就填唯一开口的那位会张冠李戴：玩家乙扔来钻石、同一窗玩家甲在游戏公屏说"晚上好"，她要谢乙时
    会把礼谢给甲。点名的名字（"玩家甲"或"玩家 玩家甲"都认）要对得上本回合或最近几分钟找过她的玩家，对不上
    按没点名处理：不让模型编出一个人来。
    """
    names = {note.who for note in (*round_notes, *recent_notes) if note.who}
    text = written.strip()
    if text:
        bare = text.removeprefix("玩家").strip()
        return text if text in names else bare if bare in names else ""
    sole = sole_speaker_name(round_notes)
    return sole if sole and sole in topic_summary else ""


def sole_chat_player(speakers: Sequence[Tuple[str, str]]) -> Tuple[str, str]:
    """本回合游戏公屏只来自一位核对过的玩家时返回 (游戏, UUID)，否则为两个空串。

    有两位以上玩家开口、或有认不出是谁的人插话时，她这一窗说的话不算在回应某一位（不猜）。
    """
    if len(speakers) != 1 or speakers[0][1] == "?":
        return "", ""
    return speakers[0]


class GameTimeline:
    """单个 StreamerAgent 持有的游戏事件时间线（非线程安全）。

    写入方法返回脱敏后的文本，供回调处的嘴部喂料复用同一份脱敏值；委派记录只
    构造时间线行（委派行直写时间线，不进决策回合批次，也不参与事实块）。
    """

    def __init__(self) -> None:
        self._pending: List[_PendingEntry] = []
        # 场次内各事件类型已免费写入的条数（键=游戏·类型，跨游戏各自计）
        self._type_counts: Dict[str, int] = {}

    def reset(self) -> None:
        """清空待写队列与类型计数（场次开关边界：上一场的未落时间线条目不带入下一场）。"""
        self._pending.clear()
        self._type_counts.clear()

    def pending_lines(self) -> List[str]:
        """待写事件行的只读快照（已脱敏的行原文；落时间线经 ``drain``，本方法只看不取）。"""
        return [entry.base for entry in self._pending]

    def has_pending_urgent(self) -> bool:
        """待写队列中是否已有需要立即关注的突发遭遇或游戏急事上报。"""
        return any(self._is_urgent_label(entry.label) for entry in self._pending)

    @classmethod
    def has_urgent_events(cls, events: Sequence[str]) -> bool:
        """判断已渲染的事件行序列里是否包含突发遭遇或待定夺急事（供手造批次与窗口判定复用）。"""
        for line in events:
            if not line.startswith("["):
                continue
            head, sep, _ = line[1:].partition("]")
            if not sep:
                continue
            label = head.split(" ", 1)[-1]
            if cls._is_urgent_label(label):
                return True
        return False

    # ==================== 标签构造（本类外零手写标签字面量） ====================

    @staticmethod
    def game_label(game: str, event_type: str) -> str:
        """游戏进展行标签：``游戏·<type>``。

        标签不带游戏名：当前恒定单游戏，每行重复同一游戏名只是噪音；``game``
        参数保留给多游戏场景，届时标签再带名。
        """
        del game
        return f"游戏·{event_type}"

    @staticmethod
    def encounter_label(game: str, kind: str) -> str:
        """身体遭遇行标签：``遭遇·<kind>``（游戏名省略的理由同 ``game_label``）。"""
        del game
        return f"遭遇·{kind}"

    @staticmethod
    def delegation_label(agent: str) -> str:
        """委派行标签：``我在游戏里开始做``（执行者名省略的理由同 ``game_label``）。"""
        del agent
        return "我在游戏里开始做"

    @staticmethod
    def self_chat_label(game: str) -> str:
        """她自己在游戏公屏说的话：``我在游戏公屏说``（游戏名省略的理由同 ``game_label``）。"""
        del game
        return "我在游戏公屏说"

    # ==================== 写入 ====================

    def record_event(
        self, game: str, event_type: str, message: str, timestamp_ms: int, *, notable: bool = False
    ) -> str:
        """游戏进展事件（game.*）写入，返回脱敏后的正文供嘴部喂料复用。

        ``notable`` 是高光里程碑（如开箱发现稀罕宝物）：不受同类压制，恒写入。
        压制名单内的类型在免费条数用完后返回空串且不写入——调用方以空串判断
        这条不值得再喂给嘴部。
        """
        message = sanitize_internal_terms(message)
        label = self.game_label(game, event_type)
        if self._throttled(game, event_type, notable, body=message):
            return ""
        self._stage(note_turn(label, message, timestamp_ms or now_ms()), label=label, body=message)
        return message

    def record_encounter(
        self,
        game: str,
        kind: str,
        summary: str,
        resolved: bool,
        timestamp_ms: int,
        player: str = "",
        who: str = "",
    ) -> str:
        """身体遭遇事件（game.body.*）写入，返回脱敏后的摘要供嘴部喂料复用。

        ``player`` 是冲她做肢体动作的那位玩家的 UUID（其余遭遇为空）：落时间线时列进本回合找过她的玩家。
        ``who`` 是那位玩家的名字：有名字时摘要第一句（动作事实，不带后面怎么接的口径）列进
        玩家找她的条目，回复器据此说清是谁扔来的、谁拍的她。
        """
        summary = sanitize_internal_terms(summary)
        body = f"{summary}（已结束）" if resolved else summary
        label = self.encounter_label(game, kind)
        note = summary.split("。", 1)[0] if who else ""
        self._stage(
            note_turn(label, body, timestamp_ms or now_ms()),
            label=label,
            body=body,
            speaker=player,
            game=game,
            who=who,
            note=note,
        )
        return summary

    def record_chat(
        self,
        game: str,
        body: str,
        timestamp_ms: int,
        speaker: str = "",
        who: str = "",
        message_id: str = "",
        mention: str = "",
    ) -> None:
        """游戏聊天行写入（标签就是游戏名）；原话随本回合说话交给回复器，行文不经脱敏。

        ``speaker`` 是这句是谁说的（核对过的玩家写 UUID，认不出是谁的玩家聊天写 "?"，系统消息为空）：
        落时间线时列进本批的发言人，她这一窗说的话据此记下在回应哪位玩家。
        ``who`` 是玩家名（系统消息为空）：有名字时这一行列进玩家找她的条目。
        ``message_id`` 是采集时发的消息号：落时间线时挂在时间线行末尾 ``[id:…]`` 并记在行上，规划器据此指认这一句；
        交给回复器的原话与玩家条目不带号，回复器聊天记录按行上的消息号剥掉标签（与弹幕同一办法）。
        ``mention`` 是这句正文提到的她的名字（采集器按文本判定的，空串 = 没提及）：落时间线时规划器看的行尾
        挂 ``[提及…]`` 标注，提示词判据据此优先处理点名她的行、不插嘴旁人对话；与消息号同不进回复器。
        """
        self._stage(
            note_turn(game, body, timestamp_ms or now_ms()),
            label=game,
            body=body,
            is_chat=True,
            speaker=speaker,
            game=game,
            who=who,
            note=body if who else "",
            message_id=message_id,
            mention=mention,
        )

    def record_self_chat(self, game: str, message: str, timestamp_ms: int) -> None:
        """她自己在游戏公屏打出去的一句写入（原话照录）。

        游戏里那一面会自己找玩家说话（问人要东西、打招呼），不写入的话她在直播里不知道自己
        刚问过什么：玩家回"找到了"，她只能反问"找到啥了"。这一行是她自己的话，不算游戏聊天：
        不交回复器当别人刚说的话、不算谁开口、不促发决策。
        """
        label = self.self_chat_label(game)
        self._stage(note_turn(label, message, timestamp_ms or now_ms()), label=label, body=message, game=game)

    def record_delegation(self, agent: str, instruction: str) -> TimelineTurn:
        """Planner 受理委派：构造"我在哪个游戏里开始做什么"的时间线行（直写时间线用）。"""
        return note_turn(self.delegation_label(agent), sanitize_internal_terms(instruction), now_ms())

    def _throttled(self, game: str, event_type: str, notable: bool, body: str = "") -> bool:
        """该条是否已被同类压制：名单内类型、非高光，免费条数用完后不再写入。

        名单收事件类型，免费计数按（游戏, 类型）独立——行标签已不带游戏名，
        压制键不能跟着丢游戏维度。带产出语义的步进行（``body`` 含产出句式）
        用单独的计数与额度，不与纯位移步进共用水池。遭遇行不经这里
        （``record_encounter`` 不调用）。未到压制线时顺带递增免费计数；被压的条目不计数。
        """
        if notable or event_type not in _THROTTLED_EVENT_TYPES:
            return False
        if any(marker in body for marker in _OUTPUT_STEP_MARKERS):
            key = f"{game}·{event_type}·产出"
            free_count = _OUTPUT_EVENT_FREE_COUNT
        else:
            key = f"{game}·{event_type}"
            free_count = _REPEAT_EVENT_FREE_COUNT
        seen = self._type_counts.get(key, 0)
        if seen >= free_count:
            return True
        self._type_counts[key] = seen + 1
        return False

    def _stage(
        self,
        turn: TimelineTurn,
        *,
        label: str,
        body: str,
        is_chat: bool = False,
        speaker: str = "",
        game: str = "",
        who: str = "",
        note: str = "",
        message_id: str = "",
        mention: str = "",
    ) -> None:
        """写入暂存：同摘要落在折叠窗内时并入最近一条只记数，按上限裁剪。"""
        now = now_ms()
        if self._pending:
            last = self._pending[-1]
            if last.base == turn.content and now - last.arrived_ms <= _GAME_EVENT_FOLD_WINDOW_MS:
                last.count += 1
                return
        self._pending.append(
            _PendingEntry(
                turn=turn,
                label=label,
                body=body,
                base=turn.content,
                arrived_ms=now,
                is_chat=is_chat,
                speaker=speaker,
                game=game,
                who=who,
                note=note,
                message_id=message_id,
                mention=mention,
            )
        )
        overflow = len(self._pending) - _PENDING_GAME_EVENTS_MAX
        if overflow > 0:
            del self._pending[:overflow]

    # ==================== 出口 ====================

    def drain(self, private_chat: Sequence[str] = ()) -> GameEventBatch:
        """决策回合边界：待写队列整批落进时间线，产出时间线行与本批状态跃迁事实块。

        折叠过多条的行附计数说明（"另 N 次相同"）后再入时间线；时间线条目只追加
        不改写，相邻窗口的历史前缀逐字一致。事实块从结构化条目渲染，带原钟点标记。
        """
        staged = self._pending
        self._pending = []
        turns: List[TimelineTurn] = []
        events: List[str] = []
        fresh_chat: List[str] = []
        speakers: List[Tuple[str, str]] = []
        addressed: List[Tuple[str, str]] = []
        state_lines: List[str] = []
        notes: List[PlayerNote] = []
        for item in staged:
            content = item.base if item.count == 1 else f"{item.base}（另 {item.count - 1} 次相同）"
            turn = item.turn if content == item.turn.content else replace(item.turn, content=content)
            if item.message_id:
                # 消息号记在行上：canonical 映射给规划器的这一行末尾挂 [id:…]（折叠的行带第一条的号），
                # 回复器聊天记录按行上的号剥掉标签；交给回复器的原话（fresh_chat）本来就不带号
                turn = replace(turn, message_id=item.message_id)
            if item.mention:
                # 提及标注与消息号同一套办法记在行上：canonical 给规划器的行尾挂 [提及…]
                # （折叠的行带第一条的标注），回复器聊天记录剥掉；fresh_chat 本来就不带标注
                turn = replace(turn, mention=item.mention)
            turns.append(turn)
            # 规划器看的事件行：正文行尾依次挂消息号与提及标注（与 canonical 渲染同构，折叠的行
            # 带第一条的号与标注）；两者都只给决策判据用，不进回复器——提示词判据锚提及标注
            # 分"点名她的行"与"旁人对话"，交给回复器的原话（fresh_chat）用不带标注的正文
            marked = content
            if item.message_id:
                marked = f"{marked} [id:{item.message_id}]"
            if item.mention:
                marked = f"{marked} [提及{item.mention}]"
            events.append(marked)
            if item.is_chat:
                fresh_chat.append(content)
                if item.speaker and (item.label, item.speaker) not in speakers:
                    speakers.append((item.label, item.speaker))
            # 本回合找过她的玩家：游戏公屏开口的、冲她做动作的，认得出是谁的才算（玩家线索按这个推）
            if item.speaker and item.speaker != "?" and (item.game, item.speaker) not in addressed:
                addressed.append((item.game, item.speaker))
            if self._is_state_line(item.label, item.body):
                state_lines.append(content)
            if item.who and item.note:
                notes.append(self._player_note(item))
        if len(state_lines) > _MAX_STATE_LINES:
            state_lines = state_lines[-_MAX_STATE_LINES:]
        has_urgent = any(self._is_urgent_label(item.label) for item in staged)
        return GameEventBatch(
            events=tuple(events),
            fresh_chat=tuple(fresh_chat),
            chat_speakers=tuple(speakers),
            addressed_players=tuple(addressed),
            private_chat=tuple(private_chat),
            facts_text="\n".join(state_lines),
            timeline_turns=tuple(turns),
            player_notes=tuple(notes),
            has_urgent=has_urgent,
        )

    @staticmethod
    def _player_note(item: _PendingEntry) -> PlayerNote:
        """一条玩家找她的条目 → 给回复器看的一行：标签只分"游戏公屏说的"与"冲我做的"，带原钟点。"""
        kind = "游戏公屏" if item.is_chat else "动作"
        note = item.note if item.count == 1 else f"{item.note}（另 {item.count - 1} 次相同）"
        line = note_turn(f"{item.game} {kind}".strip(), note, item.turn.timestamp_ms).content
        # 带上他是谁（游戏与 UUID）：她点名回应他时据此落库；认不出是谁的（UUID 写 "?"）留空
        uuid = item.speaker if item.speaker != "?" else ""
        return PlayerNote(
            who=item.who,
            said=item.is_chat,
            line=line,
            timestamp_ms=item.turn.timestamp_ms,
            game=item.game if uuid else "",
            uuid=uuid,
        )

    @staticmethod
    def _is_urgent_label(label: str) -> bool:
        """事件行标签是否属于突发身体遭遇或待定夺/异常类游戏急事。"""
        parts = label.split("·")
        if len(parts) != 2:
            return False
        if parts[0] == "遭遇":
            return parts[1] in _URGENT_ENCOUNTER_KINDS
        if parts[0] == "游戏":
            return parts[1] in _URGENT_GAME_EVENT_TYPES
        return False

    @staticmethod
    def _is_state_line(label: str, body: str) -> bool:
        """一条条目是否状态跃迁类：事件种类在册，或正文命中状态关键词；聊天行不参与。

        正文带"未完成/没有完成"的失败行不按关键词进块：失败是事件不是状态快照
        （成败另有"近期目标成败"段汇总），命中"完成"关键词属子串巧合。
        """
        parts = label.split("·")
        # 事件行标签形如 游戏·<type> / 遭遇·<kind>；聊天行标签只有游戏名
        if len(parts) != 2 or parts[0] not in ("游戏", "遭遇"):
            return False
        if parts[-1] in _STATE_KINDS:
            return True
        if "未完成" in body or "没有完成" in body:
            return False
        return any(keyword in body for keyword in _STATE_KEYWORDS)

    # ==================== 观察工具回执 ====================

    @staticmethod
    def render_tool_receipt(name: str, data: Any) -> str:
        """观察工具回执 → 一行关键字段摘要；非现场速览形态的结果返回空串。

        只认 minecraft_glance 形态的回执（body / inventory / work 键）：身体标量、
        背包物品数量与手头工作是有信息量的状态；生物列表、设施列表是即时场景，
        不属"状态"，不进本块。
        """
        if not isinstance(data, dict):
            return ""
        parts: List[str] = []
        body = data.get("body")
        if isinstance(body, dict) and body:
            scalars = [
                f"{key}={json.dumps(value, ensure_ascii=False)}"
                for key, value in body.items()
                if not isinstance(value, (dict, list))
            ]
            if scalars:
                parts.append("身体：" + "，".join(scalars))
        inventory = data.get("inventory")
        if isinstance(inventory, list) and inventory:
            items = [str(item) for item in inventory[:_MAX_INVENTORY_ITEMS]]
            suffix = "（未列全）" if len(inventory) > _MAX_INVENTORY_ITEMS else ""
            parts.append("当前背包：" + "、".join(items) + suffix)
        work = data.get("work")
        if isinstance(work, dict) and work:
            parts.append(f"手头工作：{json.dumps(work, ensure_ascii=False)[:200]}")
        if not parts:
            return ""
        return f"[{name}回执] " + "；".join(parts)

    @classmethod
    def compose_facts(cls, facts_text: str, tool_receipts: Sequence[Tuple[str, Any]]) -> str:
        """本批事实块与本轮观察工具回执合成完整事实文本（回执行接在事实行之后）。"""
        lines = [facts_text] if facts_text else []
        for name, data in tool_receipts:
            row = cls.render_tool_receipt(name, data)
            if row:
                lines.append(row)
        return "\n".join(lines)
