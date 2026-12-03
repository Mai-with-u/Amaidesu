"""下播整理：把一场正式直播整理成承诺表与场次档案。

触发与调度
----------
live.ended 之后、道别句播完才排进后台，一次整理待整理的场次；进程启动时也调一次，
补上上次没整理完的。只挑已结束、settled_at_ms 为空、自动重试次数没用完的正式场，按
开播时刻从早到晚逐场整理。彩排场永远不在候选里。

一场失败不挡后面的场：任何一次调用失败、输出读不懂或输入超出模型窗口（调用本身报错），
这一场整场不提交，重试次数加一并把原因写进整理报告；次数用满后不再自动补跑，等运营者
在 WebUI 点「重新整理」把次数清零。一场一个事务：校验全部通过才落进 apply_settlement，
重跑时先在同一事务里清掉本场旧档案与本场登记的未了结承诺再写，不会重复登记。

同一场的整理可能被下播后台、开播补整理与隐私清理前的等待同时触发：进程内按场次共享
同一个在途任务，只调一次模型；存储侧再用「整理完成时刻为空」抢占，两个进程同时跑也只
有一个写事务成功。

每次调用各只做一种判断
----------------------
1. 场次档案：她的全部播出台词加游戏里的事，挑值得下次开播提起的至多 8 行新事；同时对上一份
   快照逐行挑留、去掉（要本场证据）或替换（要本场原话），代码再按固定规则凑成本场快照
   （只引用原行、至多 12 行，见 ``rolling``）；
2. 找新承诺：她的全部台词（附被回应的弹幕、回应的是哪位游戏玩家）、她在游戏公屏打的字加她能做的
   事，找出当众答应过、还没兑现的事；顺带列出她说欠着、账上却找不到的事（只进待审区，人批准才登记），
   以及游戏玩家在游戏公屏说的关于他自己、她当场接住了的事（玩家自述，进另一张待审表）；
3. 了结旧承诺：只在本场之前有未了结承诺时才调，判她说没说明白做完了或不做了；
4. 更新游戏社交事实：只在接了社交事实仓储、本场有玩家游戏公屏、互动或现有事实时才调；原料是紧凑集
   （玩家游戏公屏、互动记录、游戏记录、记住的地点、现有事实），归纳她的角色与待弄清、补漏、修正场内
   写歪的行，顺带记下有原话作证的一起做的事与帮过忙（见 ``settle_social``）。

校验全部是代码：逐字引文（原话必须是所引那一行文本的逐字子串且不超过上限）、所属游戏
（必须是本场玩过的）、对谁（对具体观众时那一行必须回应了真实观众的弹幕；对游戏玩家时要按
台词记下的回应对象、或游戏公屏上点名与紧接着回话对上那位玩家，见 ``settle_players``）、不重复（与
已有承诺同一件事、或句子里已经提到某条承诺，都不新建）、只改未了结的承诺（运营者已判
误记或已了结的不受她的话影响）。校验没通过的条目连同原话写进整理报告，由运营者判断
要不要在 WebUI 手建。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Union,
)

from src.modules.background import BackgroundTaskRegistry
from src.modules.context.tokens import TokenCounter
from src.modules.logging import get_logger
from src.modules.prompts import PromptManager
from src.modules.storage.models.chat import SettleSpeechLine
from src.modules.storage.models.events import GamePlaceMark
from src.modules.storage.models.game_players import GameChatLine
from src.modules.storage.models.memory import (
    ArchiveSnapshot,
    Commitment,
    CommitmentClosure,
    CueLogEntry,
    KeptSnapshotLine,
    MemoryCorrection,
    PendingArchiveLine,
    PendingCommitment,
    PendingViewerCandidate,
    SettleReport,
    SideEffectStats,
    SnapshotChange,
    SnapshotLine,
    UnregisteredItem,
)
from src.modules.storage.models.sessions import LiveSession
from src.modules.storage.repos._base import BaseRepo
from src.modules.storage.repos.memory_corrections import (
    CORRECTION_VERDICT_LABELS,
    MemoryCorrectionRepo,
)
from src.modules.storage.repos.viewers import ViewerRepo
from src.modules.types.game_save import GameSave
from src.modules.types.session_kind import SESSION_KIND_LIVE
from src.modules.types.session_state import MAX_SETTLE_ATTEMPTS
from src.agents.streamer.memory import refs
from src.agents.streamer.memory.render import memory_ref_numbers, render_commitment_number
from src.agents.streamer.memory.rolling import plan_from_ops, render_base, select_snapshot
from src.agents.streamer.memory.zones import SessionHighlightGuard
from src.agents.streamer.memory.saves import SaveTimeline
from src.agents.streamer.memory.side_effects import compute_side_effects
from src.agents.streamer.memory.settle_candidates import (
    CandidateCheck,
    PlayerCandidateCheck,
    taken_from,
    validate_claimed_missing,
    validate_player_candidates,
    validate_viewer_candidates,
)
from src.agents.streamer.memory.settle_players import PlayerChat, build_player_chat
from src.agents.streamer.memory.settle_social import SocialMaterial, build_social_material, validate_social_output
from src.agents.streamer.memory.settle_proof import (
    PROOF_GAME_EVENT_TYPES,
    UNVERIFIED_MARK,
    GameRecord,
    game_records,
    infer_proof_for_claim,
    is_done_claim,
    mark_unverified,
    proof_for,
    render_records,
)
from src.agents.streamer.memory.settle_cues import remembered_places, render_places, verified_keywords, verified_place
from src.modules.utils.time_utils import now_ms


if TYPE_CHECKING:
    from src.modules.storage.models.game_players import (
        GamePlayer,
        PendingPlayerCandidate,
        PendingPlayerInteraction,
    )
    from src.modules.storage.repos.archive import ArchiveRepo
    from src.modules.storage.repos.chat import ChatRepo
    from src.modules.storage.repos.commitments import CommitmentRepo
    from src.modules.storage.models.social_facts import NewSocialFact
    from src.modules.storage.repos.events import EventRepo
    from src.modules.storage.repos.game_players import GamePlayerRepo
    from src.modules.storage.repos.memory_cue_log import MemoryCueLogRepo
    from src.modules.storage.repos.sessions import SessionRepo
    from src.modules.storage.repos.social_facts import SocialFactRepo

__all__ = [
    "DEFAULT_SETTLE_REASONING_EFFORT",
    "MAX_ATTEMPTS",
    "MAX_TITLE_CHARS",
    "SessionSettler",
    "SettleError",
    "clip_title",
    "parse_commitment_output",
    "parse_json_object",
]

logger = get_logger("SessionSettler")

# 下播整理单独的模型档位：一场只调几次，可以单独换更强的模型而不影响直播里的话题总结
SETTLE_PROFILE = "settle"
# 下播整理默认思考强度：整理任务是按规则抽取与核对，当 model.toml 未为 settle 档位配置思考强度时
# 兜底压到 low 避免推理模型单笔狂想数万字超时；若配置了显式档位（如 none/high），优先尊重配置
DEFAULT_SETTLE_REASONING_EFFORT = "low"
# 高思考慢档位集合：单场整理并行发起多笔调用，若显式配置这些档位仅打一次中文告警提醒风险，不篡改配置
_SLOW_REASONING_EFFORTS: frozenset[str] = frozenset({"high", "max", "xhigh"})
# 构造参数哨兵：区分"调用方未传 reasoning_effort（优先读 profile 配置、为空再兜底 low）"与"显式传 None 禁用覆写"
_UNSET_REASONING_EFFORT: Any = object()

# 三份系统提示词（正文见 src/agents/streamer/prompts/）
_ARCHIVE_TEMPLATE = "memory_archive_system"
_COMMITMENT_TEMPLATE = "memory_commitment_system"
_CLOSE_TEMPLATE = "memory_commitment_close_system"
_SOCIAL_TEMPLATE = "memory_social_fact_system"

# 自动重试上限：用满后不再补跑，等运营者在 WebUI 点「重新整理」。
# 与存储层共用同一个数（WebUI 整理状态接口读它做展示与重置口径），不各写一份
MAX_ATTEMPTS = MAX_SETTLE_ATTEMPTS
# 台词预算占模型上下文窗口的比例：其余留给系统提示词、旧承诺与模型输出
_SPEECH_WINDOW_RATIO = 0.45
# 窗口查不到时的保守默认窗口（token），按它换算台词预算
_DEFAULT_CONTEXT_WINDOW = 32_768
# 裁剪台词时首尾各至少保留几行：预算再紧也留着，模型才看得到这一场的开场与收尾
_EDGE_LINES_KEPT = 3
# 每行台词的行号前缀（"#N "）按固定 token 计，避免逐行分词量前缀
_LINE_PREFIX_TOKENS = 4
# 一次调度最多整理几场（启动补跑时可能有积压）
MAX_SESSIONS_PER_RUN = 4
# 一次整理最多写几行本场新事（模型多给了就只取前几行；连同接住的行，一份快照的上限见 rolling）
MAX_ARCHIVE_LINES = 8
# 了结时说做完了、游戏记录里没核实到：承诺不了结，进整理报告的原因
_UNPROVEN_REASON = "说游戏里的事做完了，游戏记录里没核实到：没引记录，或引的记录都没做成、不是这个游戏、晚于她这句"
# 核对完成说法时读的游戏事件至多几条：取读口的上限，要的是全本场（第 58 场连同急事插曲一百二十来条），
# 少了就是长场前半段做成的事查不到
_RECORD_EVENTS_MAX = 500
# 逐字引文与标题的上限（超出的引文整条丢弃，超出的标题按词边界安全截断；48 字可容纳含长英文账号名的完整标题）
MAX_QUOTE_CHARS = 80
MAX_TITLE_CHARS = 48
# 交给「找新承诺」的旧承诺标题上限：未了结的全给，判误记、已了结的只给最近的这些条
MAX_VOID_TITLES = 40
MAX_CLOSED_TITLES = 40
# 她能做的事里，不需要额外能力就能做的几件（游戏 Agent 名单由外面传进来）
_BASE_ABILITIES = ("聊天", "讲故事", "陪观众说话")

# 说话人代号前缀；本场内按首次出现顺序编号，同一观众整场用同一个代号
_VIEWER_CODE_PREFIX = "观众"

# 后台任务面板里场次的星期叫法（strftime 的 %a 是英文短名，直接用中文）
_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# 取料步骤清单：面板进度文案按这个顺序报"取料 k/N：步骤名"，慢步告警也按它点名
_MATERIAL_STEPS: Tuple[str, ...] = (
    "读游戏玩家与游戏公屏",
    "读游戏存档段",
    "读游戏事件",
    "读未了结与误记承诺",
    "读已了结承诺",
    "读上一份档案快照",
    "读人批准的观众定下的事行",
    "读本场地点动静",
    "读本场游戏记录",
    "读游戏社交事实",
)
# 单步取料超过这个毫秒数就记一条告警：这一步可能卡住（表锁、大表扫描、远端存储慢），
# 面板文案只能报"正在做第几步"，步骤名与已等待时长由日志给出
_SLOW_MATERIAL_STEP_MS = 60_000
# 模型整理阶段刷新面板进度文案的间隔（秒）：文案只报已过秒数、已输出字数与最近一次输出的时刻，
# 不报百分比——模型不给进度，报百分比就是编的
_LIVENESS_REFRESH_INTERVAL_S = 2.0
# 浮层实时输出预览带的文字尾巴长度（字符）：最近输出过长的正文只留末端，预览滚动刷新
_OUTPUT_TAIL_CHARS = 80

T = TypeVar("T")


def _session_title(session: LiveSession) -> str:
    """后台任务面板里一场整理的标题：开播时刻的人话形态（如 2026-11-06 周五 22:22）。"""
    started = datetime.fromtimestamp(int(session.started_at_ms) / 1000)
    return f"整理场次：{started.strftime('%Y-%m-%d')} {_WEEKDAY_NAMES[started.weekday()]} {started.strftime('%H:%M')}"


def _task_id(live_session_id: int) -> str:
    """一场整理在后台任务登记处的任务号（如 settle-58）。"""
    return f"settle-{int(live_session_id)}"


class SettleError(Exception):
    """这一场整理不下去（模型调用失败、输出读不懂、取料失败）。"""


@dataclass(frozen=True)
class SettleMaterial:
    """一次整理要交给模型的三份原料，全部来自库表。"""

    live_session_id: int
    speech_text: str
    lines_by_number: Dict[int, SettleSpeechLine]
    speech_note: Optional[str]
    games: List[str]
    games_text: str
    # 启用了的游戏 Agent：承诺的 game 也可以是它们（短场次可能一条游戏事件都没记下）
    game_agents: List[str]
    # 各游戏这一场先后待过的存档：档案与承诺挂了游戏时，按台词时刻认是在哪个存档里说的
    saves: SaveTimeline
    abilities_text: str
    open_commitments: List[Commitment]
    void_titles: List[Tuple[int, str]]
    open_text: str
    void_text: str
    # 上一份快照（滚动基底）与给模型看的旧行清单；没有上一份时为 None 与空串
    previous: Optional[ArchiveSnapshot] = None
    previous_text: str = ""
    # 本场开播时刻：本场新写或再提起的行，"最近一次提起"记这个时刻
    started_at_ms: int = 0
    # 本场的地点动静与记住的地点：档案行的地点只能从这里挑，按地名或说话时在不在跟前核对
    place_marks: List[GamePlaceMark] = field(default_factory=list)
    places: List[str] = field(default_factory=list)
    # 本场的游戏玩家：代号、她在游戏公屏打的字、每一句能对上谁（对玩家的承诺按它核对）
    players: PlayerChat = field(default_factory=PlayerChat)
    # 重新整理这一场时留下的观众定下的事行（人批准的观众候选）：模型看不到、动不了，代码接着带进快照
    carried: List[SnapshotLine] = field(default_factory=list)
    # 已了结的旧承诺标题：找"她说欠着、账上却找不到的"时一并比对
    closed_titles: List[Tuple[int, str]] = field(default_factory=list)
    closed_text: str = ""
    # 本场游戏记录（交付了的委派、做成了的里程碑与上报，编了号）：档案写"做成了什么"、了结说"做完了"
    # 都要引一条，代码按它核对；没有任何记录时无从核对，不拦
    game_records: List[GameRecord] = field(default_factory=list)
    records_text: str = ""
    # 第四次调用（更新游戏社交事实）的紧凑原料；没接仓储或没有可据以更新的原料时为空
    social: SocialMaterial = field(default_factory=SocialMaterial)
    # 本场已播出台词里经 use_memory 点名引用过的承诺编号：整理落库时推进最近提起场次
    mentioned_ref_ids: Set[int] = field(default_factory=set)
    # 本场未撤回的场内记忆更正及给档案整理模型看的文本
    corrections: List[MemoryCorrection] = field(default_factory=list)
    corrections_text: str = ""
    # 已知观众昵称（小写，排除本场游戏玩家名且至少 3 字符）：防止模型把念观众昵称误写成给动物/物件起名进标题
    viewer_names_guard: Set[str] = field(default_factory=set)
    # 本场被她回应过的非模拟老观众主键集合：仅这些观众的回复行标"回复老观众N"并允许产出老观众近况候选
    familiar_viewer_ids: Set[int] = field(default_factory=set)


@dataclass(frozen=True)
class SettleOutcome:
    """一场整理的结果：要写进去的行、没能登记的条目。"""

    archive_lines: List[PendingArchiveLine] = field(default_factory=list)
    snapshot_kept: List[KeptSnapshotLine] = field(default_factory=list)
    snapshot_changes: List[SnapshotChange] = field(default_factory=list)
    commitments: List[PendingCommitment] = field(default_factory=list)
    closures: List[CommitmentClosure] = field(default_factory=list)
    unregistered: List[UnregisteredItem] = field(default_factory=list)
    # 行号引错但引文逐字对、经全场检索兜底救回的条目留痕（给整理报告，兼作行号系统性错位的绊线）
    quote_rescues: List[str] = field(default_factory=list)
    input_note: Optional[str] = None
    # 观众候选（人批准才进记忆）与因个人信息丢掉的条数（含玩家自述）
    viewer_candidates: List[PendingViewerCandidate] = field(default_factory=list)
    candidates_personal_dropped: int = 0
    # 玩家自述（人批准才进那位玩家的玩家线索）
    player_candidates: List["PendingPlayerCandidate"] = field(default_factory=list)
    # 第四次调用核过的社交事实与互动（一起做的事、帮过忙）
    social_facts: List["NewSocialFact"] = field(default_factory=list)
    player_interactions: List["PendingPlayerInteraction"] = field(default_factory=list)
    # 本场被点名引用或被模型认出重申的未了结承诺编号：落库推进最近提起场次
    mentioned_commitment_ids: List[int] = field(default_factory=list)
    # 场内更正的整理结果映射（更正主键 → applied / unhandled）
    correction_dispositions: Dict[int, str] = field(default_factory=dict)


class ProgressReporter(Protocol):
    """整理进度上报口（后台任务面板用）：text 必带；模型调用期间另带输出信号。

    output_chars / output_tail 只由模型调用的刷新协程填（流式正文字数与文字尾巴），
    其余上报点走默认值，把上一次调用留下的尾巴清掉。
    """

    async def __call__(self, text: str, *, output_chars: int = 0, output_tail: str = "") -> None: ...


@dataclass
class _LivenessState:
    """一次模型调用期间的活性记录：最近一次收到输出增量的时刻（毫秒；0 表示还没收到）。

    reasoning_chars / content_chars 分别累计思考与正文的流式增量字数，content_tail 滚动
    保留正文末端若干字符——字数与尾巴是模型不给总量时仅有的真实进度信号。
    """

    last_activity_ms: int = 0
    reasoning_chars: int = 0
    content_chars: int = 0
    content_tail: str = ""


@dataclass
class _ParallelLivenessState:
    """并发模型调用期间的聚合活性状态：记录整体完成数、仍在跑的步骤名与汇总吐字活性。"""

    total_calls: int
    done_calls: int = 0
    active_labels: List[str] = field(default_factory=list)
    liveness: _LivenessState = field(default_factory=_LivenessState)


def _format_parallel_headline(active_labels: Sequence[str], done_calls: int, total_calls: int) -> str:
    """生成并发整理阶段的顶部进度文案：反映当前仍在跑的步骤与整体已完成笔数。"""
    if not active_labels:
        return f"模型整理已完成（{done_calls}/{total_calls}）"
    lead = active_labels[0]
    if total_calls > 1:
        return f"{lead}等 {total_calls} 笔并行中（已完成 {done_calls}/{total_calls}）"
    return f"{lead}（已完成 {done_calls}/{total_calls}）"


def _supports_kwarg(fn: Any, kwarg_name: str) -> bool:
    """探测目标可调用对象是否接受指定关键字参数（含 ``**kwargs``），避免给窄签名测试替身传参报错。"""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in signature.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or (
            param.name == kwarg_name
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            return True
    return False


def parse_json_object(text: str) -> Dict[str, Any]:
    """从模型输出里取出 JSON 对象；取不出抛 SettleError。

    只按第一个左花括号到最后一个右花括号截取：模型常见地加一句开场白、或者把 JSON
    包在代码块里，这两种都能救回来；截出来的不是合法对象就算这一场输出读不懂。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise SettleError("模型返回空内容")
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise SettleError("模型输出里没有 JSON 对象")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise SettleError(f"模型输出的 JSON 读不懂：{exc}") from exc
    if not isinstance(data, dict):
        raise SettleError("模型输出的不是 JSON 对象")
    return data


# 承诺那次输出里排在最后的玩家自述字段：输出被截断时多半断在这一段
_PLAYER_CANDIDATES_KEY = '"player_candidates"'


def parse_commitment_output(text: str) -> Tuple[Dict[str, Any], bool]:
    """承诺那次的输出：整段读不懂、而去掉最后的 ``player_candidates`` 后读得懂时，只丢自述、用前面的。

    玩家自述排在输出最后，输出到长度上限被截断时多半断在这一段；它是附带的，不该让承诺与"她说欠着"
    跟着整场重来、下次再白调一遍模型。断在自述之前的照旧算整场输出读不懂。
    返回（解析出的对象, 自述是否因截断被丢掉）。
    """
    try:
        return parse_json_object(text), False
    except SettleError as exc:
        cleaned = (text or "").strip()
        start = cleaned.find("{")
        cut = cleaned.find(_PLAYER_CANDIDATES_KEY)
        if start < 0 or cut <= start:
            raise
        head = cleaned[start:cut].rstrip().rstrip(",")
        try:
            data = json.loads(f"{head}}}")
        except json.JSONDecodeError:
            raise exc from None
        if not isinstance(data, dict):
            raise exc from None
        return data, True


def _render_commitment_corrections(corrections: Sequence[MemoryCorrection]) -> str:
    """将本场针对承诺的场内更正与进展渲染为紧凑参考段，供下播「了结旧承诺」核对进展与已结案状态。"""
    lines: List[str] = []
    for item in corrections:
        if item.target_kind != "commitment" or item.commitment_id is None:
            continue
        quote_part = f"（依据「{item.evidence_quote}」）" if item.evidence_quote else ""
        if item.verdict == "progress":
            lines.append(f"- 约#{item.commitment_id} [本场进展·仍未了结] {item.summary}{quote_part}")
        else:
            label = CORRECTION_VERDICT_LABELS.get(item.verdict, item.verdict)
            lines.append(f"- 约#{item.commitment_id} [场内已结案·{label}] {item.summary}{quote_part}")
    if not lines:
        return ""
    return (
        "【本场承诺场内更正与进展（供核对：标「本场进展」的仍未了结；标「场内已结案」的已当场处理无需重复了结）】\n"
        + "\n".join(lines)
    )


def close_user_prompt(material: SettleMaterial) -> str:
    """了结那次调用的用户提示词：账上还没了结的承诺 + 本场承诺进展/结案记录 + 本场台词 + 一句问法。

    问法列全四种了结（做完了、不做了、坦白做不到、换个方式兑现），与了结系统提示词的口径一致：
    只问"做完或不做了"的话，她当众说"那个我真弄不来"之后这条承诺了结不了，会一直留在记忆摘要里，
    她要么反复道歉，要么硬说做完了。离线评测按同一个函数拼提示词，量的就是生产实际发出去的文字。
    """
    commitment_notes = _render_commitment_corrections(material.corrections)
    return (
        f"【还没了结的承诺】\n{material.open_text}\n\n"
        + (f"{commitment_notes}\n\n" if commitment_notes else "")
        + f"【本场她说的话】\n{material.speech_text}\n\n"
        + (f"{material.records_text}\n\n" if material.records_text else "")
        + "请判断这些承诺里有哪些在这一场被她当众交代了结果：做完了、不做了、坦白做不到，或者换了个方式兑现。"
    )


@dataclass(frozen=True)
class _ExtractStep:
    """一笔模型调用的步骤描述：``SettleState._extract`` 按这张表逐笔执行。

    每笔跑同一条流水线——拼提示词 → 算断点指纹 → 查断点 → 调模型 → 解析 → 存断点；
    各笔的差异全部由字段承载（提示词来源、调模型的入口、输出解析、断点容器类型）。
    断点键与提示词指纹会持久化（续跑状态），改字段等于换断点，不可随意改动。
    """

    key: str
    template: str
    label: str
    build_prompt: Callable[[SettleMaterial], str]
    container: type
    call: Callable[[Any, str, Any], Awaitable[Any]]
    ordinal: Optional[int] = None
    parse: Optional[Callable[[Any, SettleMaterial], Any]] = None
    #: 本场没有对应原料时跳过这笔（未了结承诺 / 游戏社交原料）
    runs: Callable[[SettleMaterial], bool] = lambda material: True
    #: 调用后必存断点（了结那笔）；缺省 False 表示只在断点缺失时补存
    save_always: bool = False
    #: 断点缺失时不立即存，改由 ``after`` 在校验通过后存（档案、社交那两笔：
    #: 校验不过的输出不能留成断点，否则续跑会卡在同一份坏输出上）
    defer_save: bool = False
    #: 这笔拿到数据后立刻做的收尾（校验输出、按结果落断点）；断点命中时同样要跑
    after: Optional[Callable[[Any, SettleMaterial, Any, str, bool], Awaitable[Any]]] = None


def _archive_prompt_of(material: SettleMaterial) -> str:
    return (
        f"【上一份档案】\n{material.previous_text or '没有'}\n\n"
        + (f"{material.corrections_text}\n\n" if material.corrections_text else "")
        + f"【现行承诺台账】\n{material.open_text or '没有'}\n\n"
        + f"【本场她说的话】\n{material.speech_text}\n\n"
        + f"{material.games_text or '【本场没有玩游戏】'}\n\n"
        + (f"{material.records_text}\n\n" if material.records_text else "")
        + f"{render_places(material.places)}\n\n"
        "请写出这一场的档案。"
    )


def _commitment_prompt_of(material: SettleMaterial) -> str:
    return (
        f"【她能做的事】\n{material.abilities_text}\n\n"
        f"{material.games_text or '【本场没有玩游戏】'}\n\n"
        f"【还没了结的承诺】\n{material.open_text or '没有'}\n\n"
        f"【已了结的承诺】\n{material.closed_text or '没有'}\n\n"
        f"【已判误记的承诺（这些话不是承诺）】\n{material.void_text or '没有'}\n\n"
        f"【本场她说的话】\n{material.speech_text}\n\n"
        + (f"{material.players.text}\n\n" if material.players.text else "")
        + "请找出这一场她新答应的、还没兑现的事。"
    )


def _social_prompt_of(material: SettleMaterial) -> str:
    return (
        f"{material.social.text}\n\n"
        "场内已登记的条目只做应答与了结，不新建：同一件事已经有一行时，变了就取代那一行。\n"
        "请更新这个游戏环境的社交事实。"
    )


def _ask_archive(owner: Any, prompt: str, on_delta: Any) -> Awaitable[Any]:
    return owner._ask(template=_ARCHIVE_TEMPLATE, prompt=prompt, on_delta=on_delta)


def _ask_commitment_text(owner: Any, prompt: str, on_delta: Any) -> Awaitable[Any]:
    return owner._ask_text(template=_COMMITMENT_TEMPLATE, prompt=prompt, on_delta=on_delta)


def _ask_closure_list(owner: Any, prompt: str, on_delta: Any) -> Awaitable[Any]:
    return owner._ask_for_list(template=_CLOSE_TEMPLATE, prompt=prompt, key="closed", on_delta=on_delta)


def _ask_social(owner: Any, prompt: str, on_delta: Any) -> Awaitable[Any]:
    return owner._ask(template=_SOCIAL_TEMPLATE, prompt=prompt, on_delta=on_delta)


def _parse_commitment_step(raw: Any, material: SettleMaterial) -> Dict[str, Any]:
    """找承诺那笔的输出解析：顺带报告自述段被截断丢掉的情况。"""
    data, candidates_cut = parse_commitment_output(raw)
    if candidates_cut:
        logger.warning(f"场次 {material.live_session_id}：找承诺那次的输出断在玩家自述那段，本场不出自述候选")
    return data


async def _after_archive_step(
    owner: Any, material: SettleMaterial, data: Any, fingerprint: str, cache_missing: bool
) -> Tuple[Any, List[Any], List[Any]]:
    """档案那笔的收尾：校验输出结构，过了才落断点（坏输出留成断点会卡住续跑）。

    返回（挑行计划, 新档案行, 未登记清单, 引文兜底留痕）给 ``_extract`` 后续步骤用。
    """
    archive_rows = data.get("archive")
    if archive_rows is None:
        archive_rows = []
    if not isinstance(archive_rows, list):
        raise SettleError("模型输出的 archive 不是列表")
    quote_rescues: List[str] = []
    # 旧行只挑不改写：没列出的保留，去掉要本场证据，替换出的新行过同一个校验器
    try:
        plan = plan_from_ops(
            data.get("previous"),
            material.previous.lines if material.previous is not None else [],
            session_started_at_ms=material.started_at_ms,
            line_of=lambda raw: owner._line_of(raw, material),
            validate_new=lambda raw: owner._validate_archive([raw], material, rescue_notes=quote_rescues),
            correction_of=lambda raw: owner._correction_evidence_of(raw, material),
        )
    except ValueError as exc:
        raise SettleError(str(exc)) from exc
    new_lines, archive_misses = owner._validate_archive(archive_rows, material, rescue_notes=quote_rescues)
    if cache_missing:
        await owner._save_checkpoint_json(material.live_session_id, "archive", fingerprint, data)
    return (plan, new_lines, archive_misses, quote_rescues)


async def _after_social_step(
    owner: Any, material: SettleMaterial, data: Any, fingerprint: str, cache_missing: bool
) -> Any:
    """社交事实那笔的收尾：校验模型输出；校验过了才落断点。返回核对结果。"""
    social_check = validate_social_output(data, material.social, live_session_id=material.live_session_id)
    if cache_missing:
        await owner._save_checkpoint_json(material.live_session_id, "social", fingerprint, data)
    return social_check


_EXTRACT_STEPS: Tuple[_ExtractStep, ...] = (
    _ExtractStep(
        key="archive",
        template=_ARCHIVE_TEMPLATE,
        label="整理本场档案",
        build_prompt=_archive_prompt_of,
        container=dict,
        call=_ask_archive,
        ordinal=1,
        defer_save=True,
        after=_after_archive_step,
    ),
    _ExtractStep(
        key="commitment",
        template=_COMMITMENT_TEMPLATE,
        label="找新承诺",
        build_prompt=_commitment_prompt_of,
        container=dict,
        call=_ask_commitment_text,
        ordinal=2,
        parse=_parse_commitment_step,
    ),
    _ExtractStep(
        key="closure",
        template=_CLOSE_TEMPLATE,
        label="了结旧承诺",
        build_prompt=close_user_prompt,
        container=list,
        call=_ask_closure_list,
        ordinal=3,
        runs=lambda material: bool(material.open_commitments),
        save_always=True,
    ),
    _ExtractStep(
        key="social",
        template=_SOCIAL_TEMPLATE,
        label="更新游戏社交事实",
        build_prompt=_social_prompt_of,
        container=dict,
        call=_ask_social,
        runs=lambda material: not material.social.empty,
        defer_save=True,
        after=_after_social_step,
    ),
)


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


# "对谁"字段的已知取值：对具体观众 / 对全体观众。提示词只要求这两个值，
# 其余取值（含缺失、空串）一律不登记——认不出是谁就不能写进承诺表
_TARGET_PERSON = frozenset({"person", "viewer", "观众"})
_TARGET_EVERYONE = frozenset({"everyone", "all", "全体", "所有人", "大家"})
_TARGET_PLAYER = frozenset({"player", "玩家"})


def _select_speech_lines(*, costs: Sequence[int], key_flags: Sequence[bool], budget: int) -> List[int]:
    """按 token 预算选出要喂给模型的台词行下标（保留首尾与关键行，中间整段省略）。

    优先级：关键行（回应了观众的弹幕、点名引用了记忆）→ 首尾各 _EDGE_LINES_KEPT 行
    （预算再紧也留，模型至少看得到开场与收尾）→ 余量先给最近的台词，再给最早的。
    返回升序下标；调用方按保留顺序重新编号，台词行本身仍指向原行。
    """
    total = sum(costs)
    indices = list(range(len(costs)))
    if total <= budget:
        return indices
    keep: Set[int] = set()
    remaining = max(0, int(budget))
    for index in reversed(indices):
        if key_flags[index] and costs[index] <= remaining:
            keep.add(index)
            remaining -= costs[index]
    for index in [*indices[:_EDGE_LINES_KEPT], *indices[-_EDGE_LINES_KEPT:]]:
        if index not in keep:
            keep.add(index)
            remaining -= costs[index]
    for index in reversed(indices):
        if remaining <= 0:
            break
        if index in keep or costs[index] > remaining:
            continue
        keep.add(index)
        remaining -= costs[index]
    for index in indices:
        if remaining <= 0:
            break
        if index in keep or costs[index] > remaining:
            continue
        keep.add(index)
        remaining -= costs[index]
    return sorted(keep)


def _clock_text(timestamp_ms: int) -> str:
    """毫秒时刻 → 本场内的 HH:MM（原料里只需要相对先后）。"""
    return datetime.fromtimestamp(max(0, int(timestamp_ms)) / 1000).strftime("%H:%M")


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


def _place_of(row: Commitment) -> str:
    """旧承诺挂在哪：给模型看的后缀（"；挂在 minecraft 的存档「生存一档」"），没挂游戏为空串。

    同一句"把桥修完"在不同存档里是两件事；标出存档，模型判"又说了一遍"和"做完了"时才分得清。
    """
    if not row.game:
        return ""
    save = GameSave(id=row.save_id, name=row.save_name)
    return f"；挂在 {row.game} 的存档「{save.label}」" if save.known else f"；挂在 {row.game}"


def _seen_line_ids(material: SettleMaterial) -> List[int]:
    """整理读原料时看到的旧档案行：上一份快照的各行，加这一场接着带的观众定下的事行。"""
    previous = material.previous.lines if material.previous is not None else []
    return sorted({int(item.line.id) for item in (*previous, *material.carried)})


def _reply_player_of(line: SettleSpeechLine) -> Optional[int]:
    """这一行台词在回应的玩家；它在回一条弹幕时不算（对象是那位观众）。

    台词落库时已经不再给回弹幕的行记回应玩家；升级前落库的行可能两样都记了，这里再挡一次，
    答应观众的事不会因为那一窗恰好只有一位玩家开口就记到玩家头上。
    """
    if line.reply_player_id is None or line.reply_chat_id is not None:
        return None
    return int(line.reply_player_id)


def _player_target(
    raw: Mapping[str, Any],
    line: Optional[SettleSpeechLine],
    chat: Optional["GameChatLine"],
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


def _list_field(data: Mapping[str, Any], key: str) -> List[Any]:
    """模型输出里取一个列表字段：缺失当空列表，不是列表按输出读不懂处理。"""
    rows = data.get(key)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise SettleError(f"模型输出的 {key} 不是列表")
    return rows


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


class SessionSettler:
    """下播整理的执行者：取料 → 三次调用 → 代码校验 → 一个事务写入。"""

    def __init__(
        self,
        *,
        sessions_repo: "SessionRepo",
        chat_repo: "ChatRepo",
        commitments_repo: "CommitmentRepo",
        llm_service: Any,
        prompt_manager: PromptManager,
        event_repo: Optional["EventRepo"] = None,
        archive_repo: Optional["ArchiveRepo"] = None,
        game_names_provider: Optional[Callable[[], Sequence[str]]] = None,
        min_session_ms: int = 0,
        task_registry: Optional[BackgroundTaskRegistry] = None,
        clock: Callable[[], int] = now_ms,
        game_player_repo: Optional["GamePlayerRepo"] = None,
        cue_log_repo: Optional["MemoryCueLogRepo"] = None,
        social_fact_repo: Optional["SocialFactRepo"] = None,
        correction_repo: Optional[MemoryCorrectionRepo] = None,
        viewer_repo: Optional[ViewerRepo] = None,
        reasoning_effort: Any = _UNSET_REASONING_EFFORT,
    ) -> None:
        """仓储、模型与提示词由主播 Agent 构造时注入。

        event_repo 缺失时原料少游戏这一类，整理照常跑；archive_repo 缺失时没有上一份快照
        可接，本场快照只有本场的事；game_names_provider 返回当前对主播可见的游戏 Agent 名，
        用来写「她能做的事」；min_session_ms 与记忆摘要的"上一场"时长下限同一个值，滚动之前
        的旧场次现拼基底时用来数"时长够的场次"。game_player_repo 缺失时原料里没有游戏玩家与游戏公屏，
        对玩家的承诺一条也认不出（模型写了也进未登记）。cue_log_repo 缺失时唠叨指标只按台词
        点名算，记忆线索那几项为空；social_fact_repo 缺失时不跑第四次调用（不更新游戏社交事实）；task_registry 是后台任务登记处（缺省 None
        时整理不登记，前端面板看不到这次整理，其余行为一致）；reasoning_effort 未传时优先尊重
        settle 档位配置（若档位留空再兜底 low 避免推理失控），显式传 None 或空串时不下发覆盖参数。
        """
        self._sessions = sessions_repo
        self._chat = chat_repo
        self._commitments = commitments_repo
        self._events = event_repo
        self._archive = archive_repo
        self._llm = llm_service
        self._prompt_manager = prompt_manager
        self._game_names_provider = game_names_provider
        self._players = game_player_repo
        self._cue_log = cue_log_repo
        self._social_facts = social_fact_repo
        conn_mgr = sessions_repo.connection_manager if isinstance(sessions_repo, BaseRepo) else None
        self._corrections: Optional[MemoryCorrectionRepo] = correction_repo or (
            MemoryCorrectionRepo(conn_mgr) if conn_mgr is not None else None
        )
        self._viewers: Optional[ViewerRepo] = viewer_repo or (ViewerRepo(conn_mgr) if conn_mgr is not None else None)
        self._min_session_ms = max(0, int(min_session_ms))
        self._task_registry = task_registry
        self._clock = clock
        self._reasoning_effort_explicit: bool = reasoning_effort is not _UNSET_REASONING_EFFORT
        if not self._reasoning_effort_explicit:
            self._reasoning_effort: Optional[str] = DEFAULT_SETTLE_REASONING_EFFORT
        else:
            self._reasoning_effort = (
                reasoning_effort.strip() if isinstance(reasoning_effort, str) and reasoning_effort.strip() else None
            )
        # 并发模型步骤返回后经此锁串行写断点，避免 SQLite 并发写库锁冲突
        self._checkpoint_lock: asyncio.Lock = asyncio.Lock()
        # 场次主键 → 在途整理任务：同一场的并发触发共享这个任务，只付一次模型调用
        self._inflight: Dict[int, asyncio.Task[bool]] = {}
        # 单次整理高思考强度告警去重开关：并行多笔调用最多告警一次，避免刷屏
        self._slow_reasoning_warned: bool = False

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------

    async def settle_pending(self) -> int:
        """整理待整理的场次（最多几场），返回成功的场数；单场失败只记录不抛出。"""
        try:
            pending = await self._sessions.list_sessions_pending_settle(
                limit=MAX_SESSIONS_PER_RUN, max_attempts=MAX_ATTEMPTS
            )
        except Exception as exc:  # noqa: BLE001 - 取待办失败不能挡住调用方（下播回调 / 启动）
            logger.warning(f"查询待整理的场次失败，本次不整理: {exc}", exc=exc)
            return 0
        settled = 0
        for session in pending:
            if await self.settle_session(int(session.id)):
                settled += 1
        try:
            # 待审的观众候选只按时间过期：列出后 14 天没人审就删
            expired = await self._sessions.expire_viewer_candidates(now_ms_value=int(self._clock()))
            if expired:
                logger.info(f"删掉 {expired} 条过期没人审的观众候选")
        except Exception as exc:  # noqa: BLE001 - 过期清理失败不挡整理，下次调度再删
            logger.warning(f"清理过期观众候选失败: {exc}", exc=exc)
        if self._players is not None:
            try:
                # 玩家自述同一个期限：列出后 14 天没人审就删
                expired = await self._players.expire_player_candidates(now_ms_value=int(self._clock()))
                if expired:
                    logger.info(f"删掉 {expired} 条过期没人审的玩家自述")
            except Exception as exc:  # noqa: BLE001 - 过期清理失败不挡整理，下次调度再删
                logger.warning(f"清理过期玩家自述失败: {exc}", exc=exc)
        if pending:
            logger.info(f"下播整理：待整理 {len(pending)} 场，成功 {settled} 场")
        return settled

    async def settle_session(
        self,
        live_session_id: int,
        *,
        on_complete: Optional[Callable[[bool], None]] = None,
    ) -> bool:
        """整理一场：同一场的并发调用共享同一个在途任务，只付一次模型调用。

        下播后台整理、开播补整理与隐私清理前的等待可能同时指向同一场：第一个调用创建
        任务，其余调用等它结束，拿同一个结果。成功返回 True；失败或跳过返回 False，
        内部异常转成 False 并记日志，不向调用方抛。可选 ``on_complete`` 在底层整理任务
        结束时收到最终落库成败（即使当前调用方的外层超时先行取消了等待也会如实回调）。
        """
        session_id = int(live_session_id)
        current = asyncio.current_task()
        task = self._inflight.get(session_id)
        if task is not None and not task.done() and task is not current:
            self._attach_completion_callback(task, on_complete, session_id)
            return await asyncio.shield(task)
        if task is not None and task.done():
            self._inflight.pop(session_id, None)
        task = asyncio.create_task(self._settle_session_guarded(session_id), name=f"settle-session-{session_id}")
        self._inflight[session_id] = task

        def _forget(done: asyncio.Task[bool]) -> None:
            # 调用方超时取消只取消它自己的 await（shield 住任务）；任务本身跑完后在这里
            # 从在途表摘除，避免等待方把“还在跑”误判成“没在跑”又起一份
            if self._inflight.get(session_id) is done:
                self._inflight.pop(session_id, None)

        task.add_done_callback(_forget)
        self._attach_completion_callback(task, on_complete, session_id)
        return await asyncio.shield(task)

    @staticmethod
    def _attach_completion_callback(
        task: asyncio.Task[bool],
        callback: Optional[Callable[[bool], None]],
        session_id: int,
    ) -> None:
        """在受 shield 保护的整理任务上挂载完成通知，确保外层等待超时后仍能感知落库完成。"""
        if callback is None:
            return

        def _notify(done: asyncio.Task[bool]) -> None:
            ok = not done.cancelled() and done.exception() is None and bool(done.result())
            try:
                callback(ok)
            except Exception as exc:  # noqa: BLE001 - 完成回调异常不污染已落库的整理结果
                logger.warning(f"场次 {session_id} 的整理完成回调执行出错: {exc}", exc=exc)

        task.add_done_callback(_notify)

    def inflight_session_ids(self) -> List[int]:
        """当前正在跑下播整理的场次号（供停机与切片服务感知整理尚未结束）。"""
        return sorted(sid for sid, task in self._inflight.items() if not task.done())

    async def cancel_inflight(self) -> List[int]:
        """停机收口：取消全部在途整理任务并等它们退出，返回被取消的场次号。

        ``settle_session`` 的等待方经 ``asyncio.shield`` 等在途任务：取消外层任务只取消
        了等待本身，shield 住的底层任务会带着模型调用与落库继续跑。停机序列随后就要
        关库，必须在关库前显式取消并等它们退出，否则整理会在停机后继续碰已关闭的库。
        没做完的整理照常由断点续跑兜底（见停机路径的收口日志）。
        """
        pairs = list(self._inflight.items())
        self._inflight.clear()
        cancelled: List[int] = []
        for session_id, task in pairs:
            if task.cancel():
                cancelled.append(session_id)
        if pairs:
            await asyncio.gather(*(task for _, task in pairs), return_exceptions=True)
        return cancelled

    async def wait_settled(self, live_session_id: int) -> bool:
        """等某场正在进行的整理结束（成功或失败都算）；没有在途整理时立即返回 False。

        只等已经开始的整理，不会等将来才排进来的调度。调用方若要「等这一场整理完」，
        直接 await settle_session(live_session_id) 更稳：它会创建或加入该场任务。
        """
        task = self._inflight.get(int(live_session_id))
        if task is None or task.done():
            return False
        await asyncio.shield(task)
        return True

    async def _settle_session_guarded(self, live_session_id: int) -> bool:
        """在途任务的统一异常边界：意外异常记日志并按失败返回，等待方不被炸。"""
        try:
            return await self._settle_session_once(live_session_id)
        except Exception as exc:  # noqa: BLE001 - 整理失败只影响这一场，不能炸穿调度与等待方
            logger.warning(f"场次 {live_session_id} 整理异常: {exc}", exc=exc)
            if self._task_registry is not None:
                # 登记中的任务按失败注销；没登记过（前置检查就炸了）登记处会按未知号忽略
                await self._task_registry.finish(
                    _task_id(live_session_id), success=False, failure_reason=f"整理异常：{exc}"
                )
            return False

    async def _settle_session_once(self, live_session_id: int) -> bool:
        """整理一场：成功返回 True；失败或跳过时把原因写进整理报告并返回 False。"""
        session = await self._sessions.get_live_session(live_session_id=int(live_session_id))
        if session is None:
            logger.debug(f"场次 {live_session_id} 不存在，跳过整理")
            return False
        if session.kind != SESSION_KIND_LIVE:
            logger.debug(f"场次 {live_session_id} 不是正式场（{session.kind}），不整理")
            return False
        if session.ended_at_ms is None:
            logger.debug(f"场次 {live_session_id} 还没结束，不整理")
            return False
        if session.settled_at_ms is not None:
            # 已整理过的场次不再白跑两次模型调用；运营者要重跑先经 WebUI 重新整理（清进度）
            logger.debug(f"场次 {live_session_id} 已整理过，跳过重复整理")
            return False

        if self._task_registry is not None:
            # 前置检查全过、确定要跑模型了才登记：后台任务面板从此看得见这场整理
            await self._task_registry.begin(_task_id(live_session_id), _session_title(session))

        try:
            speech = await self._chat.list_session_speech_for_settle(live_session_id=int(live_session_id))
        except Exception as exc:  # noqa: BLE001 - 取料失败按整理失败记账
            await self._record_failure(session, f"取本场台词失败：{exc}")
            return False
        delivered = [line for line in speech if line.dropped_at_ms is None]
        if not delivered:
            return await self._mark_done(session, note="本场没有播出台词，不用整理")

        registry = self._task_registry
        current_task_id = _task_id(live_session_id)

        async def report_progress(text: str, *, output_chars: int = 0, output_tail: str = "") -> None:
            if registry is not None:
                await registry.update(current_task_id, text, output_chars=output_chars, output_tail=output_tail)

        try:
            await report_progress("取料中")
            material = await self._collect_material(session, delivered, progress=report_progress)
            outcome = await self._extract(material, progress=report_progress)
        except SettleError as exc:
            await self._record_failure(session, str(exc))
            return False
        except Exception as exc:  # noqa: BLE001 - 取料或模型调用的意外异常同样按失败记账
            logger.warning(f"场次 {live_session_id} 整理异常: {exc}", exc=exc)
            await self._record_failure(session, f"整理异常：{exc}")
            return False

        listed: Dict[str, int] = {}
        for candidate in outcome.viewer_candidates:
            listed[candidate.kind] = listed.get(candidate.kind, 0) + 1
        if outcome.player_candidates:
            listed["player_self"] = len(outcome.player_candidates)
        report = SettleReport(
            unregistered=outcome.unregistered,
            quote_rescues=outcome.quote_rescues,
            input_note=outcome.input_note,
            snapshot_changes=outcome.snapshot_changes,
            candidates_listed=listed,
            candidates_personal_dropped=outcome.candidates_personal_dropped,
            # 本场写进档案、标了"游戏记录里没核实到"的完成说法几条：人审时一眼看得见
            unverified_claims=sum(1 for line in outcome.archive_lines if line.text.endswith(UNVERIFIED_MARK)),
            # 唠叨指标和本场整理一起写：同一件旧事提了几次、没人问时主动提几次、推的卡用上几张
            side_effects=await self._side_effects(session, delivered, settled_at_ms=int(self._clock())),
        )
        has_report = bool(
            outcome.unregistered
            or outcome.quote_rescues
            or outcome.input_note
            or outcome.snapshot_changes
            or listed
            or outcome.candidates_personal_dropped
            or report.unverified_claims
            or report.side_effects
        )
        now = int(self._clock())
        await report_progress("写入整理结果")
        try:
            written = await self._sessions.apply_settlement(
                live_session_id=int(live_session_id),
                archive_lines=outcome.archive_lines,
                commitments=outcome.commitments,
                closures=outcome.closures,
                settled_at_ms=now,
                now_ms_value=now,
                settle_report=report.model_dump_json() if has_report else None,
                snapshot_kept=outcome.snapshot_kept,
                viewer_candidates=outcome.viewer_candidates,
                # 读原料时看到的旧行：调模型期间人批准、插进最新快照的观众定下的事行不在其中，落库时补进本场快照
                seen_line_ids=_seen_line_ids(material),
                player_candidates=outcome.player_candidates,
                social_facts=outcome.social_facts,
                player_interactions=outcome.player_interactions,
                mentioned_commitment_ids=outcome.mentioned_commitment_ids,
            )
        except Exception as exc:  # noqa: BLE001 - 写入失败按整理失败记账，事务已回滚
            logger.warning(f"场次 {live_session_id} 整理写入失败: {exc}", exc=exc)
            await self._record_failure(session, f"写入整理结果失败：{exc}")
            return False

        if not int(written.get("claimed", 0)):
            # 整理期间场次被改成彩排，或另一进程已先一步写完整理完成时刻：不算失败，也不清账
            logger.info(f"场次 {live_session_id} 的整理结果未写入（场次类型已改或已被别的整理抢先），不重复提交")
            if registry is not None:
                await registry.finish(
                    current_task_id,
                    success=False,
                    failure_reason="整理结果未写入：场次类型已改或已被别的整理抢先",
                )
            return False

        if self._corrections is not None and outcome.correction_dispositions:
            try:
                await self._corrections.mark_settled_dispositions(dispositions=outcome.correction_dispositions)
            except Exception as exc:  # noqa: BLE001 - 回填更正处置标记失败不回滚已提交的整理主干
                logger.warning(f"场次 {live_session_id} 回填场内更正处置标记失败: {exc}", exc=exc)

        logger.info(
            f"场次 {live_session_id} 整理完成：档案 {written.get('archive', 0)} 行、"
            f"新承诺 {written.get('commitments', 0)} 条、了结 {written.get('closed', 0)} 条、"
            f"未登记 {len(outcome.unregistered)} 条、观众候选 {written.get('candidates', 0)} 条、"
            f"社交事实 {written.get('social_facts', 0)} 条、互动 {written.get('interactions', 0)} 条"
        )
        if registry is not None:
            await registry.finish(current_task_id, success=True)
        return True

    async def _side_effects(
        self,
        session: LiveSession,
        delivered: List[SettleSpeechLine],
        *,
        settled_at_ms: Optional[int] = None,
    ) -> Optional[SideEffectStats]:
        """本场的唠叨指标；读记忆线索记录失败时只按台词点名算，算的时候出错就不给这一节，都不拖累整理。

        指标是附带的：档案、承诺、了结已经由模型产出，指标算错（记忆线索记录里有坏行之类）不能让这一场
        整理整个记失败、下次再白调一遍模型。
        """
        cards: List[CueLogEntry] = []
        if self._cue_log is not None:
            try:
                cards = await self._cue_log.list_session_entries(live_session_id=int(session.id))
            except Exception as exc:  # noqa: BLE001 - 指标是附带的，读不到卡照样整理
                logger.warning(f"场次 {session.id} 读记忆线索记录失败，唠叨指标不含记忆线索: {exc}", exc=exc)
        corrections_made = 0
        corrections_reverted = 0
        if self._corrections is not None:
            try:
                all_corr = await self._corrections.list_by_session(live_session_id=int(session.id))
                corrections_made = len(all_corr)
                corrections_reverted = sum(1 for item in all_corr if item.reverted_at_ms is not None)
            except Exception as exc:  # noqa: BLE001 - 指标读取失败不拖累整理
                logger.warning(f"场次 {session.id} 读记忆更正统计失败: {exc}", exc=exc)
        ended_ms = int(session.ended_at_ms or session.started_at_ms)
        duration_ms = ended_ms - int(session.started_at_ms)
        lag_ms = max(0, int(settled_at_ms) - ended_ms) if settled_at_ms is not None and session.ended_at_ms else 0
        try:
            return compute_side_effects(
                delivered,
                cards,
                duration_ms=duration_ms,
                started_at_ms=int(session.started_at_ms),
                corrections_made=corrections_made,
                corrections_reverted=corrections_reverted,
                settle_lag_ms=lag_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 指标算不出来，本场报告不含这一节，整理照常写入
            logger.warning(f"场次 {session.id} 唠叨指标没算出来，本场报告不含这一节: {exc}", exc=exc)
            return None

    async def _mark_done(self, session: LiveSession, *, note: str) -> bool:
        """直接标成已整理（没有播出台词、不用调模型）。"""
        try:
            ok = await self._sessions.mark_settle_done(
                live_session_id=int(session.id),
                settled_at_ms=int(self._clock()),
                settle_report=None,
            )
            logger.info(f"场次 {session.id} {note}")
            if self._task_registry is not None:
                await self._task_registry.finish(_task_id(int(session.id)), success=bool(ok))
            return bool(ok)
        except Exception as exc:  # noqa: BLE001 - 落库失败下次调度会重来
            logger.warning(f"场次 {session.id} 标记整理完成失败: {exc}", exc=exc)
            if self._task_registry is not None:
                await self._task_registry.finish(
                    _task_id(int(session.id)), success=False, failure_reason=f"标记整理完成失败：{exc}"
                )
            return False

    async def _record_failure(self, session: LiveSession, reason: str) -> None:
        """记一次失败：重试次数加一、写原因；次数用满后只告警不再自动补跑。

        这里也是后台任务面板"整理失败"的统一出口：登记中的任务在此按失败注销。
        """
        if self._task_registry is not None:
            await self._task_registry.finish(_task_id(int(session.id)), success=False, failure_reason=reason)
        report = SettleReport(failure_reason=reason)
        try:
            attempts = await self._sessions.record_settle_failure(
                live_session_id=int(session.id),
                settle_report=report.model_dump_json(),
            )
        except Exception as exc:  # noqa: BLE001 - 记账失败也不该让调用方崩掉
            logger.warning(f"场次 {session.id} 记录整理失败原因时出错: {exc}", exc=exc)
            return
        if attempts >= MAX_ATTEMPTS:
            logger.warning(
                f"场次 {session.id} 整理失败（第 {attempts} 次，已达上限，不再自动补跑）：{reason}。"
                "修好模型或提示词后可在 WebUI 点「重新整理」"
            )
        else:
            logger.warning(f"场次 {session.id} 整理失败（第 {attempts} 次，下次调度再试）：{reason}")

    # ------------------------------------------------------------------
    # 取料
    # ------------------------------------------------------------------

    async def _collect_material(
        self,
        session: LiveSession,
        delivered: List[SettleSpeechLine],
        *,
        progress: Optional[ProgressReporter] = None,
    ) -> SettleMaterial:
        """把一场的原料全取出来：她说的话、游戏（连同待过的存档）、游戏玩家与游戏公屏、她能做的事、旧承诺。

        ``progress`` 报取料进度：每步开始时报"取料 k/N：步骤名"（k 是已完成的步数，
        N 是取料步骤总数），运营者据此区分"在干活"与"卡死"。缺省 None 时不报
        （离线评测脚本直接调本方法）。
        """
        # 先认本场的玩家：台词里"回应玩家N"的代号要和游戏公屏段同一套
        players = await self._material_step(0, self._load_players(session, delivered), progress)
        saves = await self._material_step(1, self._load_saves(session), progress)
        games, games_text = await self._material_step(2, self._render_games(session, saves), progress)
        open_commitments, open_text, void_titles, void_text = await self._material_step(
            3, self._load_commitments(session), progress
        )
        closed_titles = await self._material_step(4, self._load_closed_titles(session), progress)
        previous = await self._material_step(5, self._load_previous(session), progress)
        carried = await self._material_step(6, self._load_carried(session), progress)
        place_marks = await self._material_step(7, self._load_place_marks(session), progress)
        records = await self._material_step(8, self._load_game_records(session), progress)
        familiar_viewer_ids = await self._load_familiar_viewer_ids(session, delivered)
        speech_text, lines_by_number, speech_note = self._render_speech(
            delivered, player_codes=players.codes, familiar_viewer_ids=familiar_viewer_ids
        )
        corrections, corrections_text = await self._load_corrections(session, previous)
        viewer_names_guard = await self._load_viewer_names_guard()
        game_agents = self._enabled_game_names()
        abilities_text = self._render_abilities(game_agents)
        return SettleMaterial(
            live_session_id=int(session.id),
            speech_text=speech_text,
            lines_by_number=lines_by_number,
            speech_note=speech_note,
            games=games,
            games_text=games_text,
            game_agents=game_agents,
            saves=saves,
            abilities_text=abilities_text,
            open_commitments=open_commitments,
            void_titles=void_titles,
            open_text=open_text,
            void_text=void_text,
            previous=previous,
            previous_text=render_base(previous),
            started_at_ms=int(session.started_at_ms),
            place_marks=place_marks,
            places=remembered_places(place_marks),
            players=players,
            carried=carried,
            closed_titles=closed_titles,
            closed_text="\n".join(f"#{commitment_id} 「{what}」" for commitment_id, what in closed_titles),
            game_records=records,
            records_text=render_records(records),
            social=await self._material_step(
                9, self._load_social(session, games, saves, records, remembered_places(place_marks)), progress
            ),
            mentioned_ref_ids={
                int(cid) for line in delivered if line.memory_refs for cid in memory_ref_numbers(line.memory_refs)
            },
            corrections=corrections,
            corrections_text=corrections_text,
            viewer_names_guard=viewer_names_guard,
            familiar_viewer_ids=familiar_viewer_ids,
        )

    async def _material_step(
        self,
        index: int,
        awaitable: Awaitable[T],
        progress: Optional[ProgressReporter],
    ) -> T:
        """跑一步取料：先报进度，跑完计时；单步超时记一条告警。

        进度文案里的步数是"已完成几步"，步骤名取自 ``_MATERIAL_STEPS``，
        两处写的是同一份清单，面板上的 k/N 因此总与实际步骤对得上。
        """
        name = _MATERIAL_STEPS[index]
        if progress is not None:
            await progress(f"取料 {index}/{len(_MATERIAL_STEPS)}：{name}")
        started = int(self._clock())
        result = await awaitable
        elapsed_ms = int(self._clock()) - started
        if elapsed_ms > _SLOW_MATERIAL_STEP_MS:
            logger.warning(f"取料步骤「{name}」已等待 {elapsed_ms} 毫秒，超过 {_SLOW_MATERIAL_STEP_MS} 毫秒")
        return result

    async def _load_corrections(
        self,
        session: LiveSession,
        previous: Optional[ArchiveSnapshot],
    ) -> Tuple[List[MemoryCorrection], str]:
        """读取本场未撤回的场内更正，并把针对旧档案行的编号对齐到上一份档案的 旧N 供模型直接核对。"""
        if self._corrections is None:
            return [], ""
        try:
            items = await self._corrections.list_active_by_session(live_session_id=int(session.id))
        except Exception as exc:  # noqa: BLE001 - 更正读不到时不挡整理主干
            logger.warning(f"场次 {session.id} 读取本场记忆更正失败: {exc}", exc=exc)
            return [], ""
        if not items:
            return [], ""
        old_index_by_line: Dict[int, int] = {}
        if previous is not None:
            for idx, snap_line in enumerate(previous.lines, start=1):
                old_index_by_line[int(snap_line.line.id)] = idx
        rendered: List[str] = []
        for idx, item in enumerate(items, start=1):
            if item.target_kind == "archive" and item.archive_line_id is not None:
                old_no = old_index_by_line.get(int(item.archive_line_id))
                target_desc = (
                    f"针对 档#{item.archive_line_id}（即上一份档案 旧{old_no}）"
                    if old_no is not None
                    else f"针对 档#{item.archive_line_id}"
                )
            elif item.target_kind == "cross_promise":
                target_desc = f"针对 跨端约#{item.target_number}"
            else:
                target_desc = "运营本场纠正"
            verdict_label = CORRECTION_VERDICT_LABELS.get(item.verdict, item.verdict)
            backed = item.evidence_kind in ("game_receipt", "player_chat", "operator")
            if item.target_kind == "cross_promise":
                # 跨端约定已当场终态，本地没有对应档案行或承诺行可改，列出来只供核对与计数
                proof_tag = "跨端约定结案留痕（本地无对应行，无需处理）"
            elif item.verdict == "progress":
                # 阶段性进展不要求下播移除旧档案行，明示其仅作进展参考
                proof_tag = (
                    f"仅记录本场进展（{item.evidence_kind}），不要求移除旧档案行"
                    if backed
                    else "仅记录本场进展（主播自述观察），不要求移除旧档案行"
                )
            else:
                proof_tag = (
                    f'有本场依据（{item.evidence_kind}），drop 时可填 "correction": {idx}'
                    if backed
                    else "主播自述观察（跨场去掉仍须本场台词或游戏记录）"
                )
            quote_part = f"；依据「{item.evidence_quote}」" if item.evidence_quote else ""
            rendered.append(f"更正{idx} [{target_desc}·{verdict_label}] {item.summary}（{proof_tag}{quote_part}）")
        return items, "【本场更正（必须逐条核对处理）】\n" + "\n".join(rendered)

    async def _load_viewer_names_guard(self) -> Set[str]:
        """读取至少 3 个字符且不与已知游戏玩家（含曾用名与常用称呼）同名的已知观众昵称（小写），供代码拦截把观众名误记进档案标题。"""
        if self._viewers is None:
            return set()
        try:
            known = await self._viewers.list_known_names()
        except Exception as exc:  # noqa: BLE001 - 观众名读不到时不挡整理
            logger.debug(f"读取已知观众昵称做档案标题护栏失败: {exc}", exc=exc)
            return set()
        player_names_lower: Set[str] = set()
        if self._players is not None:
            try:
                all_players = await self._players.list_players()
                # 同时排除游戏玩家现名、曾用名与常用称呼，避免已知玩家别名与观众撞名时误拦正常游戏档案标题
                player_names_lower = {
                    str(name).strip().lower()
                    for p in all_players
                    for name in (p.name, *p.former_names(), *p.effective_aliases())
                    if name and str(name).strip()
                }
            except Exception as exc:  # noqa: BLE001 - 玩家名读不到只按观众名单核对
                logger.debug(f"读取游戏玩家名排除观众名同串失败: {exc}", exc=exc)
        guarded: Set[str] = set()
        for raw_name in known:
            cleaned = (raw_name or "").strip().lower()
            if len(cleaned) < 3 or cleaned in player_names_lower:
                continue
            guarded.add(cleaned)
        return guarded

    async def _load_social(
        self,
        session: LiveSession,
        games: Sequence[str],
        saves: SaveTimeline,
        records: Sequence[GameRecord],
        places: Sequence[str],
    ) -> SocialMaterial:
        """第四次调用的紧凑原料；没接仓储时为空，读不到时也为空（这一场不更新社交事实，其余照常整理）。"""
        if self._social_facts is None:
            return SocialMaterial()
        try:
            chat_lines: List["GameChatLine"] = []
            interactions: List[Any] = []
            names: Dict[int, str] = {}
            if self._players is not None:
                chat_lines = list(await self._players.list_session_game_chat(live_session_id=int(session.id)))
                interactions = list(await self._players.list_session_interactions(live_session_id=int(session.id)))
                wanted = {int(line.player_id) for line in chat_lines if line.player_id is not None}
                wanted |= {int(item.player_id) for item in interactions}
                for player_id in sorted(wanted):
                    player = await self._players.get_player(player_id=player_id)
                    if player is not None:
                        names[player_id] = player.name
            facts: List[Any] = []
            for game in games:
                facts.extend(await self._social_facts.list_active_facts(game=game))
        except Exception as exc:  # noqa: BLE001 - 少了这份原料只是这一场不更新社交事实
            logger.warning(f"场次 {session.id} 读游戏社交事实原料失败，这一场不更新社交事实: {exc}", exc=exc)
            return SocialMaterial()
        recent_two_ids: Tuple[int, ...] = ()
        second_started_ms = 0
        if isinstance(self._archive, BaseRepo):
            try:
                bounds = await self._archive.recent_ended_session_bounds(
                    kind=session.kind,
                    min_duration_ms=self._min_session_ms,
                    exclude_session_id=int(session.id),
                    limit=2,
                )
                if len(bounds) >= 2:
                    recent_two_ids = (int(bounds[0][0]), int(bounds[1][0]))
                    second_started_ms = int(bounds[1][1])
            except Exception as exc:  # noqa: BLE001 - 查不到近两场边界时不挡第四次调用
                logger.debug(f"场次 {session.id} 读近两场边界判进行中社交事实降级失败: {exc}", exc=exc)
        return build_social_material(
            chat_lines=chat_lines,
            interactions=interactions,
            facts=facts,
            player_names=names,
            records_text=render_records(list(records)),
            places_text=render_places(list(places)),
            games=games,
            saves=saves,
            started_at_ms=int(session.started_at_ms),
            clock_text=_clock_text,
            current_session_id=int(session.id),
            recent_two_session_ids=recent_two_ids,
            second_recent_started_ms=second_started_ms,
            game_records=records,
        )

    async def _load_game_records(self, session: LiveSession) -> List[GameRecord]:
        """本场的游戏记录：了结了的委派与可作证游戏事件（里程碑、上报、跨维度、交付、单步完成）；读不到就当没有。"""
        if self._events is None:
            return []
        try:
            list_fn = self._events.list_session_game_events
            if _supports_kwarg(list_fn, "event_types"):
                events = await list_fn(
                    live_session_id=int(session.id),
                    limit=_RECORD_EVENTS_MAX,
                    event_types=PROOF_GAME_EVENT_TYPES,
                )
            else:
                events = await list_fn(live_session_id=int(session.id), limit=_RECORD_EVENTS_MAX)
            delegations = await self._events.list_session_delegations(live_session_id=int(session.id))
        except Exception as exc:  # noqa: BLE001 - 少了核对依据不挡整理
            logger.warning(f"场次 {session.id} 读游戏记录失败，本场不核对完成说法: {exc}", exc=exc)
            return []
        return game_records(events, delegations)

    async def _load_players(self, session: LiveSession, delivered: Sequence[SettleSpeechLine]) -> PlayerChat:
        """本场的游戏玩家与游戏公屏；读不到就当没有（对玩家的承诺这一场认不出，其余照常整理）。"""
        if self._players is None:
            return PlayerChat()
        try:
            lines: List["GameChatLine"] = list(
                await self._players.list_session_game_chat(live_session_id=int(session.id))
            )
            # 台词里回应过的玩家（在回弹幕的行不算）先拿代号；回应时刻用来把他被接住的那句游戏公屏也给模型看
            replies = [
                (player, int(line.timestamp_ms)) for line in delivered if (player := _reply_player_of(line)) is not None
            ]
            spoken = [player for player, _at_ms in replies]
            wanted = dict.fromkeys([*spoken, *(int(line.player_id) for line in lines if line.player_id is not None)])
            players: Dict[int, "GamePlayer"] = {}
            for player_id in wanted:
                player = await self._players.get_player(player_id=player_id)
                if player is not None:
                    players[player_id] = player
        except Exception as exc:  # noqa: BLE001 - 少了玩家只少一类承诺对象，整理照常跑
            logger.warning(f"场次 {session.id} 读游戏玩家与游戏公屏失败，这一场认不出对玩家的承诺: {exc}", exc=exc)
            return PlayerChat()
        return build_player_chat(
            speech_player_ids=spoken, lines=lines, players=players, clock_text=_clock_text, speech_replies=replies
        )

    async def _load_closed_titles(self, session: LiveSession) -> List[Tuple[int, str]]:
        """最近已了结的承诺标题（旧的在前）：她说"上次答应过"时，账上了结过的也算对得上。"""
        try:
            rows = await self._commitments.list_commitments(statuses=["closed"], limit=MAX_CLOSED_TITLES)
        except Exception as exc:  # noqa: BLE001 - 少一类比对原料：多列几条候选，人审时驳回即可
            logger.warning(f"场次 {session.id} 读已了结承诺失败: {exc}", exc=exc)
            return []
        return [(int(row.id), row.what) for row in reversed(rows)]

    async def _load_place_marks(self, session: LiveSession) -> List[GamePlaceMark]:
        """本场的地点动静（记住、忘掉、走近、离开）；读不到就当没有，档案行只是不挂地点。"""
        if self._events is None:
            return []
        try:
            return list(await self._events.list_session_place_marks(live_session_id=int(session.id)))
        except Exception as exc:  # noqa: BLE001 - 少了地点只少一层标注，整理照常跑
            logger.warning(f"场次 {session.id} 读地点动静失败，档案行不挂地点: {exc}", exc=exc)
            return []

    async def _load_previous(self, session: LiveSession) -> Optional[ArchiveSnapshot]:
        """本场要接着滚的上一份快照（开播早于本场的最近一份；旧场次由几场旧档案现拼）。

        读失败按整理失败处理、下次再试：没接住上一份就写，本场快照会顶掉前几场的事，
        记忆摘要从此再也看不到它们。
        """
        if self._archive is None:
            return None
        try:
            return await self._archive.snapshot_before(
                before_started_at_ms=int(session.started_at_ms),
                kind=SESSION_KIND_LIVE,
                min_duration_ms=self._min_session_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 基底读不到就不写，免得顶掉前几场的事
            raise SettleError(f"取上一份档案快照失败：{exc}") from exc

    async def _load_carried(self, session: LiveSession) -> List[SnapshotLine]:
        """这一场重新整理时要接着带进快照的观众定下的事行；第一次整理时一条也没有。

        读失败按整理失败处理、下次再试：没带上就写，人批准过的事会从她的记忆摘要里消失。
        """
        if self._archive is None:
            return []
        try:
            return list(
                await self._archive.carried_viewer_lines(
                    live_session_id=int(session.id), started_at_ms=int(session.started_at_ms)
                )
            )
        except Exception as exc:  # noqa: BLE001 - 读不到就不写，免得冲掉人批准过的事
            raise SettleError(f"取人批准过的观众定下的事行失败：{exc}") from exc

    async def _load_familiar_viewer_ids(self, session: LiveSession, delivered: Sequence[SettleSpeechLine]) -> Set[int]:
        """解析本场被她回应过的非模拟观众里属于老观众（close / regular）且未请求遗忘的观众主键集合。"""
        if self._viewers is None:
            return set()
        resolver = getattr(self._viewers, "resolve_presence_stats", None)
        if not callable(resolver):
            return set()
        replied_vids = dict.fromkeys(
            int(line.reply_viewer_id)
            for line in delivered
            if not line.reply_simulated and line.reply_viewer_id is not None
        )
        familiar: Set[int] = set()
        for vid in replied_vids:
            try:
                stats = await resolver(viewer_id=vid, current_session_id=int(session.id))
            except Exception as exc:  # noqa: BLE001 - 老观众判定失败时按普通观众处理，不挡整理
                logger.debug(f"场次 {session.id} 解析观众 {vid} 熟悉度失败: {exc}", exc=exc)
                return set()
            if (
                stats is not None
                and stats.forget_requested_at_ms is None
                and stats.familiarity_tier in ("close", "regular")
            ):
                familiar.add(vid)
        return familiar

    def _render_speech(
        self,
        delivered: List[SettleSpeechLine],
        *,
        player_codes: Optional[Mapping[int, str]] = None,
        familiar_viewer_ids: AbstractSet[int] = frozenset(),
    ) -> Tuple[str, Dict[int, SettleSpeechLine], Optional[str]]:
        """台词渲染成带编号的行；回应弹幕的把那句原文与发言人代号附在前面（老观众标注"回复老观众N"）。

        编号是模型输出用来指回具体台词的键：整场台词超过模型窗口预算时只保留一部分，
        按保留顺序重新编号，台词行本身仍指向原行。返回的第三项是裁剪说明（未裁剪为 None），
        由调用方写进整理报告。同一观众整场用同一个代号，模特才能说清「对谁答应的」而不用昵称。
        回应游戏玩家的那一句标"回应玩家N"，代号与游戏公屏段同一套（``player_codes``，玩家主键 → 代号）。
        """
        codes: Dict[int, str] = {}
        bodies: List[str] = []
        key_flags: List[bool] = []
        for line in delivered:
            content = " ".join((line.content or "").split())
            reply_note = ""
            reply_viewer_id = line.reply_viewer_id
            if line.reply_content and reply_viewer_id is not None:
                code = codes.setdefault(int(reply_viewer_id), f"{_VIEWER_CODE_PREFIX}{len(codes) + 1}")
                speaker_label = (
                    f"老观众{code.removeprefix(_VIEWER_CODE_PREFIX)}"
                    if (not line.reply_simulated and int(reply_viewer_id) in familiar_viewer_ids)
                    else code
                )
                reply_text = " ".join((line.reply_content or "").split())
                reply_note = f"（回复{speaker_label}「{reply_text}」）"
            player_note = ""
            # 在回弹幕的行只标回复了哪位观众，不再标回应玩家
            reply_player = _reply_player_of(line)
            player_code = (player_codes or {}).get(reply_player) if reply_player is not None else None
            if player_code:
                player_note = f"（回应{player_code}）"
            memory_note = ""
            used = sorted(memory_ref_numbers(line.memory_refs))
            if used:
                memory_note = "（提到" + "、".join(f"约#{item}" for item in used) + "）"
            bodies.append(f"{_clock_text(int(line.timestamp_ms))} 你{reply_note}{player_note}：{content}{memory_note}")
            # 回应观众、回应玩家、引用记忆的行是关键行：台词超预算裁剪时优先保留
            key_flags.append(bool(reply_note) or bool(player_note) or bool(used))

        counter = TokenCounter()
        costs = [counter.text(f"#{index} {body}") + _LINE_PREFIX_TOKENS for index, body in enumerate(bodies, start=1)]
        kept = _select_speech_lines(costs=costs, key_flags=key_flags, budget=self._speech_token_budget())
        lines_by_number: Dict[int, SettleSpeechLine] = {}
        lines: List[str] = []
        for number, index in enumerate(kept, start=1):
            lines.append(f"#{number} {bodies[index]}")
            lines_by_number[number] = delivered[index]
        note: Optional[str] = None
        if len(kept) < len(delivered):
            note = (
                f"本场台词 {len(delivered)} 行超出模型上下文窗口，已省略中间 {len(delivered) - len(kept)} 行"
                f"（保留首尾与回应观众、引用记忆的关键行），本次整理只看到 {len(kept)} 行"
            )
            logger.warning(f"下播整理台词已裁剪：{note}")
        return "\n".join(lines), lines_by_number, note

    def _speech_token_budget(self) -> int:
        """台词可用的 token 预算：按整理 profile 的上下文窗口换算，查不到按保守窗口。

        整理原料里台词占大头，其余（系统提示词、旧承诺清单、模型输出）留在剩余窗口里，
        所以只按窗口的一定比例给台词。
        """
        window = 0
        getter = getattr(self._llm, "get_profile_context_window", None)
        if callable(getter):
            try:
                value = getter(SETTLE_PROFILE)
                window = int(value) if isinstance(value, int) and value > 0 else 0
            except Exception as exc:  # noqa: BLE001 - 查不到窗口按保守预算，整理照常进行
                logger.warning(f"查询 {SETTLE_PROFILE} 上下文窗口失败，按保守窗口换算台词预算: {exc}")
        if window <= 0:
            window = _DEFAULT_CONTEXT_WINDOW
        return max(512, int(window * _SPEECH_WINDOW_RATIO))

    async def _load_saves(self, session: LiveSession) -> SaveTimeline:
        """这一场各游戏先后待过的存档；读不到就当都认不出（挂游戏的条目按"不确定是哪个存档"记）。"""
        if self._events is None:
            return SaveTimeline()
        try:
            spans = await self._events.list_session_save_spans(live_session_id=int(session.id))
        except Exception as exc:  # noqa: BLE001 - 认不出存档只少一层区分，整理照常跑
            logger.warning(f"场次 {session.id} 读游戏存档段失败，挂游戏的条目不标存档: {exc}", exc=exc)
            return SaveTimeline()
        return SaveTimeline(spans)

    async def _render_games(self, session: LiveSession, saves: SaveTimeline) -> Tuple[List[str], str]:
        """本场玩过的游戏名与游戏里的关键事件；没有游戏事件时两者都空。

        事件前面标着当时在哪个存档；一场里换过存档的游戏另起一行说明，让模型知道那是两个
        互不相干的世界，不把两个存档里的事写成同一件。
        """
        if self._events is None:
            return [], ""
        try:
            # 优先走跨全时段分阶段抽样读口，防止长场前半段主线事件在档案整理原料中被截断
            sampled_fn = getattr(self._events, "list_session_game_events_sampled", None)
            if callable(sampled_fn):
                records = await sampled_fn(live_session_id=int(session.id), limit=120)
            else:
                records = await self._events.list_session_game_events(live_session_id=int(session.id))
        except Exception as exc:  # noqa: BLE001 - 少一类原料不影响整理
            logger.warning(f"场次 {session.id} 读游戏事件失败，原料少游戏这一类: {exc}", exc=exc)
            return [], ""
        games: List[str] = []
        for record in records:
            game = (getattr(record, "game", "") or "").strip()
            if game and game not in games:
                games.append(game)
        if not games:
            return [], ""
        game_lines = [f"#{index} {name}" for index, name in enumerate(games, start=1)]
        for name in games:
            visited = saves.saves_of(name)
            if len(visited) > 1:
                labels = "".join(f"「{save.label}」" for save in visited)
                game_lines.append(
                    f"（{name} 这一场待过不止一个存档：{labels}。不同存档是互不相干的世界，事件前面标着是哪个存档）"
                )
        event_lines: List[str] = []
        for record in records:
            message = " ".join((getattr(record, "message", "") or "").split())
            if not message:
                continue
            game = getattr(record, "game", "")
            save = GameSave(id=getattr(record, "save_id", "") or "", name=getattr(record, "save_name", "") or "")
            where = f"{game}「{save.label}」" if save.known else game
            event_lines.append(f"- [{where}] {message}")
        text = "【本场玩过的游戏】\n" + "\n".join(game_lines)
        if event_lines:
            text += "\n\n【游戏里的关键事件】\n" + "\n".join(event_lines)
        return games, text

    def _enabled_game_names(self) -> List[str]:
        """启用了的游戏 Agent 名单；拿不到就空（只少写几个名字，承诺照常整理）。"""
        if self._game_names_provider is None:
            return []
        try:
            return [str(name).strip() for name in self._game_names_provider() if str(name).strip()]
        except Exception as exc:  # noqa: BLE001 - 拿不到名单只少写几个名字
            logger.warning(f"取游戏 Agent 名单失败: {exc}", exc=exc)
            return []

    @staticmethod
    def _render_abilities(game_agents: Sequence[str]) -> str:
        """她能做的事：启用的游戏 Agent 名单，加上不需要额外能力就能做的事。"""
        abilities = list(dict.fromkeys([*game_agents, *_BASE_ABILITIES]))
        return "、".join(abilities)

    async def _load_commitments(self, session: LiveSession) -> Tuple[List[Commitment], str, List[Tuple[int, str]], str]:
        """本场之前就有的未了结承诺（按场次先后，不含更晚场次登记的）与判误记的旧承诺标题。"""
        try:
            open_commitments = await self._commitments.list_open_before_session(live_session_id=int(session.id))
        except Exception as exc:  # noqa: BLE001 - 取不到就当没有旧承诺，整理照常跑
            logger.warning(f"场次 {session.id} 读未了结承诺失败: {exc}", exc=exc)
            open_commitments = []
        try:
            void_rows = await self._commitments.list_commitments(statuses=["void"], limit=MAX_VOID_TITLES)
        except Exception as exc:  # noqa: BLE001 - 少一类原料不影响整理
            logger.warning(f"场次 {session.id} 读误记承诺失败: {exc}", exc=exc)
            void_rows = []
        void_titles = [(int(row.id), row.what) for row in reversed(void_rows)]
        open_lines = [
            f"#{row.id} 「{row.what}」（当初的原话「{row.quote or '无'}」{_place_of(row)}）" for row in open_commitments
        ]
        void_lines = [f"#{commitment_id} 「{what}」" for commitment_id, what in void_titles]
        return open_commitments, "\n".join(open_lines), void_titles, "\n".join(void_lines)

    # ------------------------------------------------------------------
    # 三次模型调用
    # ------------------------------------------------------------------

    async def _extract(self, material: SettleMaterial, *, progress: Optional[ProgressReporter] = None) -> SettleOutcome:
        """并发跑二到四次只读原料的模型调用并逐条校验；任一调用失败抛 SettleError（整场不提交）。

        ``progress`` 把并发整体进度报给后台任务面板（缺省 None 时不报，离线评测脚本
        直接调本方法不带面板）。先顺序核对本地断点，再通过 ``asyncio.gather`` 并发发起
        全部未命中缓存的模型调用；全部返回后严格按固定顺序执行下游校验（先了结旧承诺，
        再建新承诺，再算快照与候选）。
        """
        live = progress is not None
        # 每次场次整理重置慢档思考告警标记，确保本次整理的多笔并行调用至多告警一次不刷屏
        self._slow_reasoning_warned = False
        if progress is None:

            async def progress(text: str, *, output_chars: int = 0, output_tail: str = "") -> None:
                return None

        steps = [step for step in _EXTRACT_STEPS if step.runs(material)]
        total_calls = len(steps)
        step_data: Dict[str, Any] = {}
        step_extras: Dict[str, Any] = {}

        # 先顺序计算提示词指纹并读取本地断点：确保并发调 LLM 前已命中缓存的步骤先落地，
        # 且未命中缓存的步骤按固定顺序进入并发调度，结果归并完全确定。
        pending: List[Tuple[_ExtractStep, str, str]] = []
        done_calls = 0
        for step in steps:
            prompt = step.build_prompt(material)
            fingerprint = self._checkpoint_fingerprint(step.template, prompt)
            cached = await self._load_checkpoint_json(material.live_session_id, step.key, fingerprint)
            if isinstance(cached, step.container):
                if step.after is not None:
                    step_extras[step.key] = await step.after(self, material, cached, fingerprint, False)
                step_data[step.key] = cached
                done_calls += 1
                await progress(f"{step.label}（断点恢复，已完成 {done_calls}/{total_calls}）")
            else:
                pending.append((step, prompt, fingerprint))

        if pending:
            parallel_state = _ParallelLivenessState(
                total_calls=total_calls,
                done_calls=done_calls,
                active_labels=[step.label for step, _, _ in pending],
            )
            await progress(
                _format_parallel_headline(
                    parallel_state.active_labels, parallel_state.done_calls, parallel_state.total_calls
                )
            )

            async def _run_pending_step(step: _ExtractStep, prompt: str, fingerprint: str) -> Tuple[Any, Optional[Any]]:
                # 单步模型调用 → 解析 → 带锁落断点 → 步骤收尾校验；各步只读 material，互不干扰
                try:
                    on_delta = self._delta_recorder(parallel_state.liveness) if live else None
                    raw = await step.call(self, prompt, on_delta)
                    data = step.parse(raw, material) if step.parse is not None else raw
                    if not step.defer_save:
                        await self._save_checkpoint_json(material.live_session_id, step.key, fingerprint, data)
                    extra = (
                        await step.after(self, material, data, fingerprint, True) if step.after is not None else None
                    )
                    parallel_state.done_calls += 1
                    return data, extra
                finally:
                    # 无论正常完成、失败抛错还是外层取消，都移除在跑标签，防止失败/取消步滞留文案
                    if step.label in parallel_state.active_labels:
                        parallel_state.active_labels.remove(step.label)
                    current_task = asyncio.current_task()
                    if live and (current_task is None or not current_task.cancelled()):
                        await progress(
                            _format_parallel_headline(
                                parallel_state.active_labels, parallel_state.done_calls, parallel_state.total_calls
                            )
                        )

            step_tasks: List[asyncio.Task[Tuple[Any, Optional[Any]]]] = [
                asyncio.create_task(_run_pending_step(step, prompt, fingerprint))
                for step, prompt, fingerprint in pending
            ]
            # 业务步骤任务先入事件循环就绪队列，再建刷新协程：确保模型请求第一时间发出并接住首批流式增量
            ticker: Optional[asyncio.Task[None]] = (
                asyncio.create_task(self._tick_parallel_liveness(parallel_state, progress)) if live else None
            )

            cancelled = False
            try:
                results = await asyncio.gather(*step_tasks, return_exceptions=True)
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                if ticker is not None:
                    ticker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await ticker
                # 若外层取消打断了 gather，显式取消并回收所有尚未结束的并发子任务，
                # 防止停机关闭 SQLite 后孤儿协程继续写库抛 RuntimeError
                unfinished = [task for task in step_tasks if not task.done()]
                for task in unfinished:
                    task.cancel()
                if unfinished:
                    await asyncio.gather(*unfinished, return_exceptions=True)
                if live and not cancelled:
                    # 并发阶段正常结束立即清空活性时间戳与输出尾巴，防止过期预览滞留面板
                    await progress(
                        _format_parallel_headline(
                            parallel_state.active_labels, parallel_state.done_calls, parallel_state.total_calls
                        )
                    )

            # 按步骤固定顺序检查异常：允许其它并发步骤先把已完成的断点安全落库，再整体报失败不提交
            for res in results:
                if isinstance(res, BaseException):
                    raise res

            for (step, _prompt, _fingerprint), res in zip(pending, results, strict=True):
                assert not isinstance(res, BaseException)
                data, extra = res
                step_data[step.key] = data
                if step.after is not None:
                    step_extras[step.key] = extra

        plan, new_lines, archive_misses, quote_rescues = step_extras["archive"]
        archive_data = step_data["archive"]
        commitment_data = step_data["commitment"]
        commitment_rows = _list_field(commitment_data, "commitments")
        closure_rows: List[Any] = step_data.get("closure", [])
        social_check = step_extras.get("social")
        # 先认了结、再认新承诺：一行台词点名了某条旧承诺时，那条旧承诺本场有没有了结，
        # 决定这一行里的新答应是"换了个做法"（照常登记）还是"又提了一遍旧事"（不登记、进报告）
        closures, closure_misses = self._validate_closures(closure_rows, material, rescue_notes=quote_rescues)
        closed_set = {closure.commitment_id for closure in closures}
        same_as_mentioned: Set[int] = set()
        commitments, commitment_misses = self._validate_commitments(
            commitment_rows,
            material,
            closed_ids=closed_set,
            mentioned_out=same_as_mentioned,
            rescue_notes=quote_rescues,
        )
        open_id_set = {int(row.id) for row in material.open_commitments}
        mentioned_ids = sorted(((material.mentioned_ref_ids | same_as_mentioned) & open_id_set) - closed_set)
        # 人批准的观众定下的事行：重新整理时接着带进快照，和接住的旧行一起按规则取舍；基底里已有的不重复带
        kept_ids = {int(item.line.id) for item in plan.kept}
        carried = [item for item in material.carried if int(item.line.id) not in kept_ids]
        # 替换既有旧快照行的进度更新排在本场普通新事之前：旧行已从 plan.kept 摘除，优先占额可防被单场普通新事名额挤出而造成新旧双丢
        selection = select_snapshot(
            [*plan.replacements, *new_lines], [*plan.kept, *carried], session_started_at_ms=material.started_at_ms
        )
        correction_misses, dispositions = self._evaluate_corrections(material, selection.kept)
        candidates = await self._check_candidates(archive_data.get("viewer_candidates"), material, selection.lines)
        claimed = await self._check_claimed(commitment_data.get("claimed_missing"), material, commitments, closures)
        player_check = await self._check_player_candidates(commitment_data.get("player_candidates"), material)
        return SettleOutcome(
            archive_lines=selection.lines,
            snapshot_kept=selection.kept,
            snapshot_changes=[*plan.changes, *selection.evicted],
            commitments=commitments,
            closures=closures,
            unregistered=[
                *archive_misses,
                *plan.misses,
                *correction_misses,
                *commitment_misses,
                *closure_misses,
                *candidates.missed,
                *claimed.missed,
                *player_check.missed,
                *(social_check.missed if social_check is not None else []),
            ],
            input_note=material.speech_note,
            quote_rescues=quote_rescues,
            viewer_candidates=[*candidates.candidates, *claimed.candidates],
            candidates_personal_dropped=(
                candidates.personal_dropped + claimed.personal_dropped + player_check.personal_dropped
            ),
            player_candidates=player_check.candidates,
            social_facts=social_check.facts if social_check is not None else [],
            player_interactions=social_check.interactions if social_check is not None else [],
            mentioned_commitment_ids=mentioned_ids,
            correction_dispositions=dispositions,
        )

    async def _check_player_candidates(self, rows: Any, material: SettleMaterial) -> PlayerCandidateCheck:
        """核对找承诺那次顺带列出的玩家自述：只进待审表，人批准才进那位玩家的玩家线索。

        本场没有游戏玩家与游戏公屏原料时不核对（模型没见过他们的话）；字段不是列表时只告警、当没有：
        这一项是附带的，不该让整场整理失败。批准、驳回记录读不到时照常核对，只是少了这一道去重。
        """
        if rows is None or rows == [] or self._players is None or not material.players.codes:
            return PlayerCandidateCheck()
        if not isinstance(rows, list):
            logger.warning(f"场次 {material.live_session_id}：模型输出的 player_candidates 不是列表，这一项按没有处理")
            return PlayerCandidateCheck()
        decided: Dict[int, List[str]] = {}
        rejected_chats: List[int] = []
        try:
            decided, rejected_chats = await self._players.player_candidate_keys()
        except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
            logger.warning(f"读审过的玩家自述失败，本次不按审过的记录去重: {exc}", exc=exc)
        try:
            return validate_player_candidates(
                rows,
                players=material.players,
                line_of=lambda raw: self._line_of(raw, material),
                decided_titles=decided,
                rejected_player_chats=rejected_chats,
            )
        except Exception as exc:  # noqa: BLE001 - 自述是附带的，核对出错只丢自述，整理照常写入
            logger.warning(f"场次 {material.live_session_id} 核对玩家自述出错，本场不出自述候选: {exc}", exc=exc)
            return PlayerCandidateCheck()

    async def _check_claimed(
        self,
        rows: Any,
        material: SettleMaterial,
        commitments: Sequence[PendingCommitment],
        closures: Sequence[CommitmentClosure],
    ) -> CandidateCheck:
        """核对找承诺那次顺带列出的"她说欠着、账上却找不到的"，只进待审区，人批准才登记成承诺。

        账上对得上的不列：未了结、已了结、本场新登记的标题，以及本场已经作了新承诺或了结证据的那几行。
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
            rejected_lines, rejected_titles = await self._sessions.rejected_claim_keys()
        except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
            logger.warning(f"读驳回过的「她说欠着的」候选失败，本次不按驳回记录去重: {exc}", exc=exc)
        return validate_claimed_missing(
            rows,
            line_of=lambda raw: self._line_of(raw, material),
            game_of=lambda raw: _game_of(raw, material),
            saves=material.saves,
            ledger_titles=[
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
        self, rows: Any, material: SettleMaterial, new_lines: List[PendingArchiveLine]
    ) -> CandidateCheck:
        """核对档案那次调用顺带列出的观众候选：和本场新写、上一份档案、驳回过的都去重。

        驳回记录读不到时照常核对，只是少了这一道去重（下次整理还会再列，人再驳回一次即可）。
        """
        rejected_chats: List[int] = []
        rejected_titles: List[str] = []
        try:
            rejected_chats, rejected_titles = await self._sessions.rejected_candidate_keys()
        except Exception as exc:  # noqa: BLE001 - 去重依据读不到不挡整理
            logger.warning(f"读驳回过的观众候选失败，本次不按驳回记录去重: {exc}", exc=exc)
        decided_self_titles: Dict[int, List[str]] = {}
        rejected_self_chats: List[int] = []
        decided_self_fn = getattr(self._sessions, "decided_viewer_self_keys", None)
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
            line_of=lambda raw: self._line_of(raw, material),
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

    async def _call_with_liveness(
        self,
        *,
        label: str,
        progress: ProgressReporter,
        live: bool,
        call: Callable[[Optional[Callable[[str, str], None]]], Awaitable[T]],
    ) -> T:
        """跑一次模型调用，调用期间持续刷新面板进度文案。

        ``call`` 收到增量回调（可能为 None）后发起调用。模型不给总量，只给"还在跑"、
        "最近一次输出是什么时候"与"已输出多少字"三件事，文案因此写成
        "第 N 笔/共 M 笔：步骤 · 模型输出中（已 N 字，最后活动 Xs 前）"的形态，
        不给百分比——报了也是编的。调用结束后把文案还原成纯步骤标签：字数与
        输出尾巴只属于调用期间，不能留着一句不再刷新的活性时间戳冒充还在跑。
        """
        if not live:
            return await call(None)
        state = _LivenessState()
        ticker = asyncio.create_task(self._tick_liveness(state, progress, label))
        try:
            return await call(self._delta_recorder(state))
        finally:
            ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ticker
            await progress(label)

    def _delta_recorder(self, state: _LivenessState) -> Callable[[str, str], None]:
        """模型输出增量回调：记下"刚刚出过字"与累计字数、正文尾巴，文案由刷新协程写。"""

        def _on_delta(kind: str, text_delta: str) -> None:
            if not text_delta:
                return
            state.last_activity_ms = int(self._clock())
            if kind == "content":
                state.content_chars += len(text_delta)
                state.content_tail = (state.content_tail + text_delta)[-_OUTPUT_TAIL_CHARS:]
            elif kind == "reasoning":
                state.reasoning_chars += len(text_delta)

        return _on_delta

    async def _tick_parallel_liveness(self, parallel_state: _ParallelLivenessState, progress: ProgressReporter) -> None:
        """周期刷新并发模型整理阶段的整体进度文案：并发摘要打头，汇总活性信号跟后。"""
        started_ms = int(self._clock())
        state = parallel_state.liveness
        while True:
            now_ms = int(self._clock())
            idle_s = max(0, (now_ms - state.last_activity_ms) // 1000) if state.last_activity_ms else 0
            if state.content_chars:
                phase = f"模型输出中（已 {state.content_chars} 字，最后活动 {idle_s}s 前）"
            elif state.reasoning_chars:
                phase = f"模型思考中（已 {state.reasoning_chars} 字，最后活动 {idle_s}s 前）"
            else:
                elapsed_s = max(0, (now_ms - started_ms) // 1000)
                phase = f"模型整理中（已 {elapsed_s} 秒）"
            tail = " ".join(state.content_tail.split())
            headline = _format_parallel_headline(
                parallel_state.active_labels, parallel_state.done_calls, parallel_state.total_calls
            )
            await progress(f"{headline} · {phase}", output_chars=state.content_chars, output_tail=tail)
            await asyncio.sleep(_LIVENESS_REFRESH_INTERVAL_S)

    async def _tick_liveness(self, state: _LivenessState, progress: ProgressReporter, label: str) -> None:
        """周期刷新单步模型整理阶段的进度文案：步骤标签打头，模型阶段与真实信号跟后。

        阶段文案按收到的增量分流：出过正文报"模型输出中（已 N 字）"，只出过思考报
        "模型思考中（已 N 字）"，什么都没出报"模型整理中（已 N 秒）"。刷新节奏按真实
        时间走（面板要看的是"过了多久"），文案里的秒数按注入时钟算，这样测试能把
        时间流逝握在手里。
        """
        started_ms = int(self._clock())
        while True:
            now_ms = int(self._clock())
            idle_s = max(0, (now_ms - state.last_activity_ms) // 1000) if state.last_activity_ms else 0
            if state.content_chars:
                phase = f"模型输出中（已 {state.content_chars} 字，最后活动 {idle_s}s 前）"
            elif state.reasoning_chars:
                phase = f"模型思考中（已 {state.reasoning_chars} 字，最后活动 {idle_s}s 前）"
            else:
                elapsed_s = max(0, (now_ms - started_ms) // 1000)
                phase = f"模型整理中（已 {elapsed_s} 秒）"
            tail = " ".join(state.content_tail.split())
            await progress(f"{label} · {phase}", output_chars=state.content_chars, output_tail=tail)
            await asyncio.sleep(_LIVENESS_REFRESH_INTERVAL_S)

    async def _ask_for_list(
        self, *, template: str, prompt: str, key: str, on_delta: Optional[Callable[[str, str], None]] = None
    ) -> List[Any]:
        """一次调用取一个列表字段；字段缺失当空列表，不是列表就按输出读不懂处理。"""
        return _list_field(await self._ask(template=template, prompt=prompt, on_delta=on_delta), key)

    async def _ask(
        self, *, template: str, prompt: str, on_delta: Optional[Callable[[str, str], None]] = None
    ) -> Dict[str, Any]:
        """渲染系统提示词并调一次模型，返回解析出的 JSON 对象。"""
        return parse_json_object(await self._ask_text(template=template, prompt=prompt, on_delta=on_delta))

    def _resolve_reasoning_effort(self) -> Optional[str]:
        """解析本次下播整理要透传的思考强度：显式构造参数优先；未显式传入时先尊重 settle 档位配置，配置留空再兜底 low。"""
        if self._reasoning_effort_explicit:
            return self._reasoning_effort
        getter = getattr(self._llm, "get_profile_reasoning_effort", None)
        if callable(getter):
            try:
                configured = getter(SETTLE_PROFILE)
                if isinstance(configured, str) and configured.strip():
                    # 显式配置高思考慢档位（high/max/xhigh）时，单次整理仅告警一次提醒耗时长与停机中断风险，
                    # 仍尊重运营者在 model.toml 的显式配置，不做篡改
                    cleaned = configured.strip()
                    if cleaned.lower() in _SLOW_REASONING_EFFORTS and not self._slow_reasoning_warned:
                        self._slow_reasoning_warned = True
                        logger.warning(
                            f"下播整理档位 {SETTLE_PROFILE} 显式配置了高思考强度 reasoning_effort={cleaned!r}，"
                            "单场整理可能耗时数分钟并导致停机中断；建议将该档位留空或设为 'low'"
                        )
                    # 运营者已在 model.toml 的 [llm_profiles.settle] 显式设定思考档位（如 none/minimal/high），
                    # 不再用代码默认值覆写，直接交由 LLMManager 按档位配置下发
                    return None
            except Exception as exc:  # noqa: BLE001 - 查询档位配置失败时回退默认 low，不阻断整理
                logger.debug(f"查询 {SETTLE_PROFILE} 思考强度档位失败，回退默认值: {exc}")
        return self._reasoning_effort

    async def _ask_text(
        self, *, template: str, prompt: str, on_delta: Optional[Callable[[str, str], None]] = None
    ) -> str:
        """渲染系统提示词并调一次模型，返回原文；调用失败或返回空内容时抛 SettleError。

        ``on_delta`` 非 None 时模型走流式传输，边生成边回调输出增量；整理阶段据此
        判断模型还在动（客户端不支持流式时自动降级为一次性调用，回调不触发）。
        没有回调时不下发这个参数，调用方不必支持流式。支持 ``reasoning_effort`` 的
        模型入口同时透传受控思考强度（优先尊重 settle 档位配置，未配置时兜底 ``low``）。
        """
        system = self._prompt_manager.render(template)
        call_kwargs: Dict[str, Any] = {"profile": SETTLE_PROFILE, "system": system}
        if on_delta is not None and _supports_kwarg(self._llm.generate, "on_delta"):
            call_kwargs["on_delta"] = on_delta
        effort = self._resolve_reasoning_effort()
        if effort is not None and _supports_kwarg(self._llm.generate, "reasoning_effort"):
            call_kwargs["reasoning_effort"] = effort
        try:
            response = await self._llm.generate(prompt, **call_kwargs)
        except Exception as exc:  # noqa: BLE001 - 调用异常统一转成整理失败原因
            raise SettleError(f"模型调用失败：{exc}") from exc
        content = getattr(response, "content", None)
        if not getattr(response, "ok", False) or not content:
            raise SettleError("模型调用失败或返回空内容")
        return str(content)

    # ------------------------------------------------------------------
    # 校验（全部是代码）
    # ------------------------------------------------------------------

    def _verified_quote(self, line: Union[SettleSpeechLine, "GameChatLine"], quote: Any) -> Optional[str]:
        """逐字引文校验：原话必须是那一行文本的逐字子串、且不超过上限，否则返回 None。

        对玩家的承诺引的可以是她在游戏公屏打的那句（同样按它的原文核对）。
        给模型看的台词把连续空白压成了一个空格，模型照抄压缩后的文本也算逐字引文；
        原文与压缩文本两种口径都接受，否则换行/多空格的句子会被系统性地误判。
        """
        text = str(quote or "").strip()
        if not text or len(text) > MAX_QUOTE_CHARS:
            return None
        content = line.content or ""
        if text in content:
            return text
        return text if text in " ".join(content.split()) else None

    def _quote_found_anywhere(
        self,
        quote: Any,
        material: SettleMaterial,
        *,
        include_game_chats: bool = False,
        preferred_line_number: Optional[int] = None,
        prefer: Optional[Callable[[Union[SettleSpeechLine, "GameChatLine"]], bool]] = None,
    ) -> Optional[Tuple[Union[SettleSpeechLine, "GameChatLine"], str]]:
        """全场检索兜底：所引行没过逐字校验时，在本场台词行里逐字检索这条引文。

        触发条件：模型填的行号没通过逐字引文校验时调用。
        执行顺序：收集本场逐字包含 ``quote`` 的全部候选行 -> 仅命中一行直接返回
        -> 多行同文命中时，优先挑满足 ``prefer``（如能通过游戏记录时间序核验）的候选行，
        同档内按距所引行号 ``preferred_line_number`` 最近优先，仍并列时取时刻更晚的行，
        避免早先出发预告发言截胡事后汇报并错挂 ``evidence_chat_id``。
        承诺的行宇宙还含她在游戏公屏打的行（与该处校验可及的行同一套）。
        超过 MAX_QUOTE_CHARS 的引文逐行校验自带长度上限，同样拒。
        """
        matches: List[Tuple[Optional[int], Union[SettleSpeechLine, "GameChatLine"], str]] = []
        for number, candidate in material.lines_by_number.items():
            verified = self._verified_quote(candidate, quote)
            if verified is not None:
                matches.append((number, candidate, verified))
        if include_game_chats:
            for chat in material.players.lines_by_number.values():
                verified = self._verified_quote(chat, quote)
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

        def _rank(item: Tuple[Optional[int], Union[SettleSpeechLine, "GameChatLine"], str]) -> Tuple[int, int, int]:
            num, cand, _ = item
            if preferred_line_number is not None:
                dist = abs(num - preferred_line_number) if num is not None else 10**9
            else:
                dist = 0
            return (dist, -int(cand.timestamp_ms), -(num or 0))

        best = min(pool, key=_rank)
        return best[1], best[2]

    def _later_proven_line(
        self,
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
            if self._verified_quote(candidate, verified_quote) is None:
                continue
            if self._proven(raw, claim_text, material, game, candidate, allow_infer=allow_infer):
                return candidate
        return None

    def _quote_rescue_note(
        self,
        material: SettleMaterial,
        what: str,
        requested: Any,
        found: Union[SettleSpeechLine, "GameChatLine"],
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

    @staticmethod
    def _checkpoint_fingerprint(template: str, prompt: str) -> str:
        """计算某一步模型输入（模板名 + 用户提示词）的 SHA-256 指纹：输入变化时自动使旧断点失效重跑。"""
        payload = f"{template}\n{prompt}".encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    async def _load_checkpoint_json(
        self,
        live_session_id: int,
        step: str,
        fingerprint: str,
    ) -> Optional[Any]:
        """读取并校验某一步的整理断点；桩仓储未实现或指纹不一致时返回 None 正常调模型。"""
        if not isinstance(self._sessions, BaseRepo):
            return None
        try:
            saved = await self._sessions.get_settle_checkpoint(live_session_id=int(live_session_id), step=step)
        except Exception as exc:  # noqa: BLE001 - 断点读失败不挡正常调模型
            logger.debug(f"场次 {live_session_id} 读取断点 {step} 失败（改为重新调用模型）: {exc}", exc=exc)
            return None
        if saved is None:
            return None
        saved_fp, output_json = saved
        if saved_fp != fingerprint:
            return None
        try:
            loaded = json.loads(output_json)
        except json.JSONDecodeError:
            return None
        logger.info(f"场次 {live_session_id} 下播整理命中 {step} 步断点，跳过重复模型调用")
        return loaded

    async def _save_checkpoint_json(
        self,
        live_session_id: int,
        step: str,
        fingerprint: str,
        payload: Any,
    ) -> None:
        """完成单步模型调用与结构校验后立即带锁落库断点，避免并发写库冲突，异常只记日志不中断后续步骤。"""
        if not isinstance(self._sessions, BaseRepo):
            return
        try:
            # 4 笔提取并发返回时经实例锁串行落断点，防止 SQLite 写事务互锁
            async with self._checkpoint_lock:
                await self._sessions.save_settle_checkpoint(
                    live_session_id=int(live_session_id),
                    step=step,
                    fingerprint=fingerprint,
                    output_json=json.dumps(payload, ensure_ascii=False),
                    saved_at_ms=int(self._clock()),
                )
        except Exception as exc:  # noqa: BLE001 - 断点保存失败不影响当次继续跑完
            logger.warning(f"场次 {live_session_id} 保存断点 {step} 失败: {exc}", exc=exc)

    def _line_of(self, raw: Any, material: SettleMaterial) -> Optional[SettleSpeechLine]:
        """模型给的行号换成台词行；行号缺失或不是本场她的台词时返回 None。"""
        number = _as_line_number(raw)
        if number is None:
            return None
        return material.lines_by_number.get(number)

    @staticmethod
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
        if item.evidence_kind not in ("game_receipt", "player_chat", "operator"):
            return None
        label = CORRECTION_VERDICT_LABELS.get(item.verdict, item.verdict)
        quote_part = f"｜{item.evidence_quote}" if item.evidence_quote else ""
        return f"更正{idx}（{label}）：{item.summary}{quote_part}"

    @staticmethod
    def _evaluate_corrections(
        material: SettleMaterial,
        kept: Sequence[KeptSnapshotLine],
    ) -> Tuple[List[UnregisteredItem], Dict[int, str]]:
        """核对本场每条更正在快照里的去向：针对旧档案行却仍原样保留的记进未登记清单供人工复核。"""
        if not material.corrections:
            return [], {}
        previous_ids = (
            {int(item.line.id) for item in material.previous.lines} if material.previous is not None else set()
        )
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
        self,
        rows: List[Any],
        material: SettleMaterial,
        *,
        rescue_notes: Optional[List[str]] = None,
    ) -> Tuple[List[PendingArchiveLine], List[UnregisteredItem]]:
        """本场新写的档案行的校验：逐字引文 + 至多 8 行；没通过的连同原话进未登记清单。

        挂的游戏与承诺同一口径；挂了游戏的，按那行台词的时刻认是在哪个存档里说的。
        ``lasting`` 只认布尔真值（名字、住处、关系这类稳定的事，快照取舍时先留）。
        触发词与地点由代码核对（见 ``settle_cues``），对不上的丢掉、行照写；地点只给挂了游戏的行。
        替换旧行的新行也走这里，与新事同一个口径。
        ``rescue_notes`` 收行号引错但全场检索兜底救回的留痕（给整理报告），不传就不留。
        """
        written: List[PendingArchiveLine] = []
        missed: List[UnregisteredItem] = []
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
            line = self._line_of(raw.get("line"), material)
            if line is None:
                missed.append(
                    UnregisteredItem(kind="archive", what=title, quote=quote, reason="引用的不是本场她的台词")
                )
                continue
            if not title:
                missed.append(UnregisteredItem(kind="archive", quote=quote, reason="没有标题"))
                continue
            game_name = _game_of(raw.get("game"), material)
            requested_num = _as_line_number(raw.get("line"))
            verified = self._verified_quote(line, quote)
            if verified is None:
                # 行号引错但引文逐字对是模型的常见失误：全场检索兜底时结合游戏记录时间序与所引行号就近选择，
                # 防止同一短语在早先出发预告句里也出现时误抓回早先发言
                prefer_fn: Optional[Callable[[Union[SettleSpeechLine, "GameChatLine"]], bool]] = None
                if game_name is not None and material.game_records and is_done_claim(f"{title} {quote}"):
                    claim_probe = f"{title} {quote}"
                    game_probe = game_name

                    def _prefer_archive_line(
                        cand: Union[SettleSpeechLine, "GameChatLine"],
                        *,
                        raw_item: Dict[str, Any] = raw,
                        probe_text: str = claim_probe,
                        probe_game: str = game_probe,
                    ) -> bool:
                        return isinstance(cand, SettleSpeechLine) and self._proven(
                            raw_item, probe_text, material, probe_game, cand
                        )

                    prefer_fn = _prefer_archive_line
                found = self._quote_found_anywhere(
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
            unverified = game_name is not None and not self._proven(raw, claim_text, material, game_name, line)
            if unverified and game_name is not None:
                # 若模型错把完成说法的引文直接填成了早于事件发生的同文预告行，仅当本场存在更晚且逐字同文、
                # 又能通过游戏记录时间序核验的台词行时自动改挂，既纠正 evidence_chat_id 又避免误标未核实
                later_line = self._later_proven_line(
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
                rescue_notes.append(self._quote_rescue_note(material, title, rescued_requested, line))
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
        return written, missed

    def _validate_commitments(
        self,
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
            line = self._line_of(raw.get("line"), material)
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
            verified = self._verified_quote(line if line is not None else chat, quote)
            if verified is None:
                # 行号引错但引文逐字对是模型的常见失误：全场检索兜底（行宇宙含她在游戏公屏打的行），
                # 后续按实际所在行认对谁、去重
                found = self._quote_found_anywhere(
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
                rescue_notes.append(self._quote_rescue_note(material, what, rescued_requested, line or chat))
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

    @staticmethod
    def _proven(
        raw: Dict[str, Any],
        text: str,
        material: SettleMaterial,
        game: str,
        line: SettleSpeechLine,
        *,
        allow_infer: bool = True,
    ) -> bool:
        """这一条站得住：不是完成说法，或引的游戏记录撑得住它；本场没有游戏记录时无从核对，算站得住。

        执行顺序：显式填写 evidence 时严格按所引编号核对（绝不放行错引未交付或晚于发言的记录）；
        仅在允许兜底（场次档案行）且模型未填 evidence 时，才按实质词元在同游戏且不晚于发言时刻的成功记录里
        兜底核实，同时确保无同期或后续失败记录与之矛盾；旧承诺结案不启用兜底，必须显式引用有效记录编号。
        """
        if not material.game_records or not is_done_claim(text):
            return True
        ref = raw.get("evidence")
        at_ms = int(line.timestamp_ms)
        if _has_value(ref):
            return proof_for(ref, material.game_records, game=game, at_ms=at_ms, claim_text=text) is not None
        if not allow_infer:
            return False
        return infer_proof_for_claim(text, material.game_records, game=game, at_ms=at_ms) is not None

    def _validate_closures(
        self,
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
            line = self._line_of(raw.get("line"), material)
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
            verified = self._verified_quote(line, quote)
            if verified is None:
                # 行号引错但引文逐字对是模型的常见失误：全场检索兜底，优先选满足游戏记录时间序且距所引行号最近的台词行
                closure_prefer: Optional[Callable[[Union[SettleSpeechLine, "GameChatLine"]], bool]] = None
                if game and material.game_records and is_done_claim(quote):
                    closure_game = game

                    def _prefer_closure_line(
                        cand: Union[SettleSpeechLine, "GameChatLine"],
                        *,
                        raw_item: Dict[str, Any] = raw,
                        probe_quote: str = quote,
                        probe_game: str = closure_game,
                    ) -> bool:
                        return isinstance(cand, SettleSpeechLine) and self._proven(
                            raw_item, probe_quote, material, probe_game, cand, allow_infer=False
                        )

                    closure_prefer = _prefer_closure_line
                found = self._quote_found_anywhere(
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
            if game and not self._proven(raw, verified, material, game, line, allow_infer=False):
                later_line = self._later_proven_line(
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
                rescue_notes.append(
                    self._quote_rescue_note(material, f"了结 #{commitment_id}", rescued_requested, line)
                )
            written.append(
                CommitmentClosure(commitment_id=int(commitment_id), close_chat_id=int(line.id), close_quote=verified)
            )
            closed_ids.add(int(commitment_id))
        return written, missed
