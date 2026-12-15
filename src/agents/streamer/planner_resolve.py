"""回复目标解析：reply 调用的点名编号、回应对象与本回合已说台词的解析。

从 planner.py 拆出的回复目标解析簇（ReplyResolver）：use_memory 点名的承诺与
档案行、"这句在回应谁"的判定、嘴部核对退回时的新现场补拉、本回合已说台词合成。
Provider 束沿用 PlannerEnv 原对象传入；玩家条目与本回合线索称呼由 Planner 持有，
经构造器注入只读访问器，方法逻辑与拆分前逐字一致。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from src.agents.streamer.game_timeline import answering_player, sole_speaker_name
from src.agents.streamer.memory.refs import (
    ARCHIVE as MEMORY_REF_ARCHIVE,
    parse_loose as _parse_memory_ref,
)
from src.agents.streamer.memory.render import (
    render_archive_number,
    render_commitment_number,
    render_spoken_archive,
    render_spoken_memory,
)
from src.agents.streamer.plan import assistant_speech_lines
from src.agents.streamer.planner_types import RoundContext
from src.agents.streamer.timeline import PlayerNote
from src.modules.logging import get_logger

if TYPE_CHECKING:
    from src.agents.streamer.planner import PlannerEnv


def _single_memory_ref(raw: Any, *, logger: Any) -> Optional[str]:
    """把 use_memory 收敛成一个编号文本。

    字符串原样返回（空串按没填）；数组只接受一个非空字符串元素——不同服务端
    对 string 参数的回传形态不一致，常见的是一元素数组。多元素、空数组与其他
    类型记日志后按没填处理。
    """
    if isinstance(raw, str):
        text = raw.strip()
        return text or None
    if isinstance(raw, list):
        items = [item for item in raw if isinstance(item, str) and item.strip()]
        if len(items) == 1:
            return str(items[0]).strip()
        if items:
            logger.warning(f"use_memory 传了 {len(items)} 个编号，一次只能点名一条，按没填处理：{raw!r}")
        return None
    if raw is not None:
        logger.warning(f"use_memory 的类型认不出（{type(raw).__name__}），按没填处理：{raw!r}")
    return None


class ReplyResolver:
    """回复目标解析器：reply 工具调用前对点名编号与回应对象的合法性判定与渲染。"""

    def __init__(
        self,
        *,
        env: Optional[PlannerEnv],
        recent_notes_getter: Callable[[], Tuple[PlayerNote, ...]],
        memory_labels_getter: Callable[[], Dict[int, str]],
    ) -> None:
        """装配解析所需的显式依赖；玩家条目与线索称呼由 Planner 持有，经只读访问器注入。"""
        self._recent_speeches_provider = env.recent_speeches_provider if env else None
        self._fresh_context_since = env.fresh_context_since if env else None
        self._commitment_lookup = env.commitment_lookup if env else None
        self._used_archive_ids_provider = env.used_archive_ids_provider if env else None
        self._archive_lookup = env.archive_lookup if env else None
        self._get_recent_player_notes = recent_notes_getter
        self._get_memory_labels = memory_labels_getter
        self.logger = get_logger("Planner")

    @property
    def _recent_player_notes(self) -> Tuple[PlayerNote, ...]:
        """最近几分钟玩家找她的条目（存储在 Planner，此处只读）。"""
        return self._get_recent_player_notes()

    @property
    def _memory_labels(self) -> Dict[int, str]:
        """本回合线索称呼（Planner 每回合在 plan() 入口重算，此处只读）。"""
        return self._get_memory_labels()

    def _collect_speech_history(self, history: Optional[List[Any]]) -> Optional[List[str]]:
        """合成本回合回复器可见的已说台词（历史中的台词 + 实时口头流水里尚未入历史的近期台词）。"""
        base = assistant_speech_lines(history)
        if self._recent_speeches_provider is None:
            return base
        try:
            extra = [str(item).strip() for item in (self._recent_speeches_provider() or ()) if str(item).strip()]
        except Exception as exc:  # noqa: BLE001 - 外部流水异常不挡表达
            self.logger.warning(f"读本场已说台词流水失败，退回历史列表: {exc}", exc=True)
            return base
        if not extra:
            return base
        merged = list(base or [])
        for line in extra:
            if line not in merged[-8:]:
                merged.append(line)
        return merged

    async def _load_fresh_context(self, since_ms: int) -> Dict[str, Any]:
        """拉取本回合开窗后新到达的嘴台词、游戏事件与最新现场说明，附在退回观察里供 Planner 重想。"""
        if self._fresh_context_since is None:
            return {}
        try:
            data = await self._fresh_context_since(since_ms)
            return dict(data) if isinstance(data, dict) else {}
        except Exception as exc:  # noqa: BLE001 - 补拉新现场失败时不阻断退回本身
            self.logger.warning(f"拉取核对最新现场失败: {exc}", exc=True)
            return {}

    async def _resolve_use_memory(self, args: Dict[str, Any], ctx: RoundContext) -> Tuple[str, List[str]]:
        """解析 reply 的 use_memory：编号在本回合名单内才认，渲染成回复器档交回复器。

        返回（回复器档文本, 编号写法列表）。编号不在本回合记忆摘要或本批线索里、取不到那一条、
        或没注入对应查询时一律按没填处理并记日志——点名不打回，最多这句没用上旧事。
        """
        raw = args.get("use_memory")
        ref_text = _single_memory_ref(raw, logger=self.logger)
        if ref_text is None:
            return "", []
        parsed = _parse_memory_ref(ref_text)
        if parsed is None:
            self.logger.warning(f"use_memory 的编号认不出（{ref_text!r}）：只认 约#N / #N / N 与 档#N")
            return "", []
        kind, number = parsed
        if kind == MEMORY_REF_ARCHIVE:
            return await self._resolve_archive_ref(number, ctx)
        commitment_id = number
        if commitment_id not in ctx.memory_ids:
            self.logger.info(f"use_memory 的编号 {commitment_id} 不在本回合记忆摘要或本批线索里，忽略")
            return "", []
        if self._commitment_lookup is None:
            self.logger.debug("未注入承诺查询，use_memory 忽略")
            return "", []
        try:
            commitment = await self._commitment_lookup(commitment_id)
        except Exception as exc:  # noqa: BLE001 - 取不到就当没填，台词照常生成
            self.logger.warning(f"取承诺 {commitment_id} 失败，本轮不用旧事: {exc}", exc=True)
            return "", []
        if commitment is None:
            self.logger.info(f"承诺 {commitment_id} 不在了，use_memory 忽略")
            return "", []
        label = self._memory_labels.get(commitment_id) or "大家"
        spoken = render_spoken_memory(target_label=label, commitment=commitment)
        return spoken, [render_commitment_number(commitment_id)]

    def _repeated_archive_id(self, args: Dict[str, Any]) -> Optional[int]:
        """use_memory 点名的是本场已提过的档案行时返回它的编号，否则 None。

        承诺用上即从记忆摘要撤下，不在这里管；读不到已提过的名单时不拦，最多这一句又提一次。
        """
        if self._used_archive_ids_provider is None:
            return None
        ref_text = _single_memory_ref(args.get("use_memory"), logger=self.logger)
        parsed = _parse_memory_ref(ref_text) if ref_text is not None else None
        if parsed is None or parsed[0] != MEMORY_REF_ARCHIVE:
            return None
        try:
            used = {int(item) for item in self._used_archive_ids_provider() or ()}
        except Exception as exc:
            self.logger.warning(f"读本场已提过的档案行失败（这一句不拦复提）: {exc}", exc=True)
            return None
        return parsed[1] if parsed[1] in used else None

    def _reply_player_name(self, args: Dict[str, Any], ctx: RoundContext) -> str:
        """这句在回应游戏里的哪位玩家（口径见 :func:`answering_player`）；点名对不上时记一笔日志。"""
        written = str(args.get("to_player") or "").strip()
        # 本回合新到的加最近几分钟留着的都认：送礼常在上一窗写入、这一窗才谢
        name = answering_player(
            written, str(args.get("topic_summary") or ""), ctx.player_notes, self._recent_player_notes
        )
        if written and not name:
            self.logger.info(f"to_player 写的「{written}」不在最近找她的玩家里，不填回应对象")
        return name

    def _reply_player_identity(self, to_player: str, answering_player: str, ctx: RoundContext) -> Tuple[str, str]:
        """这句落库时记成在回应哪位玩家，(游戏, UUID)；记不下时两个空串。

        Planner 在 ``to_player`` 点了名、对得上最近找过她的玩家：按他的条目记（她谢送礼的乙，同窗甲在游戏公屏
        开口也记成回应乙，否则她接住乙的那句进不了玩家自述候选）；他的条目认不出是谁（没有 UUID）时不记。
        没点名时，回应的正是本回合唯一在游戏公屏开口的那位才记。
        """
        if not answering_player:
            return "", ""
        if to_player.strip():
            # 最近的条目在后：同名的取最新那条
            for note in reversed((*self._recent_player_notes, *ctx.player_notes)):
                if note.who == answering_player and note.uuid:
                    return note.game, note.uuid
            return "", ""
        if answering_player == sole_speaker_name(ctx.player_notes):
            return ctx.reply_player
        return "", ""

    def _answers_someone(self, line_id: int, answers_viewer: bool, answering_player: str, ctx: RoundContext) -> bool:
        """提过的旧事这一句再接算不算在回人：三种情形任一成立就不退回。

        回的是本场的一条观众弹幕（本回合的，或观众上一窗问、这一窗才回的）；这句在回应游戏里的一位玩家
        （``to_player`` 点名、对得上最近找过她的人，或没点名时话题摘要提到本回合唯一开口的那位——玩家在游戏公屏
        问起旧事、Planner 只在摘要里写了他，退回去她就换话题不答了）；这一条是本回合观众弹幕或玩家开口推上来
        的记忆线索。只是本回合有弹幕、有玩家开口不算：热闹时段几乎每回合都有，按这个放行，冷场时主动复提就拦不住了。
        """
        return answers_viewer or bool(answering_player) or line_id in ctx.asked_archive_ids

    async def _resolve_archive_ref(self, line_id: int, ctx: RoundContext) -> Tuple[str, List[str]]:
        """点名一行档案：在本回合名单里、取得到这一行，台词拿到它的标题（不带编号与原话）。"""
        if line_id not in ctx.archive_ids:
            self.logger.info(f"use_memory 的档案行编号 {line_id} 不在本回合记忆摘要或本批线索里，忽略")
            return "", []
        if self._archive_lookup is None:
            self.logger.debug("未注入档案行查询，use_memory 忽略")
            return "", []
        try:
            line = await self._archive_lookup(line_id)
        except Exception as exc:  # noqa: BLE001 - 取不到就当没填，台词照常生成
            self.logger.warning(f"取档案行 {line_id} 失败，本轮不用旧事: {exc}", exc=True)
            return "", []
        if line is None:
            self.logger.info(f"档案行 {line_id} 不在了，use_memory 忽略")
            return "", []
        spoken = render_spoken_archive(line)
        return (spoken, [render_archive_number(line_id)]) if spoken else ("", [])
