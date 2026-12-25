"""下播整理产出的代码校验与引文证据回溯：模型说什么不算数，逐条按本场原料核对。

档案行、新承诺、了结、候选与更正去向全部在这里核对——逐字引文、所属游戏、对谁、不重复、完成说法要
有游戏记录撑着（核对失败的按硬冲突与软性未证实分型，软性的交复核轮）、疑问句不能当证据；没通过的
条目连同原话进整理报告，由运营者判断要不要在 WebUI 手建。
全部是纯函数：原料（SettleMaterial）与候选去重要读的仓储读口经参数显式传入，不调模型、不读配置、
不直接碰库。Settler 与本模块的依赖方向单向（settle → 本模块）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from src.agents.streamer.memory import refs
from src.agents.streamer.memory.render import memory_ref_numbers, render_commitment_number
from src.agents.streamer.memory.settle_candidates import (
    CandidateCheck,
    PlayerCandidateCheck,
    taken_from,
    validate_claimed_missing,
    validate_player_candidates,
    validate_viewer_candidates,
)
from src.agents.streamer.memory.settle_cues import verified_keywords, verified_place
from src.agents.streamer.memory.settlement_parse import _reply_player_of
from src.agents.streamer.memory.settle_proof import (
    CLAIM_PROVEN,
    CLAIM_SOFT_UNPROVEN,
    UNVERIFIED_MARK,
    infer_proof_outcome,
    is_done_claim,
    mark_unverified,
    proof_for_outcome,
    record_usable_as_evidence,
)
from src.agents.streamer.memory.textmatch import verbatim_quote
from src.agents.streamer.memory.zones import SessionHighlightGuard
from src.modules.logging import get_logger
from src.modules.storage.models.chat import SettleSpeechLine
from src.modules.storage.models.game_players import GameChatLine
from src.modules.storage.models.memory import (
    CommitmentClosure,
    PendingArchiveLine,
    PendingCommitment,
    UnregisteredItem,
)
from src.modules.storage.repos.memory_corrections import CORRECTION_VERDICT_LABELS, HARD_EVIDENCE_KINDS

if TYPE_CHECKING:
    # 仅类型注解引用：运行时不反向 import settle（依赖方向单向，settle → 本模块）
    from src.agents.streamer.memory.settle import SettleMaterial
    from src.modules.storage.models.memory import KeptSnapshotLine
    from src.modules.storage.repos.game_players import GamePlayerRepo
    from src.modules.storage.repos.sessions import SessionRepo

# 与 settle.py 取同一个日志名：整理管线的日志按 SessionSettler 过滤，跨文件保持同一来源可见
logger = get_logger("SessionSettler")

# 一次整理最多写几行本场新事（模型多给了就只取前几行；连同接住的行，一份快照的上限见 rolling）
MAX_ARCHIVE_LINES = 8
# 了结时说做完了、游戏记录里没核实到：承诺不了结，进整理报告的原因
_UNPROVEN_REASON = "说游戏里的事做完了，游戏记录里没核实到：没引记录，或引的记录都没做成、不是这个游戏、晚于她这句"
# 逐字引文与标题的上限（超出的引文整条丢弃，超出的标题按词边界安全截断；48 字可容纳含长英文账号名的完整标题）
MAX_QUOTE_CHARS = 80
MAX_TITLE_CHARS = 48

# "对谁"字段的已知取值：对具体观众 / 对全体观众。提示词只要求这两个值，
# 其余取值（含缺失、空串）一律不登记——认不出是谁就不能写进承诺表
_TARGET_PERSON = frozenset({"person", "viewer", "观众"})
_TARGET_EVERYONE = frozenset({"everyone", "all", "全体", "所有人", "大家"})
_TARGET_PLAYER = frozenset({"player", "玩家"})


@dataclass(frozen=True)
class PendingReviewClaim:
    """核对分型为"软性未证实"的完成说法，攒给复核轮判记录能否证明它。

    硬冲突（数量不符、引用的记录不存在或不能作证等）不进复核轮；``raw`` 是产生这行的
    模型输出条目，复核轮判"证明"后按它的身份登记复核授予（:func:`_claim_check` 的
    ``review_grants``），第二次校验同一批输出时据此放行。
    """

    claim_text: str
    game: str
    at_ms: int
    raw: Dict[str, Any]
    line: SettleSpeechLine


def _is_ascii_word_char(ch: str) -> bool:
    """判断字符是否属于连续 ASCII 标识符（字母/数字/下划线，用于防止截断切裂英文玩家账号名）。"""
    return ch.isascii() and (ch.isalnum() or ch == "_")


def clip_title(text: str, limit: int = MAX_TITLE_CHARS) -> str:
    """按字数安全截断标题（引文不截断，截过的引文已经不是逐字引文）。

    当截断落点恰好切在连续 ASCII 字母/数字/下划线词（如英文账号名）中间时，
    回退到该词起点之前（同时去除回退后的尾随空白），避免截出半截英文 ID；
    若回退后为空或仅剩孤立标点（如前导括号紧接超长英文词），则兜底截到上限。
    """
    cleaned = (text or "").strip()
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    cut = limit
    if _is_ascii_word_char(cleaned[cut - 1]) and _is_ascii_word_char(cleaned[cut]):
        word_start = cut - 1
        while word_start > 0 and _is_ascii_word_char(cleaned[word_start - 1]):
            word_start -= 1
        prefix = cleaned[:word_start].rstrip()
        if prefix and any(ch.isalnum() for ch in prefix):
            return prefix
    return cleaned[:limit].rstrip()


_clip = clip_title


def _as_line_number(raw: Any) -> Optional[int]:
    """模型给的台词编号：整数、纯数字或 #N 才认，其余当没给（口径定义见 refs.parse_line_number）。"""
    return refs.parse_line_number(raw)


def _as_commitment_ref(raw: Any) -> Optional[int]:
    """模型给的承诺编号：整数、纯数字、#N、约#N 都认，档# 不认（口径定义见 refs.parse_commitment_ref）。"""
    return refs.parse_commitment_ref(raw)


# 模型表达"没有"时常写成字符串：这些写法都按没填处理，不当成认不出的编号
_EMPTY_LITERALS = frozenset({"none", "null", "nil", "n/a", "na", "-", "无", "没有", "空", "否"})


def _game_of(raw: Any, material: SettleMaterial) -> Optional[str]:
    """模型给的游戏名换成本场认得的游戏；认不出就当与游戏无关。

    挂的游戏要么本场有游戏事件，要么是启用了的游戏 Agent：开错后马上重开的一两分钟里
    常常一条游戏事件都没记下，明明是游戏里的事却挂不上游戏，就会进记忆摘要、不玩这个
    游戏时也每场被念叨。事件行前面标着存档（"minecraft「新档」"），模型偶尔把存档名
    一起抄进游戏名，这时只认前面的游戏名。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    name = raw.strip()
    known = [*material.games, *material.game_agents]
    if name in known:
        return name
    for game in known:
        if name.startswith(f"{game}「"):
            return game
    return None


def _player_target(
    raw: Mapping[str, Any],
    line: Optional[SettleSpeechLine],
    chat: Optional[GameChatLine],
    material: SettleMaterial,
) -> Tuple[Optional[int], str]:
    """对玩家的承诺是对哪位：模型写的代号必须按两条证据路径之一对上，返回 (玩家主键, 对不上的原因)。

    台词行：落库时记下的回应对象必须就是他。游戏公屏那句：点了他的名字，或者紧接着他的话说的。
    """
    player_id = material.players.player_of(raw.get("player"))
    if player_id is None:
        return None, f"说的是对某位玩家答应，但玩家代号认不出（{str(raw.get('player') or '空')[:20]}），未登记"
    if line is not None:
        if _reply_player_of(line) != player_id:
            return None, "说的是对某位玩家答应，但这一行不是在回应这位玩家，未登记"
        return player_id, ""
    if chat is None or player_id not in material.players.targets.get(int(chat.id), frozenset()):
        return None, "游戏公屏这句没点这位玩家的名字，也不是紧接着他的话说的，未登记"
    return player_id, ""


def _has_value(raw: Any) -> bool:
    """模型是否真的填了这个字段（None、空串、纯空白与"无/none/null"一类写法都算没填）。

    same_as 填了却认不出时整条新承诺进未登记清单；模型把"不是同一件事"写成字符串
    ``"无"``、``"null"`` 很常见，按认不出处理会把一条正常的新承诺丢掉。
    """
    if raw is None:
        return False
    if isinstance(raw, str):
        text = raw.strip()
        return bool(text) and text.lower() not in _EMPTY_LITERALS
    return True


def _is_question_or_guess_quote(quote: str) -> bool:
    """判断截取的原话是不是不能当事实证据的疑问句：整段以问号收尾，或去掉收尾标点后以疑问助词「吗」结尾。"""
    stripped = (quote or "").strip()
    if not stripped:
        return True
    if stripped.endswith(("?", "？")):
        return True
    core = stripped.rstrip("。！!~～… ")
    return core.endswith("吗")


def _title_hits_viewer_name(title: str, viewer_names_lower: AbstractSet[str]) -> bool:
    """检查档案行标题是否写进了已知观众昵称（防泄露观众昵称，也防把念观众名字误当成给动物或物件起名）。"""
    if not title or not viewer_names_lower:
        return False
    lowered = title.lower()
    return any(vname in lowered for vname in viewer_names_lower)


def _quote_found_anywhere(
    quote: Any,
    material: SettleMaterial,
    *,
    include_game_chats: bool = False,
    preferred_line_number: Optional[int] = None,
    prefer: Optional[Callable[[Union[SettleSpeechLine, GameChatLine]], bool]] = None,
) -> Optional[Tuple[Union[SettleSpeechLine, GameChatLine], str]]:
    """全场检索兜底：所引行没过逐字校验时，在本场台词行里逐字检索这条引文。

    触发条件：模型填的行号没通过逐字引文校验时调用。
    执行顺序：收集本场逐字包含 ``quote`` 的全部候选行 -> 仅命中一行直接返回
    -> 多行同文命中时，优先挑满足 ``prefer``（如能通过游戏记录时间序核验）的候选行，
    同档内按距所引行号 ``preferred_line_number`` 最近优先，仍并列时取时刻更晚的行，
    避免早先出发预告发言截胡事后汇报并错挂 ``evidence_chat_id``。
    承诺的行宇宙还含她在游戏公屏打的行（与该处校验可及的行同一套）。
    超过 MAX_QUOTE_CHARS 的引文逐行校验自带长度上限，同样拒。
    """
    matches: List[Tuple[Optional[int], Union[SettleSpeechLine, GameChatLine], str]] = []
    for number, candidate in material.lines_by_number.items():
        verified = verbatim_quote(quote, candidate.content, MAX_QUOTE_CHARS)
        if verified is not None:
            matches.append((number, candidate, verified))
    if include_game_chats:
        for chat in material.players.lines_by_number.values():
            verified = verbatim_quote(quote, chat.content, MAX_QUOTE_CHARS)
            if verified is not None:
                matches.append((None, chat, verified))
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0][1], matches[0][2]

    # 多条台词均逐字包含同一引文时：优先保留满足核验谓词的候选，再按行号就近与较晚时刻排序
    pool = matches
    if prefer is not None:
        preferred_pool = [item for item in matches if prefer(item[1])]
        if preferred_pool:
            pool = preferred_pool

    def _rank(item: Tuple[Optional[int], Union[SettleSpeechLine, GameChatLine], str]) -> Tuple[int, int, int]:
        num, cand, _ = item
        if preferred_line_number is not None:
            dist = abs(num - preferred_line_number) if num is not None else 10**9
        else:
            dist = 0
        return (dist, -int(cand.timestamp_ms), -(num or 0))

    best = min(pool, key=_rank)
    return best[1], best[2]


def _later_proven_line(
    verified_quote: str,
    *,
    current_line: SettleSpeechLine,
    raw: Dict[str, Any],
    claim_text: str,
    material: SettleMaterial,
    game: str,
    allow_infer: bool = True,
) -> Optional[SettleSpeechLine]:
    """当完成类引文被模型直接挂到早于事件发生的同文预告行上时，查找更晚且能通过记录核验的逐字同文行。

    触发条件：原行已过逐字校验，但 ``_proven`` 未通过时调用。
    执行顺序：按时间顺序扫描本场晚于 ``current_line`` 且同样逐字包含 ``verified_quote`` 的台词行，
    返回首条能让 ``_proven`` 通过的行；若事后并无同文发言或记录本身不能作证则返回 None。
    """
    current_id = int(current_line.id)
    current_ts = int(current_line.timestamp_ms)
    for candidate in material.lines_by_number.values():
        if int(candidate.id) == current_id or int(candidate.timestamp_ms) <= current_ts:
            continue
        if verbatim_quote(verified_quote, candidate.content, MAX_QUOTE_CHARS) is None:
            continue
        if _proven(raw, claim_text, material, game, candidate, allow_infer=allow_infer):
            return candidate
    return None


def _quote_rescue_note(
    material: SettleMaterial,
    what: str,
    requested: Any,
    found: Union[SettleSpeechLine, GameChatLine],
) -> str:
    """兜底救回的条目在整理报告的留痕文案：引文逐字对但行号引错，注明实际落在哪一行。

    运营者可见之外兼作绊线：哪天大量命中，说明模型给的行号已系统性错位。
    """
    where: Optional[str] = None
    for number, line in material.lines_by_number.items():
        if int(line.id) == int(found.id):
            where = f"第 {number} 行"
            break
    if where is None:
        for number, chat in material.players.lines_by_number.items():
            if int(chat.id) == int(found.id):
                where = f"游戏公屏 {number}"
                break
    note = f"「{what}」的引文实际落在{where or '本场的其他台词'}，非所引第 {requested} 行"
    logger.info(f"场次 {material.live_session_id}：{note}")
    return note


def _line_of(raw: Any, material: SettleMaterial) -> Optional[SettleSpeechLine]:
    """模型给的行号换成台词行；行号缺失或不是本场她的台词时返回 None。"""
    number = _as_line_number(raw)
    if number is None:
        return None
    return material.lines_by_number.get(number)


def _correction_evidence_of(raw: Any, material: SettleMaterial) -> Optional[str]:
    """解析模型填的 ``correction`` 编号；仅当指向本场有外部依据的更正时返回证据描述（self_seen 不顶替台词）。"""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    for prefix in ("更正#", "更正", "#"):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    if not text.isdigit():
        return None
    idx = int(text)
    if not 1 <= idx <= len(material.corrections):
        return None
    item = material.corrections[idx - 1]
    if item.verdict == "progress":
        # progress 仅记录阶段性进展，不作为移除旧档案行的 drop 依据
        return None
    if item.evidence_kind not in HARD_EVIDENCE_KINDS:
        return None
    label = CORRECTION_VERDICT_LABELS.get(item.verdict, item.verdict)
    quote_part = f"｜{item.evidence_quote}" if item.evidence_quote else ""
    return f"更正{idx}（{label}）：{item.summary}{quote_part}"


def _evaluate_corrections(
    material: SettleMaterial,
    kept: Sequence[KeptSnapshotLine],
) -> Tuple[List[UnregisteredItem], Dict[int, str]]:
    """核对本场每条更正在快照里的去向：针对旧档案行却仍原样保留的记进未登记清单供人工复核。"""
    if not material.corrections:
        return [], {}
    previous_ids = {int(item.line.id) for item in material.previous.lines} if material.previous is not None else set()
    surviving_ids = {int(item.archive_line_id) for item in kept}
    misses: List[UnregisteredItem] = []
    dispositions: Dict[int, str] = {}
    for item in material.corrections:
        if item.target_kind == "cross_promise":
            # 跨端约定已当场终态，本地没有可改行：计入统计与处置回填（applied），不产生复核告警
            dispositions[int(item.id)] = "applied"
        elif (
            item.target_kind == "archive"
            and item.verdict != "progress"
            and item.archive_line_id is not None
            and int(item.archive_line_id) in previous_ids
            and int(item.archive_line_id) in surviving_ids
        ):
            dispositions[int(item.id)] = "unhandled"
            misses.append(
                UnregisteredItem(
                    kind="archive",
                    what=_clip(f"档#{item.archive_line_id} 更正：{item.summary}", MAX_TITLE_CHARS),
                    quote=item.evidence_quote,
                    reason="本场有场内更正但快照仍保留原行，请人工复核",
                )
            )
        else:
            dispositions[int(item.id)] = "applied"
    return misses, dispositions


def _validate_archive(
    rows: List[Any],
    material: SettleMaterial,
    *,
    rescue_notes: Optional[List[str]] = None,
    review_grants: Optional[Mapping[int, str]] = None,
) -> Tuple[List[PendingArchiveLine], List[UnregisteredItem], List[PendingReviewClaim]]:
    """本场新写的档案行的校验：逐字引文 + 至多 8 行；没通过的连同原话进未登记清单。

    挂的游戏与承诺同一口径；挂了游戏的，按那行台词的时刻认是在哪个存档里说的。
    ``lasting`` 只认布尔真值（名字、住处、关系这类稳定的事，快照取舍时先留）。
    触发词与地点由代码核对（见 ``settle_cues``），对不上的丢掉、行照写；地点只给挂了游戏的行。
    替换旧行的新行也走这里，与新事同一个口径。
    ``rescue_notes`` 收行号引错但全场检索兜底救回的留痕（给整理报告），不传就不留。
    ``review_grants`` 是复核轮判"证明"的授予（键为模型输出条目的 id()），口径见 :func:`_claim_check`。
    返回的第三项是核对分型为软性未证实的条目（硬冲突不含在内），供复核轮判记录能否证明这些说法。
    """
    written: List[PendingArchiveLine] = []
    missed: List[UnregisteredItem] = []
    pending_reviews: List[PendingReviewClaim] = []
    highlight_guard = SessionHighlightGuard()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        # 兜底救回的留痕先记着所引行号，条目过了后面全部守卫、真收档时才写进报告
        rescued_requested: Any = None
        if len(written) >= MAX_ARCHIVE_LINES:
            break
        title = _clip(str(raw.get("title") or ""), MAX_TITLE_CHARS)
        quote = str(raw.get("quote") or "").strip()
        line = _line_of(raw.get("line"), material)
        if line is None:
            missed.append(UnregisteredItem(kind="archive", what=title, quote=quote, reason="引用的不是本场她的台词"))
            continue
        if not title:
            missed.append(UnregisteredItem(kind="archive", quote=quote, reason="没有标题"))
            continue
        game_name = _game_of(raw.get("game"), material)
        requested_num = _as_line_number(raw.get("line"))
        verified = verbatim_quote(quote, line.content, MAX_QUOTE_CHARS)
        if verified is None:
            # 行号引错但引文逐字对是模型的常见失误：全场检索兜底时结合游戏记录时间序与所引行号就近选择，
            # 防止同一短语在早先出发预告句里也出现时误抓回早先发言
            prefer_fn: Optional[Callable[[Union[SettleSpeechLine, GameChatLine]], bool]] = None
            if game_name is not None and material.game_records and is_done_claim(f"{title} {quote}"):
                claim_probe = f"{title} {quote}"
                game_probe = game_name

                def _prefer_archive_line(
                    cand: Union[SettleSpeechLine, GameChatLine],
                    *,
                    raw_item: Dict[str, Any] = raw,
                    probe_text: str = claim_probe,
                    probe_game: str = game_probe,
                ) -> bool:
                    return isinstance(cand, SettleSpeechLine) and _proven(
                        raw_item, probe_text, material, probe_game, cand
                    )

                prefer_fn = _prefer_archive_line
            found = _quote_found_anywhere(
                quote,
                material,
                preferred_line_number=requested_num,
                prefer=prefer_fn,
            )
            if found is None:
                missed.append(
                    UnregisteredItem(
                        kind="archive",
                        what=title,
                        quote=quote,
                        reason=f"原话不是第 {raw.get('line')} 行的逐字片段（或超过 {MAX_QUOTE_CHARS} 字）",
                    )
                )
                continue
            rescued_line, verified = found
            line = rescued_line
            rescued_requested = raw.get("line")
        if _is_question_or_guess_quote(verified):
            missed.append(
                UnregisteredItem(
                    kind="archive",
                    what=title,
                    quote=verified,
                    reason="疑问句或猜测句不能当事实的证据",
                )
            )
            continue
        if _title_hits_viewer_name(title, material.viewer_names_guard):
            missed.append(
                UnregisteredItem(
                    kind="archive",
                    what="",
                    quote="",
                    reason="标题含有观众昵称（不得写观众昵称，或误把观众名字当成事物名）",
                )
            )
            continue
        # 游戏里做成了什么：要有一条不晚于她这句的游戏记录撑着，嘴上说做好了不算。没核实到的照写，
        # 写成"她说……（游戏记录里没核实到）"、不当稳定的事，也强制禁止标为名场面（防吹牛当名场面沉淀）；
        # 单场新事至多保留前 2 条名场面，超出部分自动降为普通进展
        claim_text = f"{title} {verified}"
        verdict = (
            CLAIM_PROVEN
            if game_name is None
            else _claim_check(raw, claim_text, material, game_name, line, review_grants=review_grants)
        )
        unverified = game_name is not None and verdict != CLAIM_PROVEN
        if unverified and game_name is not None:
            # 若模型错把完成说法的引文直接填成了早于事件发生的同文预告行，仅当本场存在更晚且逐字同文、
            # 又能通过游戏记录时间序核验的台词行时自动改挂，既纠正 evidence_chat_id 又避免误标未核实
            later_line = _later_proven_line(
                verified,
                current_line=line,
                raw=raw,
                claim_text=claim_text,
                material=material,
                game=game_name,
            )
            if later_line is not None:
                line = later_line
                unverified = False
                if rescued_requested is None:
                    rescued_requested = raw.get("line")
        if unverified and verdict == CLAIM_SOFT_UNPROVEN and game_name is not None:
            # 软性未证实（没引编号，或只是对象名/动作对不上而数量无冲突）标"待复核"，
            # 交复核轮判记录能否证明；硬冲突（数量不符、引用的记录不存在或不能作证）终审存疑，不进复核轮
            pending_reviews.append(
                PendingReviewClaim(
                    claim_text=claim_text,
                    game=game_name,
                    at_ms=int(line.timestamp_ms),
                    raw=raw,
                    line=line,
                )
            )
        is_unverified = unverified or title.endswith(UNVERIFIED_MARK)
        is_highlight = highlight_guard.allows(raw.get("highlight") is True, unverified=is_unverified)
        save = material.saves.save_at(game_name, int(line.timestamp_ms))
        place = ""
        if game_name is not None:
            place = verified_place(
                raw.get("place"),
                places=material.places,
                texts=(title, line.content or ""),
                marks=material.place_marks,
                at_ms=int(line.timestamp_ms),
                save_id=save.id,
            )
        if rescue_notes is not None and rescued_requested is not None:
            rescue_notes.append(_quote_rescue_note(material, title, rescued_requested, line))
        written.append(
            PendingArchiveLine(
                text=mark_unverified(title) if unverified else title,
                quote=verified,
                evidence_chat_id=int(line.id),
                game=game_name,
                save_id=save.id,
                save_name=save.name,
                lasting=raw.get("lasting") is True and not is_unverified,
                highlight=is_highlight,
                keywords=verified_keywords(raw.get("keywords"), title, verified),
                place=place,
            )
        )
    return written, missed, pending_reviews


def _validate_commitments(
    rows: List[Any],
    material: SettleMaterial,
    *,
    closed_ids: AbstractSet[int] = frozenset(),
    mentioned_out: Optional[Set[int]] = None,
    rescue_notes: Optional[List[str]] = None,
) -> Tuple[List[PendingCommitment], List[UnregisteredItem]]:
    """新承诺的校验：逐字引文、所属游戏、对谁、不重复。

    对游戏玩家的承诺证据可以是台词行（记下了在回应他），也可以是她在游戏公屏打的那句（``chat``），
    对谁按 ``_player_target`` 核对；游戏公屏那句只登记对玩家的承诺。

    ``closed_ids`` 是本次整理了结的旧承诺编号。台词点名了某条旧承诺（记忆引用里有它的编号）时：
    那条本场被了结了，这一行里的新答应多半是换了个做法（"画我画不了，下次用方块给你拼一幅"），
    照常登记；没了结，就当她又提了一遍旧事，不新建，写进未登记清单，运营者在整理报告里看得见。
    """
    written: List[PendingCommitment] = []
    missed: List[UnregisteredItem] = []
    open_ids = {int(row.id) for row in material.open_commitments}
    void_ids = {commitment_id for commitment_id, _what in material.void_titles}
    used_lines: Set[int] = set()
    used_chats: Set[int] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        # 兜底救回的留痕先记着所引行号，条目过了后面全部守卫、真登记时才写进报告
        rescued_requested: Any = None
        what = _clip(str(raw.get("what") or ""), MAX_TITLE_CHARS)
        quote = str(raw.get("quote") or "").strip()
        line = _line_of(raw.get("line"), material)
        # 没给台词行时看是不是她在游戏公屏打的那句（只用来登记对玩家的承诺）
        chat = material.players.chat_line(raw.get("chat")) if line is None else None
        if line is None and chat is None:
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason="引用的不是本场她的台词或她在游戏公屏打的字",
                )
            )
            continue
        where = f"第 {raw.get('line')} 行" if line is not None else f"游戏公屏 {raw.get('chat')}"
        if not what:
            missed.append(UnregisteredItem(kind="commitment", quote=quote, reason="没有动作标题"))
            continue
        same_as_raw = raw.get("same_as")
        same_as = _as_commitment_ref(same_as_raw)
        if same_as is None and _has_value(same_as_raw):
            # 认不出编号就不猜：宁可进未登记清单让运营者判断，也不把重申的事又登记一遍
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason=f"same_as 编号认不出（{str(same_as_raw)[:20]}），未登记",
                )
            )
            continue
        if same_as is not None and same_as in open_ids:
            if mentioned_out is not None:
                mentioned_out.add(int(same_as))
            logger.info(f"场次 {material.live_session_id}：模型认出这是又说了一遍 #{same_as}，不新建")
            continue
        if same_as is not None and same_as in void_ids:
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason=f"与已判误记的 #{same_as} 相近，未登记",
                )
            )
            continue
        referenced = memory_ref_numbers(line.memory_refs) if line is not None else set()
        if referenced and not referenced & closed_ids:
            if mentioned_out is not None:
                mentioned_out.update(int(cid) for cid in (referenced & open_ids))
            # 点名的旧承诺本场都没了结：按又提起旧事处理，不新建；进报告而不是静默丢掉
            named = "、".join(render_commitment_number(number) for number in sorted(referenced))
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason=f"这一行提到了旧承诺 {named}，本场没有了结，按又提起旧事处理，未登记",
                )
            )
            continue
        if (line is not None and int(line.id) in used_lines) or (chat is not None and int(chat.id) in used_chats):
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason="同一句台词只登记一条承诺",
                )
            )
            continue
        verified = verbatim_quote(quote, (line if line is not None else chat).content, MAX_QUOTE_CHARS)
        if verified is None:
            # 行号引错但引文逐字对是模型的常见失误：全场检索兜底（行宇宙含她在游戏公屏打的行），
            # 后续按实际所在行认对谁、去重
            found = _quote_found_anywhere(
                quote,
                material,
                include_game_chats=True,
                preferred_line_number=_as_line_number(raw.get("line")),
            )
            if found is None:
                missed.append(
                    UnregisteredItem(
                        kind="commitment",
                        what=what,
                        quote=quote,
                        reason=f"原话不是{where}的逐字片段（或超过 {MAX_QUOTE_CHARS} 字）",
                    )
                )
                continue
            rescued_line, verified = found
            if isinstance(rescued_line, GameChatLine):
                line, chat = None, rescued_line
            else:
                line, chat = rescued_line, None
            rescued_requested = raw.get("line")
        target = str(raw.get("to") or "").strip().lower()
        viewer_id: Optional[int] = None
        player_id: Optional[int] = None
        if target not in _TARGET_PERSON and target not in _TARGET_EVERYONE and target not in _TARGET_PLAYER:
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason=f"「对谁」字段认不出（{str(raw.get('to') or '空')[:20]}），未登记",
                )
            )
            continue
        if chat is not None and target not in _TARGET_PLAYER:
            # 游戏公屏上冲所有人说的话看不出是对哪位玩家，也不是播给观众的台词：不登记
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=what,
                    quote=quote,
                    reason="游戏公屏上打的字只登记对某位玩家的承诺，未登记",
                )
            )
            continue
        if target in _TARGET_PERSON and line is not None:
            reply_viewer_id = line.reply_viewer_id
            if reply_viewer_id is None:
                missed.append(
                    UnregisteredItem(
                        kind="commitment",
                        what=what,
                        quote=quote,
                        reason="说的是对某位观众答应，但这一行没有回应任何弹幕",
                    )
                )
                continue
            if bool(line.reply_simulated):
                missed.append(
                    UnregisteredItem(
                        kind="commitment",
                        what=what,
                        quote=quote,
                        reason="回应的是模拟观众的弹幕，不当成对真实观众的承诺",
                    )
                )
                continue
            viewer_id = int(reply_viewer_id)
        if target in _TARGET_PLAYER:
            player_id, reason = _player_target(raw, line, chat, material)
            if player_id is None:
                missed.append(UnregisteredItem(kind="commitment", what=what, quote=quote, reason=reason))
                continue
        if chat is not None:
            # 游戏公屏那句一定是在那个游戏、那个存档里打的：游戏与存档取它自己的
            game_name: Optional[str] = _game_of(chat.game, material) or chat.game
            save_id, save_name = chat.save_id, chat.save_name
        else:
            # 挂了游戏的，按答应那句话的时刻认是在哪个存档里答应的
            game_name = _game_of(raw.get("game"), material)
            save = material.saves.save_at(game_name, int(line.timestamp_ms))
            save_id, save_name = save.id, save.name
        if rescue_notes is not None and rescued_requested is not None:
            rescue_notes.append(_quote_rescue_note(material, what, rescued_requested, line or chat))
        written.append(
            PendingCommitment(
                what=what,
                quote=verified,
                evidence_chat_id=int(line.id) if line is not None else None,
                evidence_game_chat_id=int(chat.id) if chat is not None else None,
                viewer_id=viewer_id,
                target_player_id=player_id,
                game=game_name,
                save_id=save_id,
                save_name=save_name,
            )
        )
        if line is not None:
            used_lines.add(int(line.id))
        if chat is not None:
            used_chats.add(int(chat.id))
    return written, missed


def _proven(
    raw: Dict[str, Any],
    text: str,
    material: SettleMaterial,
    game: str,
    line: SettleSpeechLine,
    *,
    allow_infer: bool = True,
) -> bool:
    """这一条站得住：不是完成说法，或引的游戏记录撑得住它；本场没有游戏记录时无从核对，算站得住。"""
    return _claim_check(raw, text, material, game, line, allow_infer=allow_infer) == CLAIM_PROVEN


def _claim_check(
    raw: Dict[str, Any],
    text: str,
    material: SettleMaterial,
    game: str,
    line: SettleSpeechLine,
    *,
    allow_infer: bool = True,
    review_grants: Optional[Mapping[int, str]] = None,
) -> str:
    """完成说法核对的分型结论（口径见 settle_proof 的分型常量）。

    执行顺序：不是完成说法或本场没有游戏记录时无从核对，按已证实；显式填写 evidence 时严格按所引
    编号核对，失败不落回兜底（绝不绕过显式指向失败记录的错引）；仅在允许兜底（场次档案行）且模型
    未填 evidence 时才按实质词元兜底核实；旧承诺结案不启用兜底，必须显式引用有效记录编号。
    ``review_grants`` 是复核轮判"证明"的条目（键为模型输出条目的 id()，值为复核给的记录编号）：
    授予的编号要过硬校验（存在、能作证、同游戏、不晚于这句、与声明数量不冲突）才放行；硬冲突
    条目复核轮不会给授予，也不允许任何授予翻掉硬冲突——数量不符、引用不存在的记录不可被复核改写。
    """
    if not material.game_records or not is_done_claim(text):
        return CLAIM_PROVEN
    at_ms = int(line.timestamp_ms)
    ref = raw.get("evidence")
    if _has_value(ref):
        verdict = proof_for_outcome(ref, material.game_records, game=game, at_ms=at_ms, claim_text=text)[1]
        if verdict == CLAIM_PROVEN:
            return verdict
        if verdict != CLAIM_SOFT_UNPROVEN or review_grants is None:
            return verdict
        grant = review_grants.get(id(raw))
        if grant is not None and record_usable_as_evidence(
            grant, material.game_records, game=game, at_ms=at_ms, claim_text=text
        ):
            return CLAIM_PROVEN
        return verdict
    if review_grants is not None:
        grant = review_grants.get(id(raw))
        if grant is not None and record_usable_as_evidence(
            grant, material.game_records, game=game, at_ms=at_ms, claim_text=text
        ):
            return CLAIM_PROVEN
    if not allow_infer:
        return CLAIM_SOFT_UNPROVEN
    return infer_proof_outcome(text, material.game_records, game=game, at_ms=at_ms)[1]


def _validate_closures(
    rows: List[Any],
    material: SettleMaterial,
    *,
    rescue_notes: Optional[List[str]] = None,
) -> Tuple[List[CommitmentClosure], List[UnregisteredItem]]:
    """了结的校验：只能了结本场之前就有的未了结承诺，且引文逐字。"""
    written: List[CommitmentClosure] = []
    missed: List[UnregisteredItem] = []
    open_by_id = {int(row.id): row for row in material.open_commitments}
    open_ids = set(open_by_id)
    closed_ids: Set[int] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        # 兜底救回的留痕先记着所引行号，条目过了后面全部守卫、真了结时才写进报告
        rescued_requested: Any = None
        commitment_id_raw = raw.get("id")
        commitment_id = _as_commitment_ref(commitment_id_raw)
        quote = str(raw.get("quote") or "").strip()
        if commitment_id is None:
            if _has_value(commitment_id_raw):
                missed.append(
                    UnregisteredItem(
                        kind="commitment",
                        what=f"了结 {str(commitment_id_raw)[:20]}",
                        quote=quote,
                        reason="承诺编号认不出，未登记",
                    )
                )
            continue
        if commitment_id not in open_ids:
            # 运营者已判误记或已了结的条目不归模型改：记下来便于排查，不改库
            logger.info(
                f"场次 {material.live_session_id}：模型了结的 #{commitment_id} 不是未了结的旧承诺"
                "（可能已了结或判误记），跳过"
            )
            continue
        if commitment_id in closed_ids:
            continue
        line = _line_of(raw.get("line"), material)
        if line is None:
            missed.append(
                UnregisteredItem(
                    kind="commitment",
                    what=f"了结 #{commitment_id}",
                    quote=quote,
                    reason="引用的不是本场她的台词",
                )
            )
            continue
        game = open_by_id[int(commitment_id)].game
        verified = verbatim_quote(quote, line.content, MAX_QUOTE_CHARS)
        if verified is None:
            # 行号引错但引文逐字对是模型的常见失误：全场检索兜底，优先选满足游戏记录时间序且距所引行号最近的台词行
            closure_prefer: Optional[Callable[[Union[SettleSpeechLine, GameChatLine]], bool]] = None
            if game and material.game_records and is_done_claim(quote):
                closure_game = game

                def _prefer_closure_line(
                    cand: Union[SettleSpeechLine, GameChatLine],
                    *,
                    raw_item: Dict[str, Any] = raw,
                    probe_quote: str = quote,
                    probe_game: str = closure_game,
                ) -> bool:
                    return isinstance(cand, SettleSpeechLine) and _proven(
                        raw_item, probe_quote, material, probe_game, cand, allow_infer=False
                    )

                closure_prefer = _prefer_closure_line
            found = _quote_found_anywhere(
                quote,
                material,
                preferred_line_number=_as_line_number(raw.get("line")),
                prefer=closure_prefer,
            )
            if found is None:
                missed.append(
                    UnregisteredItem(
                        kind="commitment",
                        what=f"了结 #{commitment_id}",
                        quote=quote,
                        reason="原话不是所引那一行的逐字片段",
                    )
                )
                continue
            rescued_line, verified = found
            line = rescued_line
            # 留痕先记着所引行号，条目过了后面全部守卫、真了结时才写进报告
            rescued_requested = raw.get("line")
        # 挂了游戏的承诺说"做完了"：必须显式引一条撑得住的游戏记录编号（不靠语义兜底结案）；说做不到、不做了的不用
        if game and not _proven(raw, verified, material, game, line, allow_infer=False):
            later_line = _later_proven_line(
                verified,
                current_line=line,
                raw=raw,
                claim_text=verified,
                material=material,
                game=game,
                allow_infer=False,
            )
            if later_line is not None:
                line = later_line
                if rescued_requested is None:
                    rescued_requested = raw.get("line")
            else:
                missed.append(
                    UnregisteredItem(
                        kind="commitment", what=f"了结 #{commitment_id}", quote=verified, reason=_UNPROVEN_REASON
                    )
                )
                continue
        if rescue_notes is not None and rescued_requested is not None:
            rescue_notes.append(_quote_rescue_note(material, f"了结 #{commitment_id}", rescued_requested, line))
        written.append(
            CommitmentClosure(commitment_id=int(commitment_id), close_chat_id=int(line.id), close_quote=verified)
        )
        closed_ids.add(int(commitment_id))
    return written, missed


async def _check_player_candidates(
    rows: Any,
    material: SettleMaterial,
    *,
    players_repo: GamePlayerRepo,
) -> PlayerCandidateCheck:
    """核对找承诺那次顺带列出的玩家自述：只进待审表，人批准才进那位玩家的玩家线索。

    本场没有游戏玩家与游戏公屏原料时不核对（模型没见过他们的话）；字段不是列表时只告警、当没有：
    这一项是附带的，不该让整场整理失败。批准、驳回记录读不到时照常核对，只是少了这一道去重。
    """
    if rows is None or rows == [] or players_repo is None or not material.players.codes:
        return PlayerCandidateCheck()
    if not isinstance(rows, list):
        logger.warning(f"场次 {material.live_session_id}：模型输出的 player_candidates 不是列表，这一项按没有处理")
        return PlayerCandidateCheck()
    decided: Dict[int, List[str]] = {}
    rejected_chats: List[int] = []
    try:
        decided, rejected_chats = await players_repo.player_candidate_keys()
    except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
        logger.warning(f"读审过的玩家自述失败，本次不按审过的记录去重: {exc}", exc=exc)
    try:
        return validate_player_candidates(
            rows,
            players=material.players,
            line_of=lambda raw: _line_of(raw, material),
            decided_titles=decided,
            rejected_player_chats=rejected_chats,
        )
    except Exception as exc:  # noqa: BLE001 - 自述是附带的，核对出错只丢自述，整理照常写入
        logger.warning(f"场次 {material.live_session_id} 核对玩家自述出错，本场不出自述候选: {exc}", exc=exc)
        return PlayerCandidateCheck()


async def _check_claimed(
    rows: Any,
    material: SettleMaterial,
    commitments: Sequence[PendingCommitment],
    closures: Sequence[CommitmentClosure],
    *,
    sessions_repo: SessionRepo,
) -> CandidateCheck:
    """核对找承诺那次顺带列出的"她说欠着、承诺记录里却找不到的"，只进待审区，人批准才登记成承诺。

    记录里对得上的不列：未了结、已了结、本场新登记的标题，以及本场已经作了新承诺或了结证据的那几行。
    字段不是列表时只告警、当没有：这一项是附带的，不该让整场整理失败。
    """
    if rows is None or rows == []:
        return CandidateCheck()
    if not isinstance(rows, list):
        logger.warning(f"场次 {material.live_session_id}：模型输出的 claimed_missing 不是列表，这一项按没有处理")
        return CandidateCheck()
    rejected_lines: List[int] = []
    rejected_titles: List[str] = []
    try:
        rejected_lines, rejected_titles = await sessions_repo.rejected_claim_keys()
    except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
        logger.warning(f"读驳回过的「她说欠着的」候选失败，本次不按驳回记录去重: {exc}", exc=exc)
    return validate_claimed_missing(
        rows,
        line_of=lambda raw: _line_of(raw, material),
        game_of=lambda raw: _game_of(raw, material),
        saves=material.saves,
        commitment_titles=[
            *(row.what for row in material.open_commitments),
            *(what for _commitment_id, what in material.closed_titles),
            *(item.what for item in commitments),
        ],
        taken_lines=[
            *(item.evidence_chat_id for item in commitments if item.evidence_chat_id is not None),
            *(closure.close_chat_id for closure in closures if closure.close_chat_id is not None),
        ],
        rejected_reply_chats=rejected_lines,
        rejected_titles=rejected_titles,
    )


async def _check_candidates(
    rows: Any,
    material: SettleMaterial,
    new_lines: List[PendingArchiveLine],
    *,
    sessions_repo: SessionRepo,
) -> CandidateCheck:
    """核对档案那次调用顺带列出的观众候选：和本场新写、上一份档案、驳回过的都去重。

    驳回记录读不到时照常核对，只是少了这一道去重（下次整理还会再列，人再驳回一次即可）。
    """
    rejected_chats: List[int] = []
    rejected_titles: List[str] = []
    try:
        rejected_chats, rejected_titles = await sessions_repo.rejected_candidate_keys()
    except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
        logger.warning(f"读驳回过的观众候选失败，本次不按驳回记录去重: {exc}", exc=exc)
    decided_self_titles: Dict[int, List[str]] = {}
    rejected_self_chats: List[int] = []
    decided_self_fn = getattr(sessions_repo, "decided_viewer_self_keys", None)
    if callable(decided_self_fn):
        try:
            decided_self_titles, rejected_self_chats = await decided_self_fn()
        except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
            logger.warning(f"读审过的老观众近况候选失败，本次不按审过的记录去重: {exc}", exc=exc)
    # 去重依据：上一份档案、本场留下的观众定下的事行（重新整理时批准过的不再列）、本场新写的行
    base = [*(material.previous.lines if material.previous is not None else []), *material.carried]
    new_evidence, new_titles = taken_from(new_lines)
    old_evidence, old_titles = taken_from(base)
    return validate_viewer_candidates(
        rows,
        line_of=lambda raw: _line_of(raw, material),
        game_of=lambda raw: _game_of(raw, material),
        saves=material.saves,
        taken_evidence=[*new_evidence, *old_evidence],
        taken_titles=[*new_titles, *old_titles],
        rejected_viewer_chats=rejected_chats,
        rejected_titles=rejected_titles,
        familiar_viewer_ids=material.familiar_viewer_ids,
        decided_self_titles=decided_self_titles,
        rejected_self_chats=rejected_self_chats,
    )
