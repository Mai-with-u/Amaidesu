"""记忆渲染：把承诺与场次档案渲染成两档写法（规划器档 / 回复器档）。

所有通路共用一个渲染函数，两档的差别只有三处：

| 成分 | 规划器档 | 回复器档（Replier） |
|---|---|---|
| 编号 | 承诺（约#7）与档案行（档#41）都有，用于点名；别的存档折成的一行不带 | 没有 |
| 时间 | 跨场只用"上一场""之前" | 跨场只用"上次""之前" |
| 内容 | 不针对具体观众的承诺给标题加原话；对某位观众的承诺只给动作标题；档案给标题加原话 | 承诺只给动作标题；档案只给标题 |

对某位观众的承诺在 规划器档也不给原话：原话可能夹着 ta 的私事（"阿杰别难过，
失恋而已！下次进 MC 给你盖个小房子"），进了发言要点她就会当众问起；找承诺时只截
答应的那半句是同一道防线的写入一侧。

任何档都不出现精确天数、场次数和日期——所以发言要点没有"剥离数字"这一步，Planner
手里根本没有这些数字。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, AbstractSet, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from src.agents.streamer.memory import refs
from src.modules.storage.models.game_players import format_player_display
from src.modules.storage.models.memory import ArchiveLine, Commitment, SnapshotLine
from src.modules.storage.privacy import mask_names_in_text
from src.modules.types.game_save import GameSave

from .commitment_ttl import effective_mentioned_session_id
from .saves import SavePlace, canonical_save_names, place_of
from .zones import (
    MAX_BRIEF_COMMITMENTS,
    MAX_GAMEPLAY_HIGHLIGHT_LINES,
    MAX_RECENT_EARLIER_LINES,
    MAX_RECENT_PREVIOUS_LINES,
    MAX_ROOM_LINES,
    MAX_WORLD_LINES,
    MAX_WORLD_NAMES,
    MAX_ZATSUDAN_HIGHLIGHT_LINES,
    WORLD_NAMES_PER_ROW,
    BriefRenderContext,
    BriefZoneOutput,
    BriefZoneSpec,
    is_from_session,
    is_naming_title,
    name_table_row_count,
    select_gameplay_highlight_items,
    select_recent_zone_items,
    select_room_zone_items,
    select_world_zone_items,
    select_zatsudan_highlight_items,
)

if TYPE_CHECKING:
    from src.modules.storage.models.game_players import GamePlayer, PlayerInteraction
    from src.modules.storage.models.social_facts import SocialFact

__all__ = [
    "BRIEF_ZONES",
    "BriefRenderContext",
    "BriefZoneOutput",
    "BriefZoneSpec",
    "COMMITMENTS_ZONE",
    "HIGHLIGHT_ZONE",
    "MAX_BRIEF_ARCHIVE_LINES",
    "MAX_BRIEF_COMMITMENTS",
    "MAX_GAMEPLAY_HIGHLIGHT_LINES",
    "MAX_KNOWN_PLAYERS_IN_BRIEF",
    "MAX_PRESENCE_VIEWERS",
    "MAX_RECENT_EARLIER_LINES",
    "MAX_RECENT_PREVIOUS_LINES",
    "MAX_ROOM_LINES",
    "MAX_WORLD_LINES",
    "MAX_WORLD_NAMES",
    "MAX_ZATSUDAN_HIGHLIGHT_LINES",
    "PRESENCE_ABSENT_WORD",
    "PRESENCE_RECENT_MS",
    "PRESENCE_RECENT_WORD",
    "RECENT_ZONE",
    "ROOM_ZONE",
    "WORLD_NAMES_PER_ROW",
    "WORLD_ZONE",
    "ZATSUDAN_HIGHLIGHT_ZONE",
    "brief_archive_ids",
    "format_memory_refs",
    "is_naming_title",
    "memory_ref_archive_numbers",
    "memory_ref_numbers",
    "name_table_row_count",
    "render_archive_block",
    "render_archive_card",
    "render_archive_number",
    "render_brief",
    "render_commitment_number",
    "render_commitment_text",
    "render_cue_block",
    "render_cue_header",
    "render_familiar_viewer_card",
    "render_forget_notice",
    "render_game_card",
    "render_joke_card",
    "render_known_players_block",
    "render_player_card",
    "render_presence_line",
    "render_recalled_commitment_card",
    "render_retract_notice",
    "render_save_heads",
    "render_social_fact_card",
    "render_spoken_archive",
    "render_spoken_memory",
    "render_viewer_card",
    "source_notes",
]

# 单块档案列表的兼容默认上限（供 render_archive_block 单独渲染时截断；记忆摘要按 zones 各区名额计）
MAX_BRIEF_ARCHIVE_LINES = 12
# 记忆摘要顶部【游戏里的熟人】短表上限：按最近活跃优先列入本存档常驻玩家（含无别名者），防常驻上下文膨胀
MAX_KNOWN_PLAYERS_IN_BRIEF = 12
# 老观众在场一行最多几个人，超出的折成"等 N 位"
MAX_PRESENCE_VIEWERS = 6
# 档位词分界：三天内来过写"前几天刚来过"，否则写"有阵子没来"
PRESENCE_RECENT_MS = 3 * 24 * 60 * 60 * 1000
# 上次来访的两档档位词（在场一行与进房欢迎共用同一对措辞，防两处漂移）
PRESENCE_RECENT_WORD = "前几天刚来过"
PRESENCE_ABSENT_WORD = "有阵子没来"

# 两档共用的抬头与提示
_BRIEF_HEADER = "# 她记得的事（内部参考；以眼前为准，用不上就不提）"
# 线索块和记忆摘要一样写明"以眼前为准"：卡片是代码按线索找的旧事，眼前的现场说了算
_CUE_HEADER = (
    "【这一批想起来的事】"
    "（代码按线索找的，以眼前为准；不提也行。要用就把编号写进 streamer_reply 的 use_memory，一次一条；"
    "一句台词最多带一件旧事）"
)
# 各分区抬头：新增分区只需往 BRIEF_ZONES 加一项，渲染骨架不动
_OPERATOR_NOTES_HEADER = "【运营本场提醒过】（与旧记忆或之前的印象冲突时，以此为准）："
_KNOWN_PLAYERS_HEADER = "【游戏里的熟人】（本存档常驻玩家与称呼对应；核对清楚再叫，别把不同人串成同一个）："
_WORLD_ZONE_HEADER = "【这个世界里】"
_RECENT_ZONE_HEADER = "【最近几场】"
_GAMEPLAY_HIGHLIGHT_HEADER = "【忘不掉的名场面】"
_ZATSUDAN_HIGHLIGHT_HEADER = "【一起经历过的名场面】"
_ROOM_ZONE_HEADER = "【直播间里的事】"
_COMMITMENTS_HEADER = "【还惦记的事】（想做再做的事，不用赶）："
# 承诺段末尾固定的一行：做不到的事给一条收场的路（当众说清楚，下播整理才认得出是了结），
# 也防她为了交差说"画好了"。写"确实做不到"，免得她把做得到的事早早放弃。逐字节不变，前缀缓存照旧命中
_COMMITMENTS_HINT = "（确实做不到的，找个合适的时机当众说清楚；没做的别说成做完了）"
_PRESENCE_HEADER = "老观众在场（只知道 ta 常来、多久没来；ta 的往事你不记得，别编，想知道就问）："
_SPOKEN_HEADER = "## 你想起来的事（只用这里写到的，不补细节；不说日期和次数）"

# 跨场只用这两个时间词
_WHEN_PREVIOUS = "上一场"
_WHEN_EARLIER = "之前"
# 【最近几场】里两拨事件的小抬头；最近一场还没整理完时如实说明快照截在更早那一场，不冒充紧邻的上一场
_WHEN_PREVIOUS_HEADER = "上一场："
_WHEN_STALE_PREVIOUS_HEADER = "上次已整理的那场（上一场还没整理完）："
_WHEN_EARLIER_HEADER = "再往前："
_SPOKEN_WHEN_PREVIOUS = "上次"
_SPOKEN_WHEN_EARLIER = "之前"
# 本场她已经点名用过的档案行：行留着（她知道的事实不能一场里忘掉），只提醒别再主动提
_USED_THIS_SESSION = "（本场已提过）"
# 人批准的观众候选写成的档案行：库里不记是哪位观众定的，提醒她只说"大家定的"，别编出一个具体的人
VIEWER_SOURCE_NOTE = "和观众一起定的，不记得是哪一位，别点名"
# 观众定下的事所在行里，那位观众的名字在渲染时换成的代称（库里的原话不改）
SOURCE_VIEWER_LABEL = "那位观众"


def progress_label(text: str) -> str:
    """标明进展的发生时间，避免把历史交付算到本场。"""
    return text if text.startswith("第") and "场记录，" in text else f"本场进展：{text}"


def source_notes(line: ArchiveLine) -> List[str]:
    """档案行来源的注记：观众定下的事所在行注明"和观众一起定的"，她自己说的不加。"""
    return [VIEWER_SOURCE_NOTE] if line.source == "viewer" else []


def _line_texts(line: ArchiveLine) -> Tuple[str, str]:
    """档案行渲染用的标题与原话：观众定下的事所在行把原话里那位观众的名字换成"那位观众"。

    她当场回应时常点名（"阿杰说得对，就叫团子"），原样进记忆摘要她就会当众说出是哪一位定的，和"不记得是
    哪一位"的注记自相矛盾，所以原话里的名字在渲染这一刻换掉，库里不改。标题不换：它是运营者亲眼看过
    才批的，留在标题里的名字说的是起的名字是什么，不是谁定的。原话里和观众定下的那个词相同的那一段
    也不换——观众叫"团子"、定下"给小猫取名团子"时，换掉就成了"取名那位观众"。
    """
    title = (line.text or "").strip()
    quote = (line.quote or "").strip()
    if line.source != "viewer" or not line.source_viewer_names:
        return title, quote
    names = line.source_viewer_names
    word = line.viewer_word
    if not word:
        return title, mask_names_in_text(quote, names, replacement=SOURCE_VIEWER_LABEL)
    # 按定下的词切开、各段分别换名字再拼回：词本身原样留着，词以外点到的名字照换
    pieces = [mask_names_in_text(piece, names, replacement=SOURCE_VIEWER_LABEL) for piece in quote.split(word)]
    return title, word.join(pieces)


def format_memory_refs(commitment_ids: Iterable[int]) -> str:
    """把承诺编号写成记忆引用列的文本（形如 ["约#7"]）；空集合写空串。"""
    return refs.format_refs(commitment_ids, refs.COMMITMENT)


def memory_ref_numbers(memory_refs: Optional[str]) -> Set[int]:
    """记忆引用文本里的承诺编号（形如 ["约#7"]；取不出就空集）。"""
    return refs.parse_refs_column(memory_refs, refs.COMMITMENT)


def memory_ref_archive_numbers(memory_refs: Optional[str]) -> Set[int]:
    """记忆引用文本里的档案行编号（形如 ["档#41"]；取不出就空集）。"""
    return refs.parse_refs_column(memory_refs, refs.ARCHIVE)


def render_commitment_number(commitment_id: int) -> str:
    """承诺编号的写法（约#7）；Planner 用它点名，回复器档不用编号。"""
    return refs.render_commitment_number(commitment_id)


def render_archive_number(archive_line_id: int) -> str:
    """档案行编号的写法（档#41）：记忆摘要与记忆线索里标着，Planner 用它点名；回复器档不用编号。"""
    return refs.render_archive_number(archive_line_id)


def _when_word(*, is_previous: bool, spoken: bool) -> str:
    """跨场时间词：规划器档"上一场""之前"，回复器档"上次""之前"。"""
    if is_previous:
        return _SPOKEN_WHEN_PREVIOUS if spoken else _WHEN_PREVIOUS
    return _SPOKEN_WHEN_EARLIER


def render_commitment_text(
    commitment: Commitment,
    *,
    spoken: bool = False,
    is_previous: bool = False,
) -> str:
    """一条承诺的正文：规划器档给标题（不针对具体的人时加原话），回复器档只给标题。"""
    what = (commitment.what or "").strip()
    if spoken:
        return what
    quote = (commitment.quote or "").strip()
    when = _when_word(is_previous=is_previous, spoken=False)
    if quote and not commitment.has_target:
        return f"你{when}说过「{quote}」"
    return what


def _canonical_names_for(lines: Sequence[ArchiveLine]) -> Dict[Tuple[str, str], str]:
    """按场次与行号从旧到新归并同一 ``(game, save_id)`` 的存档名，取最后一次非空的名字。"""
    ordered = sorted(lines, key=lambda item: (int(item.live_session_id), int(item.id)))
    return canonical_save_names((item.game, item.save_id, item.save_name) for item in ordered)


def _format_event_line(
    line: ArchiveLine,
    *,
    current_saves: Mapping[str, GameSave],
    used_ids: AbstractSet[int],
    when_label: str = "",
    correction_note: str = "",
) -> str:
    """渲染单条普通事件档案行：带编号、标题、原话及必要的来源/存档/时间/本场更正注记。"""
    title, quote = _line_texts(line)
    if not title:
        return ""
    place = place_of(line.game, line.save_id, current_saves)
    notes = [f"你说过「{quote}」"] if quote else []
    notes.extend(source_notes(line))
    if place is SavePlace.UNSURE and line.game:
        notes.append(f"不确定是 {line.game} 哪个存档里的事")
    if when_label:
        notes.append(when_label)
    head = f"- [{render_archive_number(line.id)}] {title}"
    text = f"{head}（{'；'.join(notes)}）" if notes else head
    if int(line.id) in used_ids:
        text = f"{text}{_USED_THIS_SESSION}"
    return f"{text}（{correction_note}）" if correction_note else text


def _format_lasting_item(
    line: ArchiveLine,
    *,
    current_saves: Mapping[str, GameSave],
    used_ids: AbstractSet[int],
    bullet: bool = True,
    correction_note: str = "",
) -> str:
    """渲染单条稳定的事：只给编号与标题（及必要的来源/存档不明/本场更正注记），不带原话以节省常驻预算。"""
    title, _quote = _line_texts(line)
    if not title:
        return ""
    place = place_of(line.game, line.save_id, current_saves)
    notes = list(source_notes(line))
    if place is SavePlace.UNSURE and line.game:
        notes.append(f"不确定是 {line.game} 哪个存档里的事")
    prefix = "- " if bullet else ""
    head = f"{prefix}[{render_archive_number(line.id)}] {title}"
    text = f"{head}（{'；'.join(notes)}）" if notes else head
    if int(line.id) in used_ids:
        text = f"{text}{_USED_THIS_SESSION}"
    return f"{text}（{correction_note}）" if correction_note else text


def render_archive_block(
    lines: Sequence[ArchiveLine],
    current_saves: Optional[Mapping[str, GameSave]] = None,
    used_ids: AbstractSet[int] = frozenset(),
) -> List[str]:
    """单块档案行渲染成记忆摘要行（档#N、标题、她的原话；别的存档按存档号归并折成一行）。

    每行带档案行编号，要提这件事就把编号写进 use_memory 点名。本场她已经点名用过的行
    （``used_ids``）留着、末尾标"（本场已提过）"：档案行是她知道的事实，撤掉她会在同一场里
    忘掉刚说过的名字和住处；标注只提醒她别再主动提。标注只在某一行第一次被用上时改一次文本。

    按游戏眼下所在的存档分（``current_saves``）：别的存档里的事按 ``(game, save_id)`` 归并名字并
    每个存档折成一行，只说做过几件、细节去回忆里查；没记下存档的游戏行照列，注明不确定是哪个存档。
    """
    current = current_saves or {}
    limited = list(lines)[:MAX_BRIEF_ARCHIVE_LINES]
    save_names = _canonical_names_for(limited)
    rendered: List[str] = []
    # 别的存档：(游戏, 存档编号) → [折成的那一行在 rendered 里的位置, 件数]；那一行放在第一件的位置
    folded: Dict[Tuple[str, str], List[int]] = {}
    for line in limited:
        title, _quote = _line_texts(line)
        if not title:
            continue
        place = place_of(line.game, line.save_id, current)
        if place is SavePlace.OTHER and line.game:
            key = (line.game, line.save_id)
            if key not in folded:
                folded[key] = [len(rendered), 0]
                rendered.append("")
            folded[key][1] += 1
            resolved_name = save_names.get(key, line.save_name)
            rendered[folded[key][0]] = _render_other_save_line(
                game=line.game,
                save=GameSave(id=line.save_id, name=resolved_name),
                count=folded[key][1],
                current=current,
            )
            continue
        rendered.append(_format_event_line(line, current_saves=current, used_ids=used_ids))
    return rendered


def _render_world_zone(ctx: BriefRenderContext) -> BriefZoneOutput:
    """【这个世界里】：当前游戏世界的稳定事实——名字压成一两行名字表，其余每条一行、不带原话。"""
    naming, others = select_world_zone_items(ctx)
    if not naming and not others:
        return BriefZoneOutput()
    lines: List[str] = []
    cited: List[int] = []
    for start in range(0, len(naming), WORLD_NAMES_PER_ROW):
        chunk = naming[start : start + WORLD_NAMES_PER_ROW]
        parts: List[str] = []
        for item in chunk:
            formatted = _format_lasting_item(
                item.line,
                current_saves=ctx.current_saves,
                used_ids=ctx.used_archive_ids,
                bullet=False,
                correction_note=ctx.archive_corrections.get(int(item.line.id), ""),
            )
            if formatted:
                parts.append(formatted)
                cited.append(int(item.line.id))
        if parts:
            prefix = "- 起了名的：" if start == 0 else "- 起了名的（续）："
            lines.append(prefix + "；".join(parts))
    for item in others:
        formatted = _format_lasting_item(
            item.line,
            current_saves=ctx.current_saves,
            used_ids=ctx.used_archive_ids,
            bullet=True,
            correction_note=ctx.archive_corrections.get(int(item.line.id), ""),
        )
        if formatted:
            lines.append(formatted)
            cited.append(int(item.line.id))
    return BriefZoneOutput(lines=tuple(lines), archive_ids=tuple(cited))


def _render_recent_zone(ctx: BriefRenderContext) -> BriefZoneOutput:
    """【最近几场】：当前游戏世界的普通事件——上一场至多 6 行，再往前两场按最近被提起合计至多 6 行。"""
    prev_items, earlier_items = select_recent_zone_items(ctx)
    if not prev_items and not earlier_items:
        return BriefZoneOutput()
    lines: List[str] = []
    cited: List[int] = []
    if prev_items:
        lines.append(_WHEN_STALE_PREVIOUS_HEADER if ctx.previous_is_stale else _WHEN_PREVIOUS_HEADER)
        for item in prev_items:
            formatted = _format_event_line(
                item.line,
                current_saves=ctx.current_saves,
                used_ids=ctx.used_archive_ids,
                correction_note=ctx.archive_corrections.get(int(item.line.id), ""),
            )
            if formatted:
                lines.append(formatted)
                cited.append(int(item.line.id))
    if earlier_items:
        lines.append(_WHEN_EARLIER_HEADER)
        for item in earlier_items:
            formatted = _format_event_line(
                item.line,
                current_saves=ctx.current_saves,
                used_ids=ctx.used_archive_ids,
                correction_note=ctx.archive_corrections.get(int(item.line.id), ""),
            )
            if formatted:
                lines.append(formatted)
                cited.append(int(item.line.id))
    return BriefZoneOutput(lines=tuple(lines), archive_ids=tuple(cited))


def _render_room_zone(ctx: BriefRenderContext) -> BriefZoneOutput:
    """【直播间里的事】：不挂游戏的行，换任何游戏存档照样带着（稳定设定在前，最近聊过的事在后）。"""
    ranked = select_room_zone_items(ctx)
    if not ranked:
        return BriefZoneOutput()
    lines: List[str] = []
    cited: List[int] = []
    has_prev = False
    for item in ranked:
        is_prev = is_from_session(item.line, ctx.archive_session_id)
        if is_prev:
            has_prev = True
        note = ctx.archive_corrections.get(int(item.line.id), "")
        if item.lasting:
            formatted = _format_lasting_item(
                item.line,
                current_saves=ctx.current_saves,
                used_ids=ctx.used_archive_ids,
                bullet=True,
                correction_note=note,
            )
        else:
            when = _WHEN_PREVIOUS if is_prev and not ctx.previous_is_stale else _WHEN_EARLIER
            formatted = _format_event_line(
                item.line,
                current_saves=ctx.current_saves,
                used_ids=ctx.used_archive_ids,
                when_label=when,
                correction_note=note,
            )
        if formatted:
            lines.append(formatted)
            cited.append(int(item.line.id))
    if lines and has_prev and ctx.unsaved_games:
        for game in ctx.unsaved_games:
            lines.append(f"（那场玩 {game} 时还没记存档，上面游戏里的事未必是现在这个存档的）")
    return BriefZoneOutput(lines=tuple(lines), archive_ids=tuple(cited))


def _render_commitments_zone(ctx: BriefRenderContext) -> BriefZoneOutput:
    """【还惦记的事】：最近三场内提起过的未了结承诺（附本场进展），更早搁下的折成总数，末尾附本场已了结承诺。"""
    pending: List[str] = []
    for commitment in ctx.commitments:
        what = (commitment.what or "").strip()
        quote = (commitment.quote or "").strip()
        ref_sid = effective_mentioned_session_id(commitment)
        is_previous = (
            not ctx.previous_is_stale
            and ctx.archive_session_id is not None
            and ref_sid is not None
            and int(ref_sid) == int(ctx.archive_session_id)
        )
        when = _when_word(is_previous=is_previous, spoken=False)
        notes: List[str] = []
        if commitment.game:
            notes.append(f"{commitment.game}·{when}")
            if place_of(commitment.game, commitment.save_id, ctx.current_saves) is SavePlace.UNSURE:
                notes.append("不确定是哪个存档")
        else:
            notes.append(when)
        body = (
            f"- [{render_commitment_number(commitment.id)}] 「{quote}」"
            if quote
            else f"- [{render_commitment_number(commitment.id)}] {what}"
        )
        line = f"{body}（{'；'.join(notes)}）"
        progress_note = ctx.commitment_progress.get(int(commitment.id), "")
        if progress_note:
            line = f"{line}（{progress_label(progress_note)}）"
        pending.append(line)
    extra = max(0, int(ctx.earlier_commitment_count))
    closed_lines: List[str] = []
    for cid, what, summary in ctx.closed_commitments_this_session:
        num = render_commitment_number(cid)
        if what and summary:
            closed_lines.append(f"- [{num}] 本场已了结：{summary}（原约定：{what}）")
        elif summary:
            closed_lines.append(f"- [{num}] 本场已了结：{summary}")
        elif what:
            closed_lines.append(f"- [{num}] 本场已了结（原约定：{what}）")
    if not pending and not extra and not closed_lines:
        return BriefZoneOutput()
    lines = [*pending]
    if extra:
        lines.append(f"- 另有 {extra} 件搁了很久，可以用 memory_recall 查")
    if pending or extra:
        lines.append(_COMMITMENTS_HINT)
    lines.extend(closed_lines)
    return BriefZoneOutput(lines=tuple(lines))


def _format_zatsudan_highlight_line(
    line: ArchiveLine,
    *,
    save_names: Mapping[Tuple[str, str], str],
    current_saves: Mapping[str, GameSave],
    used_ids: AbstractSet[int],
    correction_note: str = "",
) -> str:
    """渲染纯杂谈模式下的单条名场面：挂游戏的在行内写明发生在哪个游戏与存档，防串世界说错。"""
    title, quote = _line_texts(line)
    if not title:
        return ""
    notes: List[str] = []
    if line.game:
        now = current_saves.get(line.game)
        if place_of(line.game, line.save_id, current_saves) is SavePlace.SAME and now is not None and now.name:
            label = now.label
        else:
            resolved = save_names.get((line.game, line.save_id), line.save_name)
            label = GameSave(id=line.save_id, name=resolved).label
        notes.append(f"在 {line.game}「{label}」" if label else f"在 {line.game}")
    if quote:
        notes.append(f"你说过「{quote}」")
    notes.extend(source_notes(line))
    head = f"- [{render_archive_number(line.id)}] {title}"
    text = f"{head}（{'；'.join(notes)}）" if notes else head
    if int(line.id) in used_ids:
        text = f"{text}{_USED_THIS_SESSION}"
    return f"{text}（{correction_note}）" if correction_note else text


def _render_gameplay_highlight_zone(ctx: BriefRenderContext) -> BriefZoneOutput:
    """【忘不掉的名场面】：边玩边说模式下当前存档更早场次的代表性名场面（至多 4 行，严格存档隔离）。"""
    selected = select_gameplay_highlight_items(ctx)
    if not selected:
        return BriefZoneOutput()
    lines: List[str] = []
    cited: List[int] = []
    for item in selected:
        formatted = _format_event_line(
            item.line,
            current_saves=ctx.current_saves,
            used_ids=ctx.used_archive_ids,
            correction_note=ctx.archive_corrections.get(int(item.line.id), ""),
        )
        if formatted:
            lines.append(formatted)
            cited.append(int(item.line.id))
    return BriefZoneOutput(lines=tuple(lines), archive_ids=tuple(cited))


def _render_zatsudan_highlight_zone(ctx: BriefRenderContext) -> BriefZoneOutput:
    """【一起经历过的名场面】：纯杂谈模式下跨存档展开至多 6 行共同经历，行内标注所属游戏与存档。"""
    selected = select_zatsudan_highlight_items(ctx)
    if not selected:
        return BriefZoneOutput()
    save_names = _canonical_names_for([item.line for item in ctx.snapshot_lines])
    lines: List[str] = []
    cited: List[int] = []
    for item in selected:
        formatted = _format_zatsudan_highlight_line(
            item.line,
            save_names=save_names,
            current_saves=ctx.current_saves,
            used_ids=ctx.used_archive_ids,
            correction_note=ctx.archive_corrections.get(int(item.line.id), ""),
        )
        if formatted:
            lines.append(formatted)
            cited.append(int(item.line.id))
    return BriefZoneOutput(lines=tuple(lines), archive_ids=tuple(cited))


WORLD_ZONE = BriefZoneSpec(key="world", header=_WORLD_ZONE_HEADER, render=_render_world_zone)
RECENT_ZONE = BriefZoneSpec(key="recent", header=_RECENT_ZONE_HEADER, render=_render_recent_zone)
HIGHLIGHT_ZONE = BriefZoneSpec(
    key="highlights", header=_GAMEPLAY_HIGHLIGHT_HEADER, render=_render_gameplay_highlight_zone
)
ZATSUDAN_HIGHLIGHT_ZONE = BriefZoneSpec(
    key="zatsudan_highlights", header=_ZATSUDAN_HIGHLIGHT_HEADER, render=_render_zatsudan_highlight_zone
)
ROOM_ZONE = BriefZoneSpec(key="room", header=_ROOM_ZONE_HEADER, render=_render_room_zone)
COMMITMENTS_ZONE = BriefZoneSpec(key="commitments", header=_COMMITMENTS_HEADER, render=_render_commitments_zone)

# 记忆摘要的有序分区表：新增分区只需在此追加一项，不动下方渲染骨架
BRIEF_ZONES: Tuple[BriefZoneSpec, ...] = (
    WORLD_ZONE,
    RECENT_ZONE,
    HIGHLIGHT_ZONE,
    ZATSUDAN_HIGHLIGHT_ZONE,
    ROOM_ZONE,
    COMMITMENTS_ZONE,
)


def _coerce_snapshot_lines(
    archive_lines: Sequence[ArchiveLine],
    snapshot_lines: Sequence[SnapshotLine],
) -> List[SnapshotLine]:
    """优先采用带稳定/再提起标注的 ``snapshot_lines``；仅传 ``archive_lines`` 时按普通事件行包装兼容。"""
    if snapshot_lines:
        return list(snapshot_lines)
    return [SnapshotLine(line=line, lasting=False, seen_at_ms=int(line.live_session_id)) for line in archive_lines]


def _build_render_context(
    *,
    archive_lines: Sequence[ArchiveLine] = (),
    snapshot_lines: Sequence[SnapshotLine] = (),
    commitments: Sequence[Commitment] = (),
    other_save_commitments: Sequence[Commitment] = (),
    previous_session_id: Optional[int] = None,
    previous_is_stale: bool = False,
    earliest_recent_ms: int = 0,
    earlier_commitment_count: int = 0,
    current_saves: Optional[Mapping[str, GameSave]] = None,
    unsaved_games: Sequence[str] = (),
    used_archive_ids: AbstractSet[int] = frozenset(),
    archive_corrections: Optional[Mapping[int, str]] = None,
    operator_notes: Sequence[str] = (),
    commitment_progress: Optional[Mapping[int, str]] = None,
    closed_commitments_this_session: Sequence[Tuple[int, str, str]] = (),
    speaking_mode: str = "gameplay",
) -> BriefRenderContext:
    """把记忆摘要原始输入归一化为各分区共享的只读上下文（同句台词既写档案又记承诺时只留承诺）。"""
    listed = _listed_commitments(commitments)
    promised_lines = {int(item.evidence_chat_id) for item in listed if item.evidence_chat_id is not None}
    raw_items = _coerce_snapshot_lines(archive_lines, snapshot_lines)
    filtered = [
        item
        for item in raw_items
        if item.line.evidence_chat_id is None or int(item.line.evidence_chat_id) not in promised_lines
    ]
    archive_session = previous_session_id
    if archive_session is None and filtered:
        archive_session = max(int(item.line.live_session_id) for item in filtered)
    return BriefRenderContext(
        snapshot_lines=tuple(filtered),
        commitments=tuple(listed),
        earlier_commitment_count=int(earlier_commitment_count),
        archive_session_id=archive_session,
        previous_is_stale=bool(previous_is_stale),
        earliest_recent_ms=int(earliest_recent_ms),
        current_saves=dict(current_saves or {}),
        unsaved_games=tuple(unsaved_games),
        used_archive_ids=used_archive_ids,
        other_save_commitments=tuple(other_save_commitments),
        archive_corrections={int(k): str(v) for k, v in (archive_corrections or {}).items() if str(v).strip()},
        operator_notes=tuple(" ".join(str(note).split()) for note in operator_notes if str(note).strip()),
        commitment_progress={
            int(k): " ".join(str(v).split()) for k, v in (commitment_progress or {}).items() if str(v).strip()
        },
        closed_commitments_this_session=tuple(
            (int(cid), " ".join(str(what).split()), " ".join(str(summary).split()))
            for cid, what, summary in closed_commitments_this_session
            if str(what).strip() or str(summary).strip()
        ),
        speaking_mode=str(speaking_mode or "gameplay"),
    )


def _render_folded_other_saves(ctx: BriefRenderContext) -> List[str]:
    """别的存档里的记忆按 ``(game, save_id)`` 全记忆摘要归并成每个存档一行，名字取最后一次非空记录。

    常规边玩边说模式下别的存档的名场面照旧归入折叠计数、绝不串存档；纯杂谈模式下已展开进
    【一起经历过的名场面】的行不再重复计入折叠数。
    """
    if not ctx.current_saves:
        return []
    expanded_ids = {int(item.line.id) for item in select_zatsudan_highlight_items(ctx)}
    name_records: List[Tuple[Optional[str], str, str]] = [
        (item.line.game, item.line.save_id, item.line.save_name)
        for item in sorted(ctx.snapshot_lines, key=lambda s: (int(s.line.live_session_id), int(s.line.id)))
    ]
    for item in sorted(ctx.other_save_commitments, key=lambda c: (int(c.created_session_id or 0), int(c.id))):
        name_records.append((item.game, item.save_id, item.save_name))
    save_names = canonical_save_names(name_records)
    counts: Dict[Tuple[str, str], int] = {}
    order: List[Tuple[str, str]] = []
    fallback_names: Dict[Tuple[str, str], str] = {}
    for item in ctx.snapshot_lines:
        line = item.line
        if int(line.id) in expanded_ids:
            continue
        title, _quote = _line_texts(line)
        if not title or not line.game:
            continue
        if place_of(line.game, line.save_id, ctx.current_saves) is not SavePlace.OTHER:
            continue
        key = (line.game, line.save_id)
        if key not in counts:
            counts[key] = 0
            order.append(key)
        counts[key] += 1
        fallback_names[key] = line.save_name
    for commitment in ctx.other_save_commitments:
        if not (commitment.what or "").strip() or not commitment.game:
            continue
        if place_of(commitment.game, commitment.save_id, ctx.current_saves) is not SavePlace.OTHER:
            continue
        key = (commitment.game, commitment.save_id)
        if key not in counts:
            counts[key] = 0
            order.append(key)
        counts[key] += 1
        fallback_names.setdefault(key, commitment.save_name)
    return [
        _render_other_save_line(
            game=game,
            save=GameSave(id=save_id, name=save_names.get((game, save_id), fallback_names[(game, save_id)])),
            count=counts[(game, save_id)],
            current=ctx.current_saves,
        )
        for game, save_id in order
    ]


def brief_archive_ids(
    archive_lines: Sequence[ArchiveLine] = (),
    commitments: Sequence[Commitment] = (),
    current_saves: Optional[Mapping[str, GameSave]] = None,
    *,
    snapshot_lines: Sequence[SnapshotLine] = (),
    previous_session_id: Optional[int] = None,
    previous_is_stale: bool = False,
    earliest_recent_ms: int = 0,
    speaking_mode: str = "gameplay",
    zones: Sequence[BriefZoneSpec] = BRIEF_ZONES,
) -> List[int]:
    """记忆摘要里标着编号的档案行（Planner 点名的合法名单之一）：与 ``render_brief`` 跑同一套分区表。"""
    ctx = _build_render_context(
        archive_lines=archive_lines,
        snapshot_lines=snapshot_lines,
        commitments=commitments,
        previous_session_id=previous_session_id,
        previous_is_stale=previous_is_stale,
        earliest_recent_ms=earliest_recent_ms,
        current_saves=current_saves,
        speaking_mode=speaking_mode,
    )
    cited: List[int] = []
    for zone in zones:
        cited.extend(zone.render(ctx).archive_ids)
    return list(dict.fromkeys(cited))


def _listed_commitments(commitments: Sequence[Commitment]) -> List[Commitment]:
    """记忆摘要承诺段列出的那几条：至多 ``MAX_BRIEF_COMMITMENTS`` 条，没有标题的不列。"""
    return [item for item in list(commitments)[:MAX_BRIEF_COMMITMENTS] if (item.what or "").strip()]


def _render_other_save_line(*, game: str, save: GameSave, count: int, current: Mapping[str, GameSave]) -> str:
    """别的存档里的事折成的一行：在哪个存档、做过几件、眼下开着哪个存档、细节去哪查。"""
    now = current.get(game)
    where_now = f"现在开着「{now.label}」" if now is not None and now.known else f"现在还没进 {game} 的存档"
    return (
        f"- 还在 {game}「{save.label}」里做过 {count} 件事（{where_now}，那边的建筑和进度这里没有；"
        "要细节用 memory_recall 查）"
    )


def render_save_heads(current_saves: Mapping[str, GameSave]) -> List[str]:
    """记忆摘要开头的"眼下在哪个存档"：每个分存档的游戏一行；还没进存档的提醒别把游戏进度当成眼前的事。"""
    heads: List[str] = []
    for game in sorted(current_saves):
        save = current_saves[game]
        if save.known:
            heads.append(f"眼下 {game} 开着存档「{save.label}」。")
        else:
            heads.append(f"{game} 眼下还没进存档，先别把游戏里的进度当成眼前的事。")
    return heads


def _format_known_player_line(player: "GamePlayer") -> str:
    """渲染【游戏里的熟人】单行：有别名输出 ``<账号>（常叫：…）``，无别名显式标注直接叫账号名、无其他昵称。

    登记了身份注记的账号（如观众挂在游戏里跑的 AI 玩家）把注记放在称呼前面，先说清账号背后是谁，
    防止把挂名账号当成账号主人本人。
    """
    base = " ".join((player.name or "").split())
    note = (player.identity_note or "").strip()
    aliases = player.effective_aliases()
    segments: List[str] = []
    if note:
        segments.append(note)
    if aliases:
        segments.append(f"常叫：{'、'.join(aliases)}")
    if segments:
        return f"- {base}（{'；'.join(segments)}）"
    return f"- {base}（直接叫账号名，无其他昵称）"


def render_known_players_block(players: Sequence["GamePlayer"]) -> List[str]:
    """渲染记忆摘要与主控交接共用的【游戏里的熟人】短表：纳入全部未申请遗忘的本存档活跃常驻玩家。

    不再仅按是否配置别名切残缺子集：有别名的展示常用称呼，无别名的显式标注直接叫账号名、无其他昵称，
    消除单别名短表导致的跨人错认引力。按最近活跃时间倒序、主键升序稳定截断至上限，表未变时输出逐字节不变。
    """
    eligible = [player for player in players if player.forget_requested_at_ms is None and (player.name or "").strip()]
    if not eligible:
        return []
    ordered = sorted(eligible, key=lambda item: (-int(item.last_seen_ms), int(item.id)))[:MAX_KNOWN_PLAYERS_IN_BRIEF]
    return [_KNOWN_PLAYERS_HEADER, *(_format_known_player_line(p) for p in ordered)]


def render_brief(
    *,
    archive_lines: Sequence[ArchiveLine] = (),
    snapshot_lines: Sequence[SnapshotLine] = (),
    commitments: Sequence[Commitment] = (),
    other_save_commitments: Sequence[Commitment] = (),
    previous_session_id: Optional[int] = None,
    previous_is_stale: bool = False,
    earliest_recent_ms: int = 0,
    earlier_commitment_count: int = 0,
    current_saves: Optional[Mapping[str, GameSave]] = None,
    unsaved_games: Sequence[str] = (),
    used_archive_ids: AbstractSet[int] = frozenset(),
    archive_corrections: Optional[Mapping[int, str]] = None,
    operator_notes: Sequence[str] = (),
    commitment_progress: Optional[Mapping[int, str]] = None,
    closed_commitments_this_session: Sequence[Tuple[int, str, str]] = (),
    known_players: Sequence["GamePlayer"] = (),
    speaking_mode: str = "gameplay",
    zones: Sequence[BriefZoneSpec] = BRIEF_ZONES,
) -> str:
    """Planner 系统提示词末尾的记忆摘要；所有分区与别的存档折叠行都空时返回空串（整段省略）。

    按 ``zones`` 定义的分区顺序渲染（边玩边说模式下【最近几场】后按需跟【忘不掉的名场面】，
    纯杂谈模式下展开跨存档【一起经历过的名场面】），每个分区各自计额、空区自动省略；
    别的存档里的记忆按 ``(game, save_id)`` 归并名字并折成每个存档一行。
    存档没换、说话模式没换、表没变时输出逐字节不变，前缀缓存照旧命中。
    """
    ctx = _build_render_context(
        archive_lines=archive_lines,
        snapshot_lines=snapshot_lines,
        commitments=commitments,
        other_save_commitments=other_save_commitments,
        previous_session_id=previous_session_id,
        previous_is_stale=previous_is_stale,
        earliest_recent_ms=earliest_recent_ms,
        earlier_commitment_count=earlier_commitment_count,
        current_saves=current_saves,
        unsaved_games=unsaved_games,
        used_archive_ids=used_archive_ids,
        archive_corrections=archive_corrections,
        operator_notes=operator_notes,
        commitment_progress=commitment_progress,
        closed_commitments_this_session=closed_commitments_this_session,
        speaking_mode=speaking_mode,
    )
    folded_other_saves = _render_folded_other_saves(ctx)
    operator_block: List[str] = []
    if ctx.operator_notes:
        operator_block = [_OPERATOR_NOTES_HEADER, *(f"- {note}" for note in ctx.operator_notes)]
    known_players_block = render_known_players_block(known_players)
    rendered_zones: List[str] = []
    for zone in zones:
        output = zone.render(ctx)
        if output.lines:
            rendered_zones.append("\n".join([zone.header, *output.lines]) if zone.header else "\n".join(output.lines))
    if not operator_block and not known_players_block and not folded_other_saves and not rendered_zones:
        return ""
    return "\n".join(
        [
            _BRIEF_HEADER,
            *render_save_heads(ctx.current_saves),
            *operator_block,
            *known_players_block,
            *folded_other_saves,
            *rendered_zones,
        ]
    )


def render_cue_header() -> str:
    """参考段里线索块的抬头（有卡片或提示行时才整块出现）。"""
    return _CUE_HEADER


def render_game_card(commitment: Commitment, *, game: str, unsure_save: bool = False) -> str:
    """游戏承诺线索：挂在这个游戏上、不针对具体观众的承诺；主播正在玩这个游戏时推。

    卡面不写"现在开着"：线索推送只认"正在玩"（有进行中的委派任务或刚有游戏事件），
    但规划器自己看得见眼前现场，卡面替它断言反而容易说错。别的存档里答应的不推这张卡；
    ``unsure_save``：这个游戏分存档、但这件承诺没记下是哪个存档，卡面让她先对一对眼前的世界。
    """
    quote = (commitment.quote or "").strip() or (commitment.what or "").strip()
    unsure = "不确定是在哪个存档里答应的，先对一对眼前的世界；" if unsure_save else ""
    return (
        f"[{render_commitment_number(commitment.id)}·{game}] "
        f"你之前说过「{quote}」，截至上一场还没做。这件承诺挂在你玩的游戏 {game} 上；{unsure}时机对再提。"
    )


# 游戏主控态社交事实线索的类别短标签（与回忆工具和社交事实渲染口径一致）
_SOCIAL_FACT_CUE_LABELS: Mapping[str, str] = {
    "works": "记着的事",
    "sharing": "共享惯例",
    "setting": "环境形态",
    "members": "成员关系",
}


def render_social_fact_card(fact: "SocialFact") -> str:
    """游戏主控态社交事实线索：清晰紧凑，不带内部数据库主键、不泄露直播间观众隐私。"""
    text = " ".join((fact.text or "").split())
    if not text:
        return ""
    label = _SOCIAL_FACT_CUE_LABELS.get(fact.kind, "记着的事")
    return f"[存档记忆·{label}] {text}"


def render_archive_card(line: ArchiveLine, *, why: str, is_previous: bool = False, note: str = "") -> str:
    """往事线索（被动想起）：编号、时间词、标题与原话，末尾写为什么想起来。

    ``note`` 是"在哪个存档里"一类的补充（见 ``saves.place_note``）；``why`` 写触发它的那件事
    （弹幕提到了某个词、她刚说到、走到了某个地点）。
    """
    when = _when_word(is_previous=is_previous, spoken=False)
    # 观众定下的事所在行：标题与原话里那位观众的名字换成"那位观众"
    title, quote = _line_texts(line)
    notes = [f"你说过「{quote}」"] if quote else []
    notes.extend(source_notes(line))
    if note:
        notes.append(note)
    body = f"{title}（{'；'.join(notes)}）" if notes else title
    return f"[{render_archive_number(line.id)}·{when}] {body}。想起它是因为{why}。"


def render_recalled_commitment_card(
    commitment: Commitment,
    *,
    why: str,
    unsure_save: bool = False,
    progress_note: str = "",
) -> str:
    """按意思想起的承诺线索：不针对具体观众的未了结承诺，给原话，写为什么想起来（可附本场最新进展）。

    承诺做没做是下播整理时判的，本场做了的还没记上——写"截至上一场还没做"，不替她断言眼下没做。
    """
    quote = (commitment.quote or "").strip() or (commitment.what or "").strip()
    unsure = "不确定是在哪个存档里答应的，先对一对眼前的世界；" if unsure_save else ""
    progress = " ".join(str(progress_note or "").split())
    progress_part = f"（{progress_label(progress)}）" if progress else ""
    return (
        f"[{render_commitment_number(commitment.id)}] 你之前说过「{quote}」，截至上一场还没做{progress_part}。"
        f"想起它是因为{why}；{unsure}时机对再提。"
    )


def render_joke_card(joke: str, *, message_id: str = "") -> str:
    """老梗线索：观众提到了老梗栏里的梗。梗本身已在老梗栏里，卡面只提醒"有人提了"。"""
    who = f"弹幕 {message_id} " if message_id else "观众"
    return f"[老梗] {who}提到了「{joke}」：老梗栏里有这个梗，接不接看眼前。"


def render_viewer_card(
    commitment: Commitment,
    *,
    viewer_label: str,
    message_id: str,
    is_previous: bool = False,
    place: str = "",
    progress_note: str = "",
) -> str:
    """对某位观众的承诺线索：只给动作标题，不提当时的缘由与原话（可附本场最新进展）。

    ``place`` 是挂了分存档游戏的承诺"在哪个存档里答应的"（见 ``saves.place_note``）：ta 开口时
    照推，但她得知道那件事是不是在眼下这个世界里。

    ``is_previous`` 按承诺登记在不在"上一场"给：本场与更早的都写"之前"——一条三场前
    的承诺说成上一场，主播会照着卡面在观众面前把时间说错。
    """
    when = _when_word(is_previous=is_previous, spoken=False)
    target = f"{viewer_label}（弹幕 {message_id}）在" if message_id else f"{viewer_label} 在"
    detail = f"{when}；{place}" if place else when
    progress = " ".join(str(progress_note or "").split())
    progress_part = f"（{progress_label(progress)}）" if progress else ""
    return (
        f"[{render_commitment_number(commitment.id)}·对{viewer_label}] "
        f"{target}。你答应过 ta：{(commitment.what or '').strip()}（{detail}）{progress_part}。"
        "只提答应的事，别提当时的缘由。"
    )


def render_player_card(
    player: "GamePlayer",
    history: Sequence["PlayerInteraction"],
    *,
    previous_session_id: Optional[int] = None,
    promises: Sequence[Tuple[Commitment, str]] = (),
    statements: Sequence[Tuple[str, str]] = (),
    commitment_progress: Optional[Mapping[int, str]] = None,
) -> str:
    """游戏玩家开口时的卡："这位是谁、和你有过什么"；以前没有往来、没答应过他什么、他也没说过什么的返回空串。

    卡面只写和她发生过的互动事实与他当时的名字：打过几次招呼、送过什么、切磋输赢、一起做过什么；
    不写他什么时间段上线、不写私聊。最近一次往来在上一场时写"上一场"，其余写"之前"。
    ``statements`` 是人批准过的他的自述（标题, 在哪个存档说的说明），写成"他跟你说过"：没批准的不写，
    自述也不进记忆摘要，只在他找她时由这张卡提起。
    ``promises`` 是答应过他、还没了结的事（承诺, 在哪个存档答应的说明），带承诺编号写在卡尾；
    若某条承诺有本场最新 ``commitment_progress``，顺带附注「（本场进展：…）」同步当前进度。
    对玩家的承诺不进记忆摘要，只在他露面时由这张卡提醒。
    """
    promise_text = ""
    if promises:
        progress_map = commitment_progress or {}
        items = []
        for commitment, place in promises:
            note = (
                f"{render_commitment_number(commitment.id)}；{place}"
                if place
                else render_commitment_number(commitment.id)
            )
            item_text = f"{(commitment.what or '').strip()}（{note}）"
            latest_progress = " ".join(str(progress_map.get(int(commitment.id), "") or "").split())
            if latest_progress:
                item_text = f"{item_text}（{progress_label(latest_progress)}）"
            items.append(item_text)
        promise_text = f"你答应过他：{'；'.join(items)}。"
    # 他自己说过的事：别的存档里说的照样提，但写明是在哪个存档说的（那座房子不一定在眼下这个世界里）
    said = "；".join(f"{title}（{place}）" if place else title for title, place in statements if title.strip())
    said_text = f"他跟你说过：{said}。" if said else ""
    if not history and not promise_text and not said_text:
        return ""
    greets = [item for item in history if item.kind == "greet"]
    gifts = [str(item.fact.get("said") or "").strip() for item in history if item.kind == "gift"]
    spars = [str(item.fact.get("result") or "") for item in history if item.kind == "spar"]
    together = [str(item.fact.get("title") or "").strip() for item in history if item.kind in ("together", "helped")]
    parts: List[str] = []
    if greets:
        times = sum(int(item.fact.get("count") or 0) for item in greets)
        parts.append(f"冲你打过 {times} 次招呼" if times > 1 else "冲你打过招呼")
    gifts = [item for item in gifts if item][:2]
    if gifts:
        parts.append(f"送过你东西（{'；'.join(gifts)}）")
    if spars:
        won, lost = spars.count("won"), spars.count("lost")
        score = "，".join(part for part in (f"你赢 {won} 局" if won else "", f"你输 {lost} 局" if lost else "") if part)
        parts.append(f"和你切磋过 {len(spars)} 场" + (f"（{score}）" if score else ""))
    together = [item for item in together if item][:2]
    if together:
        parts.append(f"一起做过：{'；'.join(together)}")
    if not parts and not promise_text and not said_text:
        return ""
    past = ""
    if parts:
        latest = history[0].live_session_id
        when = "上一场" if previous_session_id is not None and latest == previous_session_id else "之前"
        past = f"{when}他{'、'.join(parts)}。"
    aliases = player.effective_aliases()
    former = player.former_names()
    header_name = format_player_display(player.name, aliases)
    # 抬头与正文同源锚定常用称呼；同时存在曾用名时合并到同一对括号内，避免双括号嵌套
    name_notes: List[str] = []
    if aliases:
        name_notes.append(f"常叫：{'、'.join(aliases)}")
    if former:
        name_notes.append(f"以前叫 {'、'.join(former[-2:])}")
    name = f"{player.name}（{'；'.join(name_notes)}）" if name_notes else player.name
    return f"[玩家·{header_name}] {name} 在游戏里找你了。{past}{said_text}{promise_text}认得出他就好，别念清单。"


PresenceViewerItem = Union[Tuple[str, Optional[int]], Tuple[str, Optional[int], str, Sequence[str]]]


def render_familiar_viewer_card(
    *,
    user_name: str,
    tier: str,
    former_names: Sequence[str] = (),
    self_notes: Sequence[str] = (),
    authored_titles: Sequence[str] = (),
) -> str:
    """场内老观众发言时的老观众线索：汇总关系定位、曾用名、已批准近况与共同造梗归属；两项内容皆空时返回空串。"""
    notes = [item.strip() for item in self_notes if item and item.strip()]
    titles = [item.strip() for item in authored_titles if item and item.strip()]
    if not notes and not titles:
        return ""
    label = (user_name or "").strip() or "观众"
    role = "常来的老熟人" if tier == "close" else "眼熟的老观众"
    former_cleaned = [item.strip() for item in former_names if item and item.strip()]
    former_part = f"（以前叫{'、'.join(f'「{item}」' for item in former_cleaned)}）" if former_cleaned else ""
    notes_part = f"ta 跟你说过：{'；'.join(notes)}。" if notes else ""
    authored_part = f"当初{'、'.join(f'「{item}」' for item in titles)}就是和 ta 一起定的。" if titles else ""
    return (
        f"[老观众·{label}] {label}{former_part}是{role}。"
        f"{notes_part}{authored_part}"
        "只在话题沾边时顺嘴聊起，像熟人接话不背档案、不报场次或日期。"
    )


def _format_presence_viewer(item: PresenceViewerItem, now_ms: int) -> str:
    """单名在场老观众的展示片段：按熟悉度分层前缀并附曾用名与近远档位词，不透出具体场次数或日期。"""
    if len(item) == 2:
        name, prev_seen_ms = item
        tier = "none"
        former_names: Sequence[str] = ()
    else:
        name, prev_seen_ms, tier, former_names = item
    role_prefix = "常来的老熟人 " if tier == "close" else "眼熟的老观众 " if tier == "regular" else ""
    recency = _presence_tier(prev_seen_ms, now_ms)
    former_cleaned = [n.strip() for n in former_names if n and n.strip()]
    if former_cleaned:
        former_text = f"以前叫{'、'.join(f'「{n}」' for n in former_cleaned)}"
        return f"{role_prefix}{name}（{former_text}，{recency}）"
    return f"{role_prefix}{name}（{recency}）"


def render_presence_line(
    viewers: Sequence[PresenceViewerItem],
    *,
    now_ms: int,
    entered_names: Sequence[str] = (),
) -> str:
    """老观众在场一行：开口的老观众按熟悉度给称呼、曾用名与档位词，只进房没说话的老观众给"常来的某某进来了"。

    ``viewers`` 支持二元组 ``(昵称, 上次出现时刻)`` 或四元组 ``(昵称, 上次出现时刻, 熟悉度档位, 曾用名序列)``；
    ``entered_names`` 是本场刚进房但尚未说话的老观众提示文本（每场每人最多提示一次）。
    """
    entries = list(viewers)
    enters = [name.strip() for name in entered_names if name and name.strip()]
    if not entries and not enters:
        return ""
    lines: List[str] = []
    if entries:
        shown = entries[:MAX_PRESENCE_VIEWERS]
        parts = [_format_presence_viewer(entry, now_ms) for entry in shown]
        rest = len(entries) - len(shown)
        text = "、".join(parts)
        if rest > 0:
            text += f"，等 {rest} 位"
        lines.append(_PRESENCE_HEADER + text)
    if enters:
        shown_enters = enters[:MAX_PRESENCE_VIEWERS]
        enter_body = "、".join(f"常来的 {name} 进来了" for name in shown_enters)
        prefix = _PRESENCE_HEADER if not lines else ""
        lines.append(f"{prefix}{enter_body}（顺口欢迎一声就行，和进房名单是同一个人，别欢迎两遍）")
    return "\n".join(lines)


def _presence_tier(prev_seen_ms: Optional[int], now_ms: int) -> str:
    """档位词：三天以内来过写"前几天刚来过"，其余（含没有上次时刻）写"有阵子没来"。"""
    if prev_seen_ms is None:
        return PRESENCE_ABSENT_WORD
    elapsed = int(now_ms) - int(prev_seen_ms)
    return PRESENCE_RECENT_WORD if 0 <= elapsed <= PRESENCE_RECENT_MS else PRESENCE_ABSENT_WORD


def render_forget_notice(*, message_id: str) -> str:
    """遗忘回执：本批有人发了"忘了我"。用弹幕编号指人，不写名字、不复述 ta 说过的事。"""
    return (
        f'【已按"忘了我"处理】弹幕 {message_id} 的发送者：从现在起不再记录 ta，'
        'ta 的记录在下播后删除；删除前 ta 发"开玩笑的""算了"可以撤回。'
        "答应一声就好，别叫 ta 的名字，别复述 ta 说过的事。"
    )


def render_retract_notice(*, message_id: str) -> str:
    """遗忘回执：本批有人撤回了"忘了我"。"""
    return f'【已撤回"忘了我"】弹幕 {message_id} 的发送者：删除取消，照常记着 ta（撤回前那几条弹幕没记下）。'


def render_cue_block(
    *,
    cards: Sequence[str] = (),
    presence: str = "",
    notices: Sequence[str] = (),
) -> str:
    """参考段的线索块：卡片、老观众在场一行、遗忘回执按序拼起来；全空时返回空串。"""
    body = [line for line in [*cards, presence, *notices] if line]
    if not body:
        return ""
    return _CUE_HEADER + "\n" + "\n".join(body)


def render_spoken_archive(line: ArchiveLine, *, is_previous: bool = False) -> str:
    """回复器档：Planner 点名的那一行档案，交到 Replier 手里（只给标题，不含编号与原话）。"""
    # 观众定下的事所在行：标题里那位观众的名字换成"那位观众"
    title, _ = _line_texts(line)
    if not title:
        return ""
    when = _when_word(is_previous=is_previous, spoken=True)
    # 回复器档只给标题，观众定下的事的再注一句：说"大家定的"，别编出一个具体的人
    source = "（和观众一起定的，别说成是哪一位定的）" if source_notes(line) else ""
    return f"{_SPOKEN_HEADER}\n- {when}的事：{title}{source}。"


def render_spoken_memory(*, target_label: str, commitment: Commitment, is_previous: bool = False) -> str:
    """回复器档：Planner 点名的那一条，交到 Replier 手里（至多一条，不含编号与原话）。"""
    what = render_commitment_text(commitment, spoken=True)
    if not what:
        return ""
    when = _when_word(is_previous=is_previous, spoken=True)
    return f"{_SPOKEN_HEADER}\n- 你{when}答应过{target_label}：{what}。"
