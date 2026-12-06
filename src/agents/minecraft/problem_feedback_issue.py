"""问题反馈推送的 issue 草稿：生成标题与正文草稿、经本机 ``gh`` 命令创建 issue。

游戏 Agent 记的问题反馈要开 GitHub issue 时，程序负责生成标题与正文草稿
（:func:`build_issue_draft`），并在装有 ``gh`` 命令行的机器上代为创建
（:class:`GitHubCliIssueCreator`）；人也可以复制草稿自己到 GitHub 网页开。

草稿全文把玩家名换成"某位玩家"（:func:`mask_names_in_text`），任务原话、
目标 purpose、截图三类证据不进草稿。``gh`` 的执行经 :class:`GhExecutor`
抽象注入——测试永远用假执行器，绝不真调 ``gh``。
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Protocol, Sequence

from pydantic import BaseModel

from src.agents.minecraft.problem_feedback import PROBLEM_FEEDBACK_KIND_LABELS
from src.modules.logging import get_logger
from src.modules.storage.privacy import mask_names_in_text

logger = get_logger("ProblemFeedbackIssue")

# 草稿正文里玩家名的替换叫法（与开发群消息、管理后台的口径一致）
DRAFT_NAME_REPLACEMENT = "某位玩家"

# 标题前缀与长度上限：超出的截到上限字并加省略号
TITLE_PREFIX = "[游戏Agent] "
TITLE_MAX_CHARS = 50
TITLE_ELLIPSIS = "…"

# 草稿不收的证据类型：任务原话与目标 purpose 属于她的内部决策过程，截图不随草稿走
DRAFT_EXCLUDED_EVIDENCE_TYPES = frozenset({"task_instruction", "goal_purpose", "snapshot"})

# gh 执行超时（秒）
GH_TIMEOUT_S = 60

# gh 成功时标准输出最后一行是 issue 地址；只认 github.com 的两种 scheme
_ISSUE_URL_PREFIXES = ("https://github.com/", "http://github.com/")

# 写进失败原因的文本上限（落库 error 列，保持简短）
_ERROR_DETAIL_MAX_CHARS = 200

# repo 只接受 ``owner/repo`` 形态（两段都只含字母、数字、下划线、中划线、点）
_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class IssueDraft(BaseModel):
    """一张 issue 草稿：标题与正文，均已完成玩家名替换。"""

    title: str
    body: str


@dataclass(frozen=True)
class GhCommandResult:
    """一次 ``gh`` 命令执行的结果：退出码与两路输出（已按 UTF-8 解码）。"""

    returncode: int
    stdout: str
    stderr: str = ""


class GhExecutor(Protocol):
    """``gh`` 命令执行器的最小接缝：传参数与标准输入文本，拿退出码与输出。

    超时抛 ``asyncio.TimeoutError``，进程起不起来（没装 ``gh``）抛 ``OSError``；
    测试注入假执行器覆盖这三种结果。
    """

    async def run(self, args: Sequence[str], *, stdin_text: str, timeout_s: float) -> GhCommandResult:
        """执行命令并把标准输入文本喂给进程，返回退出码与两路输出。"""
        ...  # pragma: no cover


class AsyncioGhExecutor:
    """默认执行器：用 ``asyncio.create_subprocess_exec`` 起 ``gh``，正文走标准输入。"""

    async def run(self, args: Sequence[str], *, stdin_text: str, timeout_s: float) -> GhCommandResult:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(stdin_text.encode("utf-8")), timeout=timeout_s
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return GhCommandResult(
            returncode=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout_bytes.decode("utf-8", errors="replace"),
            stderr=stderr_bytes.decode("utf-8", errors="replace"),
        )


def _first_sentence_for_title(observed: str) -> str:
    """从"实际怎样"里取第一句做标题主体。

    先取第一个全角冒号前的部分，够 6 字（可读的最短长度）就用它；否则取到
    第一个句号为止（句号本身不进标题）；全无句读时整段照用。
    """
    text = observed.strip()
    colon_index = text.find("：")
    if colon_index >= 6:
        sentence = text[:colon_index]
    else:
        period_index = text.find("。")
        sentence = text if period_index < 0 else text[:period_index]
    if len(sentence) > TITLE_MAX_CHARS:
        return sentence[:TITLE_MAX_CHARS] + TITLE_ELLIPSIS
    return sentence


def _receipt_clock_text(at_ms: int) -> str:
    """回执时刻的 ``HH:MM:SS`` 文本（本地时区，毫秒时间戳换算）。"""
    return datetime.fromtimestamp(at_ms / 1000).strftime("%H:%M:%S")


def _format_position_value(value: float) -> str:
    """坐标数值的短文本：整数不带小数点，浮点保留原精度。"""
    if float(value).is_integer():
        return str(int(value))
    return str(value)


def _build_environment_section(evidence_items: Sequence[dict]) -> str:
    """环境信息一节：两边的代码版本标识，及记录那一刻的位置与手上拿的。"""
    lines: list[str] = []
    for item in evidence_items:
        if item.get("type") == "environment":
            maicraft = str(item.get("maicraft") or "").strip()
            maicraft_text = maicraft if maicraft else "（未上报）"
            lines.append(f"- Amaidesu 版本：{item.get('amaidesu', '')}")
            lines.append(f"- 游戏 Mod（MaiCraft）版本：{maicraft_text}")
        elif item.get("type") == "self_state":
            position = f"{item.get('dimension', '')}（{_format_position_value(item.get('x', 0.0))}, {_format_position_value(item.get('y', 0.0))}, {_format_position_value(item.get('z', 0.0))}）"
            lines.append(f"- 所在位置：{position}")
            held_item = str(item.get("held_item") or "").strip()
            lines.append(f"- 手上：{held_item if held_item else '空'}")
    if not lines:
        lines.append("（无环境证据）")
    return "\n".join(lines)


def _build_receipt_section(evidence_items: Sequence[dict]) -> str:
    """工具回执一节：逐条原文，四个反引号的围栏代码块（回执里可能有三个反引号）。"""
    receipts = [item for item in evidence_items if item.get("type") == "tool_receipt"]
    receipts.sort(key=lambda item: int(item.get("at_ms") or 0))
    lines = [f"工具回执（按时间先后，共 {len(receipts)} 条）："]
    if not receipts:
        lines.append("（无工具回执）")
        return "\n".join(lines)
    for index, item in enumerate(receipts, start=1):
        tool = str(item.get("tool") or "")
        clock = _receipt_clock_text(int(item.get("at_ms") or 0))
        lines.append(f"#### {index}. {tool}（{clock}）")
        lines.append("参数：")
        lines.append("````")
        lines.append(str(item.get("arguments") or ""))
        lines.append("````")
        lines.append("结果：")
        lines.append("````")
        lines.append(str(item.get("result") or ""))
        lines.append("````")
    return "\n".join(lines)


def build_issue_draft(
    *,
    feedback_id: int,
    kind: str,
    intent: str,
    observed: str,
    evidence_items: Sequence[dict],
    player_names: Sequence[str],
) -> IssueDraft:
    """按问题反馈记录生成 issue 草稿。

    标题取"实际怎样"的第一句；正文依次是类型、想做成、实际怎样、环境信息、
    工具回执与结尾指路一行。intent 与 observed 先单独过 :func:`mask_names_in_text`
    （标题取数需要替换后的文本），正文整体组装完后再对全文过一次，回执原文与
    环境节里的玩家名同样换成"某位玩家"。任务原话、目标 purpose 与截图三类
    证据不进草稿。

    产出只与输入有关：同一输入两次调用逐字一致。
    """
    kind_label = PROBLEM_FEEDBACK_KIND_LABELS.get(kind, kind)
    intent_masked = mask_names_in_text(intent, player_names, replacement=DRAFT_NAME_REPLACEMENT)
    observed_masked = mask_names_in_text(observed, player_names, replacement=DRAFT_NAME_REPLACEMENT)

    title = TITLE_PREFIX + _first_sentence_for_title(observed_masked)

    draft_evidence = [item for item in evidence_items if item.get("type") not in DRAFT_EXCLUDED_EVIDENCE_TYPES]

    body_sections = [
        f"类型：{kind_label}",
        f"想做成：\n{intent_masked}",
        f"实际怎样：\n{observed_masked}",
        _build_environment_section(draft_evidence),
        _build_receipt_section(draft_evidence),
    ]
    body = "\n\n".join(body_sections) + "\n\n---\n完整证据在管理后台的问题反馈页"
    body = mask_names_in_text(body, player_names, replacement=DRAFT_NAME_REPLACEMENT)
    return IssueDraft(title=title, body=body)


class GitHubCliIssueCreator:
    """经本机 ``gh`` 命令创建 GitHub issue：成功返回 issue 地址，失败返回原因。

    ``executor`` 注入命令执行（默认 :class:`AsyncioGhExecutor`）；测试注入
    假执行器覆盖成功、超时、非零退出、进程起不起来四种结果，绝不真调 ``gh``。
    """

    def __init__(self, *, executor: Optional[GhExecutor] = None) -> None:
        self._executor: GhExecutor = executor if executor is not None else AsyncioGhExecutor()

    async def create_issue(self, *, repo: str, title: str, body: str) -> tuple[bool, str]:
        """创建 issue，返回 ``(成功与否, issue 地址或没推成的原因)``。

        ``repo`` 不合法抛 ``ValueError``；其余失败一律归一成 ``(False, 原因)``
        而不抛——原因文本保持简短，直接落结果表的 error 列。
        """
        if not _REPO_PATTERN.fullmatch(repo):
            raise ValueError(f"repo 必须是 owner/repo 形态，收到 {repo!r}")

        args = ["gh", "issue", "create", f"--repo={repo}", f"--title={title}", "--body-file", "-"]
        try:
            result = await self._executor.run(args, stdin_text=body, timeout_s=GH_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning(f"gh 创建 issue 超过 {GH_TIMEOUT_S} 秒没有返回")
            return (False, "gh 执行超时")
        except OSError as exc:
            logger.warning("gh 进程启动失败，本机可能没有安装 gh 命令", exc=exc)
            return (False, f"本机找不到 gh 命令（{exc}）")

        if result.returncode != 0:
            detail = self._error_tail_text(result.stderr) or self._error_tail_text(result.stdout)
            logger.warning(f"gh 创建 issue 非零退出（{result.returncode}）：{detail}")
            return (False, f"gh 退出码 {result.returncode}：{detail}")

        url = self._issue_url_from_stdout(result.stdout)
        if url is None:
            logger.warning(f"gh 创建 issue 成功退出但输出里没有 issue 地址：{self._error_tail_text(result.stdout)}")
            return (False, f"gh 没有返回 issue 地址：{self._error_tail_text(result.stdout)}")
        return (True, url)

    @staticmethod
    def _error_tail_text(text: str) -> str:
        """取输出末尾一行做失败原因：取最后一个非空行、换行压平、截到上限字。"""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return ""
        tail = " ".join(lines[-1].split())
        return tail[:_ERROR_DETAIL_MAX_CHARS]

    @staticmethod
    def _issue_url_from_stdout(stdout: str) -> Optional[str]:
        """从标准输出里解出 gh 打印的 issue 地址；没有像地址的行返回 ``None``。"""
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if not lines:
            return None
        last = lines[-1]
        if last.startswith(_ISSUE_URL_PREFIXES):
            return last
        return None


__all__ = [
    "DRAFT_EXCLUDED_EVIDENCE_TYPES",
    "DRAFT_NAME_REPLACEMENT",
    "GH_TIMEOUT_S",
    "TITLE_MAX_CHARS",
    "TITLE_PREFIX",
    "AsyncioGhExecutor",
    "GhCommandResult",
    "GhExecutor",
    "GitHubCliIssueCreator",
    "IssueDraft",
    "build_issue_draft",
]
