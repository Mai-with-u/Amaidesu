"""下播整理核对"她说做好了"：本场游戏记录里撑得住"做成了"的那几条，以及引用的核对。

她嘴上说"门装好了"不等于游戏里真装好了：游戏那边没交付就停了、或者根本没去做，她照样会说做好了。
整理把这句写成档案里的事实，下一场她就带着一件没发生的事开播，越说越真。所以整理时把本场的游戏记录
编号列给模型——了结了的委派（只有交付了的能作证）、说明这一步做成了的里程碑与上报——档案里写游戏里
做成了什么、了结承诺时说做完了，都要引撑着它的记录（可以引几条，有一条撑得住就算）。模型引了哪条
说了不算，代码核对：引的那条存在、是做成了的、同一个游戏、不晚于她说那句的时候。没核实到的完成说法
照样写进档案，但写成"她说……（游戏记录里没核实到）"、不当事实：她顺手做成却没留下记录的事不会被
悄悄略掉，人审时也看得见；了结承诺不认没核实到的"做完了"，连同原因进整理报告。

记录给全本场的，不截最近几条：长场前半段的完成说法也引得到。条数多时把同一次执行里连续的几步
里程碑并成一行，免得撑爆输入。

本场一条游戏记录都没有时（记录没接上、旧数据、游戏那边一件事都没报），无从核对，不拦。
"""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from typing import Any, List, Optional, Sequence, Set, Tuple

from src.modules.storage.delivery_evidence import (
    UNVERIFIED_MARK,
    counted_receipt,
    has_failed_word,
    mark_unverified,
    result_unconfirmed,
    unproven_status_text,
)
from src.modules.storage.evidence import (
    EvidenceObservation,
    asserted_claim_clauses,
    assess_claim,
    is_negated_at,
    parse_evidence,
)
from src.modules.storage.repos.events import TASK_SUCCEEDED_EVENT
from src.modules.storage.task_summary import split_task_summary

__all__ = [
    "PROOF_GAME_EVENT_TYPES",
    "UNVERIFIED_MARK",
    "CLAIM_HARD_CONFLICT",
    "CLAIM_PROVEN",
    "CLAIM_SOFT_UNPROVEN",
    "GameRecord",
    "game_records",
    "infer_proof_for_claim",
    "infer_proof_outcome",
    "is_done_claim",
    "mark_unverified",
    "proof_for",
    "proof_for_outcome",
    "record_usable_as_evidence",
    "render_records",
    "select_prompt_records",
    "shares_subject",
]

# 完成说法核对的结论分型（``proof_for_outcome`` / ``infer_proof_outcome`` 返回的第二个值）：
# proven        有记录撑住这句说法；
# hard_conflict 硬冲突：数量对不上、引用的记录不存在或不能作证或晚于她那句、回执与说法明确矛盾——
#               终审存疑，复核轮不可翻（"没做成说成做成"的防线）；
# soft_unproven 软性未证实：没引编号，或只是对象名（中文名对英文物品 ID）与动作对不上而数量无冲突——
#               标"待复核"，交复核轮判语义对应。
CLAIM_PROVEN = "proven"
CLAIM_HARD_CONFLICT = "hard_conflict"
CLAIM_SOFT_UNPROVEN = "soft_unproven"

# 下播核验读取 game_events 时只取能作证的进展事件类型，避免高频异常或告警挤掉前半场成功记录
PROOF_GAME_EVENT_TYPES: Tuple[str, ...] = (
    "milestone",
    "report",
    "dimension_changed",
    "item_delivery",
    "inventory_observed",
    TASK_SUCCEEDED_EVENT,
)

# 完成说法：游戏里做成了某件事的说法（搭好了、装上了、拿到了、做完了这类）。前面紧挨着"没、未、不、别"的
# 是没做成（"还没烤完""没装好"），或前面紧挨着打算/准备/听说等非已成陈述的，不算
_DONE_CLAIM = re.compile(
    r"(?:做|盖|搭|建|装|修|弄|种|铺|围|造|摆|放|点|挖|砌|封|补|烤|拼|画|配|收拾|整理|布置|备|堆|垒|架|焊|刷|插|挂"
    r"|接|连|炼|熔|煮|炒|绑|圈|驯|立|设|定|改|换)好"
    r"|(?:做|合成|造|炼|打造)出"
    r"|(?:做|盖|搭|建|装|修|弄|种|铺|围|造|挖|砌|补|烤|炸|拆|砍|采|收|搬|清|填|堆|插|挂|炼|熔|煮|收拾|整理)完"
    r"|(?:凑|攒|配|摆|收|备)齐"
    r"|(?:挖|拿|找|采|收集|买|换|抓|钓|捡|弄|改|设|移)到"
    r"|(?:装|安|点|种|盖|铺|围|挂|插)上了"
    r"|种下|立起来|烤干|搞定|完成|到手|落成|竣工|做成|完工|出货"
    r"|修复|修通|通电|通水|接通|连通|通网|建成|搭起|建起|装起|立起|铺起"
    r"|拍好|拍完|拍下|拍到|拍摄|发布|送到|送达|送进|送去|发群|发到群|发进群|发去群|发完"
    r"|出炉|出钢|出粉|产出|炼出|烧出|压出|制出"
    r"|补齐|补满|装满|填满|放满|摆满|全齐|到齐|齐了|拆净|拆光|清空|归位|就位|到位|搬去|搬进|搬到"
    r"|(?:背包|身上|库存|手里|手头|持有)[^，。；！？]{0,12}(?:有|还剩|存着)"
    r"|(?:有|还剩)\s*(?:[0-9]+|[一二三四五六七八九十两]+)\s*[个件块份条把枚张本根颗只]"
    r"|还清|付清|交清|还完"
    r"|(?:炼|烧|做|造|挖|采|砍|种|收|搬|建|搭|修|装|放|烤|煮|钓|抓|拿|取|存)了?(?:[0-9一二三四五六七八九十两]+)[个件块份条把只根张座]"
)
_CLAUSE_BREAKS = "，。！？；,.!?;:：\n"
# 非已成事实的计划、未然或转述前导词：紧邻完成词前出现时不视为“宣称已完成”
_NON_DONE_PREFIXES: Tuple[str, ...] = (
    "打算",
    "准备",
    "计划",
    "想要",
    "快要",
    "即将",
    "等会儿",
    "待会儿",
    "听说",
    "后再",
    "回头",
    "下次",
    "明天",
    "之后再",
    "还要",
    "需要",
    "再炼",
    "再做",
    "再拍",
    "再去",
    "再试",
    "再补",
    "再修",
    "再查",
    "再看",
    "再收",
    "再挖",
    "再建",
    "再搭",
)
# 部分完成、产量为 0 或结果未知的记录不能证明完成说法（判据见 delivery_evidence.result_unconfirmed，跨包共用）
# 连续同文单步完成记录合并窗口（毫秒）：3 分钟内连续多次相同完成摘要折叠为一条“共 N 次”
_CONSECUTIVE_DEDUP_WINDOW_MS = 3 * 60 * 1000
# 兜底语义核对清洗前剥离的宽泛地标、修饰前缀、通用动作与记录模板短语（按长短降序编译，避免靠宽泛前缀穿透匹配）
_STRIP_PHRASES: Tuple[str, ...] = tuple(
    sorted(
        (
            "停了但没交付结果",
            "游戏那边没交付",
            "做到哪不确定",
            "她认定做完了",
            "停了没交付",
            "被重启打断",
            "不能作证",
            "能推能关",
            "能开能关",
            "主世界",
            "全自动",
            "自动化",
            "一整套",
            "下界",
            "末地",
            "营地",
            "基地",
            "家里",
            "房间",
            "屋里",
            "门口",
            "门外",
            "门前",
            "门后",
            "门边",
            "出门",
            "进门",
            "附近",
            "河边",
            "海边",
            "山上",
            "地下",
            "后院",
            "旁边",
            "上面",
            "下面",
            "里面",
            "外面",
            "这边",
            "那边",
            "这里",
            "那里",
            "地方",
            "世界",
            "一楼",
            "二楼",
            "三楼",
            "动力",
            "自动",
            "机械",
            "工作",
            "系统",
            "全套",
            "全部",
            "全都",
            "一堆",
            "一批",
            "一些",
            "几个",
            "几块",
            "几条",
            "一根",
            "一条",
            "一块",
            "一座",
            "一排",
            "一个",
            "一把",
            "一只",
            "一扇",
            "已经",
            "今天",
            "刚才",
            "终于",
            "东西",
            "这个",
            "那个",
            "游戏",
            "玩家",
            "大家",
            "我们",
            "自己",
            "一下",
            "然后",
            "现在",
            "可以",
            "开始",
            "运行",
            "使用",
            "成功",
            "完成",
            "搞定",
            "做完",
            "做好",
            "拿到",
            "找到",
            "弄好",
            "装好",
            "修好",
            "放好",
            "交付",
            "委派",
            "记录",
            "她说",
            "起来",
            "出来",
            "进入",
            "来到",
            "回到",
            "跑通",
            "压出",
            "放入",
            "放进",
            "取出",
            "扔出",
            "存进",
            "塞进",
            "摆在",
            "放在",
            "装上",
            "拿了",
            "给了",
            "还给",
            "好了",
            "完了",
            "到了",
            "上了",
            "去了",
            "回来",
            "直接",
            "就是",
            "也把",
        ),
        key=len,
        reverse=True,
    )
)
_STRIP_PHRASES_RE = re.compile("|".join(re.escape(phrase) for phrase in _STRIP_PHRASES))
# 清洗后用于切分短句的纯语气词与功能助词（不跨词误伤常见物品名）
_PARTICLE_SPLIT_RE = re.compile(r"[的了啦啊呢呀哦嘛也都]")
# 仅在中文词段开头剥离的介词/连词（保留结尾如“火把”中的“把”）
_LEADING_FUNC_RE = re.compile(r"^[把被给在往从对和与跟]+")
# 短完成声明（如“门装好啦”“床摆好了”“树砍完了”）缺失双字实词时允许兜底识别的单字核心物词
_SINGLE_CHAR_OBJECT_NOUNS: frozenset[str] = frozenset(
    "门床树花桥墙路船车炉箱桶剑镐斧锹弓箭鱼牛羊猪鸡猫狗狼马田屋塔井灯矿铁金铜煤石木沙土水书蛋肉药钟梯窗"
)
_CJK_ANY_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM_RUN_RE = re.compile(r"[a-z0-9_]{2,}", re.IGNORECASE)
# 状态生效类（重生点/传送家点）核验门槛：声明断言重生点或传送家点变化时，游戏记录须体现实际生效
# （如躺下/睡眠/重生点刷新/家点设置），绝不因仅放置床铺而误判为重生点已变更
_RESPAWN_STATE_CLAIM_RE = re.compile(r"重生点|复活点|出生点|sethome|家点|传送点", re.IGNORECASE)
_RESPAWN_STATE_PROOF_RE = re.compile(r"重生|复活|出生|躺下|睡|入睡|sethome|家点|传送点|绑定", re.IGNORECASE)

# 记录超过这么多条时，同一次执行里连续的几步里程碑并成一行（第 54、58 场各四五十条，不用并）；
# 每步只留这么多字。不截条数：截掉的是长场前半段，那时说的"做好了"就引不到记录、被误判成没核实到
_FOLD_AFTER = 100
_STEP_CHARS = 30
_STEP_HEAD = re.compile(r"^第\s*(\d+)\s*步")
# 步骤括号里包含动作名和打算做的事，括号外才是执行结果。
_STEP_PLAN = re.compile(r"^(第\s*\d+\s*步)（.*?）[，：]")
_PRODUCT = re.compile(
    r"(?:烧成|做成|制成|做出|炼成|合成)\s*(?:[0-9一二三四五六七八九十两]+\s*[个件块份条把]\s*)?([\u4e00-\u9fff]{2,})[。！？ ]*$"
)
_ITEM_ID = re.compile(r"[a-z][a-z0-9_.-]*:[a-z0-9_./-]+")
_QUANTITY = re.compile(r"([0-9一二三四五六七八九十两]+)\s*[个件块份条把枚张本]")
_DIGITS = str.maketrans("一二三四五六七八九两", "1234567892")


def _quantity(value: str) -> str:
    """把常用的中文两位数转为与实得回执相同的数字。"""
    tens, sep, units = value.translate(_DIGITS).partition("十")
    return (tens or "1") + (units or "0") if sep else tens


# 并成一行时去掉的工具名（"maicraft:obtain，"）与物品 ID 前缀，只留这一步做了什么
_STEP_NOISE = re.compile(r"maicraft:[a-z_]+，?|minecraft:")
_RECORD_TEXT_CHARS = 50
_INSTRUCTION_CHARS = 24
# 记录时刻允许比她那句晚一点：上报落库与台词落库各走各的，同一刻发生的两件事时刻会差几十秒
_LATE_SLACK_MS = 2 * 60 * 1000
_RECORD_REF = re.compile(r"(?:记录)?#?(\d+)")
# evidence 里几个编号之间的分隔（"记录#3、记录#5""#3 #5"），也可以是 JSON 列表
_REF_SPLIT = re.compile(r"[、,，;；/\s]+|和|与|及")


@dataclass(frozen=True)
class GameRecord:
    """一条本场游戏记录：编号、哪个游戏、什么时候、什么记录、写的什么、能不能撑"做成了"。

    几步并成一行时 ``at_ms`` 是第一步的时刻（核对"不晚于她那句"按它），``until_ms`` 是最后一步的；
    单条记录 ``until_ms`` 为 0。
    """

    number: int
    game: str
    at_ms: int
    kind: str
    text: str
    proves: bool
    until_ms: int = 0
    purpose: str = ""
    save_id: str = ""
    # 回执正文解析出的结构化动作；认不出时为空，仍按原来的实词核对
    observations: Tuple[EvidenceObservation, ...] = ()

    @property
    def result(self) -> str:
        """能逐字引用的实际回执，排除委派要求与步骤中夹带的目的。"""
        if self.kind == "委派" and self.proves:
            return self.text.partition("交付了：")[2]
        return _STEP_PLAN.sub("", self.text)

    def _claimed_count(self, claim: str, obtained: int) -> int:
        """实得回执同时给出持有总量时，只把明确的累计说法与总量比较。"""
        total = re.search(r"身上现在有\s*(\d+)\s*个", self.result)
        if total and re.search(r"凑齐|总共|一共|总计|身上(?:现在)?有", claim) and "这次" not in claim:
            return int(total[1])
        return obtained

    def receipt_matches(self, claim: str) -> bool | None:
        """无实得数量可比时返回 None。明确冲突的数量或物品不能靠相似文字补证。"""
        receipt = counted_receipt(self.result)
        if not receipt:
            return None
        count, item = receipt
        quantities = {_quantity(n) for n in _QUANTITY.findall(claim)}
        if quantities and quantities != {str(self._claimed_count(claim, count))}:
            return False
        ids = set(_ITEM_ID.findall(claim))
        if ids:
            return ids == {item}
        if item in claim:
            return True
        if not quantities:
            return None
        # 只有完成的转换步骤可以借助目的识别产物，取到一部分原料不能证明后续加工。
        product = _PRODUCT.search(self.purpose)
        return bool(self.kind == "完成" and ":" in item and is_done_claim(claim) and product and product[1] in claim)

    def receipt_quantity_conflicts(self, claim: str) -> bool:
        """声明报了数量而本条回执的对应数量与之不同：数量冲突，复核轮也不可翻。

        只比数量、不比物品：物品名对不上（中文名对英文 ID）是复核轮判的软性未证实，不算冲突。
        回执没有可数的实得动作、或声明没报数量时，无从比，返回 False。
        """
        receipt = counted_receipt(self.result)
        if not receipt:
            return False
        count, _item = receipt
        quantities = {_quantity(n) for n in _QUANTITY.findall(claim)}
        return bool(quantities) and quantities != {str(self._claimed_count(claim, count))}


def is_done_claim(text: str) -> bool:
    """这段话里有没有"游戏里做成了某件事"的说法；同一分句前有否定或未然/计划/转述词的不算。"""
    for clause in asserted_claim_clauses(str(text or "")):
        for match in _DONE_CLAIM.finditer(clause):
            if is_negated_at(clause, match.start()):
                continue
            # 计划、转述分句已由 asserted_claim_clauses 排除；同一分句内紧邻的未然前缀仍按原口径排除
            clause_before = clause[: match.start()]
            if any(prefix in clause_before for prefix in _NON_DONE_PREFIXES):
                continue
            return True
    return False


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else f"{flat[:limit]}…"


def game_records(events: Sequence[Any], delegations: Sequence[Any]) -> List[GameRecord]:
    """本场的里程碑、上报与了结了的委派 → 按时刻排好、编了号的游戏记录（全本场，不截条数）。

    委派只有交付了的（``succeeded``）能作证，其余终态照列、标明不能作证：模型看得到这件事没做成，
    就不会把她嘴上的"做好了"写成事实。还没了结的委派不列。里程碑与上报写着没做成的不列。
    超过 :data:`_FOLD_AFTER` 条时，同一次执行里连续的几步里程碑并成一行。
    """
    staged: List[_Staged] = []
    for delegation in delegations:
        status = str(getattr(delegation, "status", "") or "")
        if status in ("", "accepted"):
            continue
        what = _clip(getattr(delegation, "instruction", "") or "（指令没记下）", _INSTRUCTION_CHARS)
        if status == "succeeded":
            summary = str(getattr(delegation, "summary", "") or "").strip()
            summary = summary.removeprefix("delivery:").strip()
            text = f"委派「{what}」交付了：{_clip(summary, _RECORD_TEXT_CHARS)}" if summary else f"委派「{what}」交付了"
        else:
            text = f"委派「{what}」{unproven_status_text(status)}，不能作证"
        at_ms = int(getattr(delegation, "ended_ms", 0) or 0)
        parsed = parse_evidence(summary if status == "succeeded" else text, event_type="delegation")
        if status == "succeeded" and not parsed:
            parsed = (EvidenceObservation(action="complete", raw=summary),)
        staged.append(
            _Staged(
                at_ms,
                str(getattr(delegation, "game", "") or ""),
                "委派",
                text,
                status == "succeeded",
                observations=parsed,
            )
        )
    for event in events:
        # 里程碑、阶段上报、跨维度迁移、物品交付与单步任务终态成功均可作为游戏内完成说法的核实证源
        kind = {
            "milestone": "里程碑",
            "report": "上报",
            "dimension_changed": "跨维度",
            "item_delivery": "交付",
            "inventory_observed": "自身读数",
            TASK_SUCCEEDED_EVENT: "完成",
        }.get(str(getattr(event, "event_type", "") or ""))
        message = " ".join(str(getattr(event, "message", "") or "").split())
        purpose = ""
        if kind == "完成":
            message, purpose = split_task_summary(message)
        elif kind == "里程碑":
            if "只做了一半：" in message:
                purpose, _, message = message.partition("只做了一半：")
            else:
                message = _STEP_PLAN.sub(r"\1，", message)
        if kind is None or not message or has_failed_word(message):
            continue
        # 只做了一半、部分拿到或产量为 0 的回执不是完成证据；保留原文并明确标注，供模型识别失败与矛盾
        proven = not result_unconfirmed(message)
        at_ms = int(getattr(event, "timestamp_ms", 0) or 0)
        staged.append(
            _Staged(
                at_ms,
                str(getattr(event, "game", "") or ""),
                kind,
                message,
                proven,
                purpose=purpose,
                save_id=str(getattr(event, "save_id", "") or ""),
                observations=parse_evidence(
                    message,
                    event_type=str(getattr(event, "event_type", "") or ""),
                    purpose=purpose,
                ),
            )
        )
    staged.sort(key=lambda item: item.at_ms)
    staged = _dedupe_consecutive_completions(staged)
    if len(staged) > _FOLD_AFTER:
        staged = _fold_steps(staged)
    records: List[GameRecord] = []
    for index, item in enumerate(staged, start=1):
        text = item.text if item.until_ms else _clip(item.text, _RECORD_TEXT_CHARS)
        # 截断后也要保留“不能作证”标记，避免模型把部分完成或零产出回执当成完成依据
        if not item.proves and "不能作证" not in text:
            text = f"{text}（不能作证）"
        records.append(
            GameRecord(
                number=index,
                game=item.game,
                at_ms=item.at_ms,
                kind=item.kind,
                text=text,
                proves=item.proves,
                until_ms=item.until_ms,
                purpose=item.purpose,
                save_id=item.save_id,
                observations=item.observations,
            )
        )
    return records


@dataclass(frozen=True)
class _Staged:
    """编号前的一条记录（并步时 ``until_ms`` 记最后一步的时刻）。"""

    at_ms: int
    game: str
    kind: str
    text: str
    proves: bool
    until_ms: int = 0
    purpose: str = ""
    save_id: str = ""
    observations: Tuple[EvidenceObservation, ...] = ()


def _dedupe_consecutive_completions(staged: Sequence[_Staged]) -> List[_Staged]:
    """将短窗内连续重复的同类同文单步“完成”记录折叠为一条“……（共 N 次）”，防止重复动作刷屏占满记录表。"""
    result: List[_Staged] = []
    idx = 0
    total = len(staged)
    while idx < total:
        current = staged[idx]
        if current.kind != "完成":
            result.append(current)
            idx += 1
            continue
        end = idx
        while (
            end + 1 < total
            and staged[end + 1].kind == "完成"
            and staged[end + 1].game == current.game
            and staged[end + 1].save_id == current.save_id
            and staged[end + 1].purpose == current.purpose
            and staged[end + 1].text == current.text
            and staged[end + 1].at_ms - staged[end].at_ms <= _CONSECUTIVE_DEDUP_WINDOW_MS
        ):
            end += 1
        count = end - idx + 1
        if count == 1:
            result.append(current)
        else:
            clipped = _clip(current.text, _RECORD_TEXT_CHARS)
            result.append(
                _Staged(
                    at_ms=current.at_ms,
                    game=current.game,
                    kind=current.kind,
                    text=f"{clipped}（共 {count} 次）",
                    proves=current.proves,
                    until_ms=staged[end].at_ms,
                    purpose=current.purpose,
                    save_id=current.save_id,
                )
            )
        idx = end + 1
    return result


def _fold_steps(staged: Sequence[_Staged]) -> List[_Staged]:
    """同一次执行里连续的几步里程碑（"第 1 步""第 2 步"……中间没夹别的记录）并成一行。

    步号往上走就算同一次执行；又从小号开始、换了游戏、中间夹了上报或委派，就是另一次。
    并成的一行时刻取第一步（核对按它，宽一点：同一次执行几步之间只差几分钟），每步只留做了什么。
    """
    folded: List[_Staged] = []
    run: List[Tuple[int, _Staged]] = []

    def flush() -> None:
        if len(run) == 1:
            folded.append(run[0][1])
        elif run:
            steps = "；".join(_clip(_STEP_NOISE.sub("", item.text), _STEP_CHARS) for _, item in run)
            first, last = run[0][1], run[-1][1]
            folded.append(
                _Staged(
                    first.at_ms,
                    first.game,
                    "里程碑",
                    f"连续 {len(run)} 步：{steps}",
                    True,
                    last.at_ms,
                    save_id=first.save_id,
                )
            )
        run.clear()

    for item in staged:
        step = _STEP_HEAD.match(item.text) if item.kind == "里程碑" else None
        if step is None:
            flush()
            folded.append(item)
            continue
        number = int(step.group(1))
        if run and (number <= run[-1][0] or item.game != run[-1][1].game or item.save_id != run[-1][1].save_id):
            flush()
        run.append((number, item))
    flush()
    return folded


def _clock(at_ms: int) -> str:
    return datetime.fromtimestamp(max(0, at_ms) / 1000).strftime("%H:%M")


def select_prompt_records(
    records: Sequence[GameRecord], speech_times_ms: Sequence[int], *, limit: int = 500
) -> list[GameRecord]:
    """本地保留整场证据。提示按时间分段，优先保留交付和紧邻发言之前的结果，沿用原编号。"""
    if len(records) <= limit:
        return list(records)
    times = sorted(speech_times_ms)

    def priority(record: GameRecord) -> tuple[bool, int, int]:
        end = record.until_ms or record.at_ms
        index = bisect_left(times, end)
        distance = times[index] - end if index < len(times) else 2**63
        return (record.kind not in {"交付", "委派"}, distance, -end)

    # 等量分段覆盖首尾，避免高频操作占掉整场的材料。保留所有交付后再补足其余名额。
    chosen = {r.number for r in sorted(records, key=priority)[:limit] if r.kind in {"交付", "委派"}}
    rest = [r for r in records if r.number not in chosen]
    slots = limit - len(chosen)
    for i in range(slots):
        group = rest[i * len(rest) // slots : (i + 1) * len(rest) // slots]
        chosen.add(min(group, key=priority).number)
    return [r for r in records if r.number in chosen]


def render_records(records: Sequence[GameRecord]) -> str:
    """给模型看的【游戏记录】一段；没有记录时为空串（整段省略）。"""
    if not records:
        return ""
    lines = []
    for record in records:
        when = _clock(record.at_ms)
        if record.until_ms and _clock(record.until_ms) != when:
            when = f"{when}–{_clock(record.until_ms)}"
        label = "单步结果" if record.kind == "完成" else record.kind
        context = f"（目的：{_clip(record.purpose, _INSTRUCTION_CHARS)}）" if record.purpose else ""
        lines.append(f"- 记录#{record.number} {when} {record.game} {label}：{record.text}{context}")
    return "【游戏记录（写游戏里做成了什么、了结时说做完了，都要引这里的编号）】\n" + "\n".join(lines)


def _record_numbers(ref: Any) -> List[int]:
    """evidence 里引的编号：一个（"记录#12"）、几个（"记录#12、记录#15"）或 JSON 列表；认不出的那截不算。"""
    if ref is None:
        return []
    parts = [str(item) for item in ref] if isinstance(ref, (list, tuple)) else _REF_SPLIT.split(str(ref))
    numbers: List[int] = []
    for part in parts:
        match = _RECORD_REF.fullmatch(part.strip())
        if match is not None:
            numbers.append(int(match.group(1)))
    return numbers


# 剥离功能字/泛后缀/方位词/量词/泛动词，防“麦子/箱子”共享“子”这类弱字造成风马牛不相及的误匹配
_WEAK_OVERLAP_CHARS: frozenset[str] = frozenset(
    "的了着过是在有和与把被给往从对子头儿个块张根条本件次下上前后左右里外东西南北"
    "新旧大小好坏多高长快慢进出开关来去打做弄搞装放拿取收找看试成完到用行通走跑停掉死全总"
    "一二三四五六七八九十两几半都又还也已刚先再就真挺很太正可要会能想该让别没不无非这那我你他她它"
    "自们地得处边面点区物品堆些"
)


def _substantive_cjk_chars(runs: Sequence[str]) -> Set[str]:
    """提取中文词段里排除弱功能字与泛动词后的实质汉字集合，供同词素改写比对。"""
    return {ch for run in runs for ch in run if ch not in _WEAK_OVERLAP_CHARS}


def shares_subject(claim: str, evidence: str) -> bool:
    """取代会使旧行退出使用，至少要在引文里找到同一项实质内容。"""
    _, tokens, _, nouns = _extract_proof_features(claim)
    _, other, runs, _ = _extract_proof_features(evidence)
    return any(_substantive_cjk_chars([word]) or _ALNUM_RUN_RE.fullmatch(word) for word in tokens & other) or any(
        run.endswith(noun) for noun in nouns for run in runs
    )


def proof_for(
    ref: Any,
    records: Sequence[GameRecord],
    *,
    game: Optional[str],
    at_ms: int,
    claim_text: str = "",
) -> Optional[GameRecord]:
    """模型引的记录里有没有一条撑得住这句完成说法（分型结论见 :func:`proof_for_outcome`）。"""
    return proof_for_outcome(ref, records, game=game, at_ms=at_ms, claim_text=claim_text)[0]


def proof_for_outcome(
    ref: Any,
    records: Sequence[GameRecord],
    *,
    game: Optional[str],
    at_ms: int,
    claim_text: str = "",
) -> Tuple[Optional[GameRecord], str]:
    """模型引的记录里有没有一条撑得住这句完成说法：存在、能作证、同一个游戏、不晚于她那句（容两分钟）。

    当提供 ``claim_text`` 且其断言重生点或传送家点变更时，所引记录还须包含实际生效证据
    （如躺下/睡眠/重生点刷新/家点设置），防止仅放床的记录被显式引用来证明“换了重生点”。
    引了几条时有一条撑得住就算；都撑不住时返回 (None, 分型)：引用的记录不存在、不能作证、
    挂错游戏、晚于她那句、数量对不上或回执与说法明确矛盾按硬冲突（终审存疑，复核轮不可翻）；
    只是没引对对象名或回执对象名核对不上按软性未证实（可交复核轮）。
    """
    verdict = CLAIM_SOFT_UNPROVEN
    requires_respawn_activation = bool(claim_text and _RESPAWN_STATE_CLAIM_RE.search(claim_text))
    claim_units, claim_tokens, claim_cjk_runs, claim_single_nouns = (
        _extract_proof_features(claim_text, game=game) if claim_text else ([], set(), [], set())
    )
    claim_morphemes = _substantive_cjk_chars(claim_cjk_runs) if claim_cjk_runs else set()
    requires_topic_overlap = bool(claim_units or claim_single_nouns)
    by_number = {record.number: record for record in records}
    for number in _record_numbers(ref):
        record = by_number.get(number)
        if record is None or not record.proves:
            # 引用的编号本场没有，或那条记录写着没做成/不能作证：都是明确的错引，不可翻
            verdict = CLAIM_HARD_CONFLICT
            continue
        if game and record.game and record.game.lower() != game.lower():
            verdict = CLAIM_HARD_CONFLICT
            continue
        if record.at_ms > at_ms + _LATE_SLACK_MS:
            verdict = CLAIM_HARD_CONFLICT
            continue
        if requires_respawn_activation and not _RESPAWN_STATE_PROOF_RE.search(record.result):
            verdict = CLAIM_HARD_CONFLICT
            continue
        # 回执能解析成结构化观察时，先按动作/对象/数量核对；一致则不必再要求中文实词与英文物品 ID 逐字重合
        if claim_text and record.observations:
            assessment = assess_claim(
                claim_text,
                record.observations,
                raw_text=record.result,
                purpose=record.purpose,
            )
            if assessment is not None:
                if assessment.status == "confirmed":
                    return record, CLAIM_PROVEN
                if assessment.status == "contradicted":
                    verdict = CLAIM_HARD_CONFLICT
                    continue
                # 对象名核对不上（中文名对英文 ID）先按软性处理，但被引回执的实得数量与声明
                # 明确不同时仍是硬冲突——数量不符连复核轮也不可翻，不能被"对象名未证"短路
                if record.receipt_quantity_conflicts(claim_text):
                    verdict = CLAIM_HARD_CONFLICT
                continue
        if requires_topic_overlap:
            receipt = record.receipt_matches(claim_text)
            if receipt is False:
                # 数量与物品的冲突已由结构化通道与数量专项检查判定；这里的 False 是"数量吻合
                # 但物品确认不了"或别的形态，只说明这条记录撑不住，不当硬冲突信号
                continue
            # 显式引用的记录也要与声明在实词骨架、核心物词或去弱词素汉字上有最低重合，拦截风马牛不相及的误引
            _rec_units, rec_tokens, rec_cjk_runs, _rec_single = _extract_proof_features(record.result, game=game)
            token_hit = bool(claim_tokens & rec_tokens)
            single_hit = bool(
                claim_single_nouns
                and any(any(run.endswith(noun) for run in rec_cjk_runs) for noun in claim_single_nouns)
            )
            # 允许“麦子收完”对“麦田收完了”这类共享实质汉字的近义改写；声明含标题与原话，
            # 不能按整句实质字数量再设门限，否则会把合法短句一并拦掉；数量冲突、未确认回执与证明力检查在前面已拦住错误引用
            morpheme_hit = bool(claim_morphemes & _substantive_cjk_chars(rec_cjk_runs))
            if not token_hit and not single_hit and not morpheme_hit and not receipt:
                # 词法无交集但数量并无冲突：按软性未证实处理，复核轮判对象是不是同一个
                continue
        return record, CLAIM_PROVEN
    return None, verdict


def _clean_for_proof(text: str, *, game: Optional[str] = None) -> str:
    """剥离游戏名、完成动词、宽泛地标/修饰前缀与语气助词，保留可用于事实指向比对的实词骨架。"""
    cleaned = _DONE_CLAIM.sub(" ", str(text or ""))
    if game:
        cleaned = re.sub(re.escape(game), " ", cleaned, flags=re.IGNORECASE)
    cleaned = _STRIP_PHRASES_RE.sub(" ", cleaned)
    cleaned = _PARTICLE_SPLIT_RE.sub(" ", cleaned)
    return cleaned


def _extract_proof_features(
    text: str, *, game: Optional[str] = None
) -> Tuple[List[frozenset[str]], Set[str], List[str], Set[str]]:
    """从文本抽取实质比对特征：(去重实词单元列表, 全部双字/字母词元, 中文词段列表, 候选单字核心物词)。

    先清洗宽泛前缀与助词，再对每个中文词段剥离句首介词并切片为双字词元；
    当声明不含多字实词时（如“门装好啦”），回退到受控单字物词集合，并与记录词段末尾中心语比对，
    避免被“门口”“鱼竿”等非中心语复合词误匹配。
    """
    cleaned = _clean_for_proof(text, game=game)
    raw_units: List[frozenset[str]] = []
    all_tokens: Set[str] = set()
    cjk_runs: List[str] = []
    single_nouns: Set[str] = set()

    for match in _CJK_ANY_RUN_RE.finditer(cleaned):
        run = match.group(0)
        if len(run) >= 2:
            stripped = _LEADING_FUNC_RE.sub("", run)
            if stripped:
                run = stripped
        if not run:
            continue
        cjk_runs.append(run)
        if len(run) == 1:
            if run in _SINGLE_CHAR_OBJECT_NOUNS:
                single_nouns.add(run)
            continue
        unit_tokens = frozenset(run[pos : pos + 2] for pos in range(len(run) - 1))
        if unit_tokens:
            raw_units.append(unit_tokens)
            all_tokens.update(unit_tokens)

    for match in _ALNUM_RUN_RE.finditer(cleaned):
        word = match.group(0).lower()
        unit_tokens = frozenset({word})
        raw_units.append(unit_tokens)
        all_tokens.add(word)

    # 合并重复或被更完整实词覆盖的子单元（如标题写“木桥”、原话写“北岸木桥”时不重复计两份）
    unique_units: List[frozenset[str]] = []
    for unit in sorted(set(raw_units), key=len, reverse=True):
        if any(unit.issubset(existing) for existing in unique_units):
            continue
        unique_units.append(unit)
    return unique_units, all_tokens, cjk_runs, single_nouns


def _match_record_score(
    claim_units: Sequence[frozenset[str]],
    claim_tokens: Set[str],
    claim_single_nouns: Set[str],
    rec_tokens: Set[str],
    rec_cjk_runs: Sequence[str],
) -> Tuple[int, int]:
    """评估单条记录与声明的实质重合度；不满足门槛返回 (0, 0)。

    判定规则：
    - 多字实词声明：
      - 仅 1 个实词单元时，若该单元含 >= 3 个双字词元（4 字及以上长名词如“要塞刷怪笼”），至少命中 2 个双字词元；
        否则至少命中 1 个双字词元（如“鳕鱼”“正门”）。
      - 含 >= 2 个实词单元时，至少命中 2 个双字/字母词元，且至少覆盖声明半数实词单元，防止单点重合放行吹牛。
    - 无多字实词的短声明（如“门装好啦”“床摆好了”）：
      - 仅当声明中的全部单字核心物词均命中记录的独立单字或词段中心语尾字（如“正门”“木床”“橡树”）时才算命中。
    """
    if claim_units:
        overlap = len(claim_tokens & rec_tokens)
        if overlap <= 0:
            return (0, 0)
        hit_units = sum(1 for unit in claim_units if unit & rec_tokens)
        if len(claim_units) == 1:
            min_overlap = 2 if len(claim_tokens) >= 3 else 1
            if overlap < min_overlap:
                return (0, 0)
            return (hit_units, overlap)
        if overlap < 2 or hit_units * 2 < len(claim_units):
            return (0, 0)
        return (hit_units, overlap)

    if not claim_single_nouns:
        return (0, 0)
    matched = sum(1 for noun in claim_single_nouns if any(run.endswith(noun) for run in rec_cjk_runs))
    if matched < len(claim_single_nouns):
        return (0, 0)
    return (matched, matched)


def infer_proof_for_claim(
    text: str,
    records: Sequence[GameRecord],
    *,
    game: Optional[str],
    at_ms: int,
) -> Optional[GameRecord]:
    """当模型漏填 evidence 时按实质重合度兜底匹配对应证据（分型结论见 :func:`infer_proof_outcome`）。"""
    return infer_proof_outcome(text, records, game=game, at_ms=at_ms)[0]


def infer_proof_outcome(
    text: str,
    records: Sequence[GameRecord],
    *,
    game: Optional[str],
    at_ms: int,
) -> Tuple[Optional[GameRecord], str]:
    """当模型漏填 evidence 时，按时间与实质重合度从可作证游戏记录里兜底匹配对应证据。

    触发条件：仅在场次档案校验且模型未显式填写 ``evidence`` 时调用（绝不绕过显式指向失败/超时记录的错误引用，
    也不用于旧承诺结案）。
    执行顺序：提取声明实词单元与兜底单字核心物词 -> 筛同游戏且不晚于发言时刻（容两分钟）的记录
    -> 对可作证记录与失败记录采用同一实词门槛评分 -> 挑覆盖最高者并确认同期或之后无指向同一事项的失败矛盾记录。
    都没匹配上时返回 (None, 分型)：有记录的实得数量与声明对不上、或存在指向同一事项的失败矛盾记录按硬冲突
    （终审存疑，复核轮不可翻）；只是词法找不到交集按软性未证实（可交复核轮）。
    """
    verdict = CLAIM_SOFT_UNPROVEN
    claim_units, claim_tokens, _, claim_single_nouns = _extract_proof_features(text, game=game)
    if not claim_units and not claim_single_nouns:
        return None, verdict
    requires_respawn_activation = bool(_RESPAWN_STATE_CLAIM_RE.search(text or ""))
    deadline = at_ms + _LATE_SLACK_MS
    best: Optional[Tuple[int, int, int, GameRecord]] = None
    contradiction_times: List[int] = []
    for record in records:
        if game and record.game and record.game.lower() != game.lower():
            continue
        if record.at_ms > deadline:
            continue
        if requires_respawn_activation and record.proves and not _RESPAWN_STATE_PROOF_RE.search(record.result):
            # 仅放置设施（如摆下床铺）不能兜底证明重生点或传送家点状态已生效
            continue
        structured_confirmed = False
        if record.proves and record.observations:
            assessment = assess_claim(
                text,
                record.observations,
                raw_text=record.result,
                purpose=record.purpose,
            )
            if assessment is not None:
                if assessment.status == "confirmed":
                    structured_confirmed = True
                elif assessment.status == "contradicted":
                    verdict = CLAIM_HARD_CONFLICT
                    continue
                else:
                    # 对象名核对不上（中文名对英文 ID）按软性处理，交复核轮判；
                    # 兜底是拿全场的记录试匹配，无关回执的数量巧合不构成对声明的数量冲突
                    continue
        if structured_confirmed:
            if record.proves:
                score_tuple = (1, 1, record.at_ms, record)
                if best is None or score_tuple[:3] > best[:3]:
                    best = score_tuple
            else:
                contradiction_times.append(record.at_ms)
            continue
        receipt = record.receipt_matches(text) if record.proves else None
        if receipt is False:
            verdict = CLAIM_HARD_CONFLICT
            continue
        _, rec_tokens, rec_cjk_runs, _ = _extract_proof_features(
            record.result if record.proves else record.text, game=game
        )
        hit_units, overlap = _match_record_score(
            claim_units, claim_tokens, claim_single_nouns, rec_tokens, rec_cjk_runs
        )
        if overlap <= 0:
            if not receipt:
                continue
            hit_units, overlap = 1, 1
        if record.proves:
            score_tuple = (hit_units, overlap, record.at_ms, record)
            if best is None or score_tuple[:3] > best[:3]:
                best = score_tuple
        else:
            contradiction_times.append(record.at_ms)
    if best is None:
        # 没有任何成功记录兜住，但存在指向同一事项的失败/未交付记录：明确的矛盾，不可翻
        if contradiction_times:
            return None, CLAIM_HARD_CONFLICT
        return None, verdict
    best_record = best[3]
    # 若在命中的成功记录同一时刻或之后存在指向同一事项的未交付/失败记录，保守不自动放行
    if any(fail_at_ms >= best_record.at_ms for fail_at_ms in contradiction_times):
        return None, CLAIM_HARD_CONFLICT
    return best_record, CLAIM_PROVEN


def record_usable_as_evidence(
    ref: Any,
    records: Sequence[GameRecord],
    *,
    game: Optional[str],
    at_ms: int,
    claim_text: str = "",
) -> bool:
    """复核轮判"证明"时给的编号只查硬属性：存在、能作证、同一个游戏、不晚于她那句（容两分钟）。

    声明报了数量时还要查所引回执的实得数量与之相同——数量冲突连复核轮也不可翻，复核判
    "证明"也采纳不了。对象是不是同一个东西由复核轮的判定本身回答，这里不重复对象名比对。
    引用的编号连这些硬属性都不过（编号不存在、引了不能作证的记录、引了别场游戏或晚于发言
    的记录）时，复核结论不采纳。
    """
    by_number = {record.number: record for record in records}
    for number in _record_numbers(ref):
        record = by_number.get(number)
        if record is None or not record.proves:
            continue
        if game and record.game and record.game.lower() != game.lower():
            continue
        if record.at_ms > at_ms + _LATE_SLACK_MS:
            continue
        if claim_text and record.receipt_quantity_conflicts(claim_text):
            continue
        return True
    return False
