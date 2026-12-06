"""build_issue_draft（issue 草稿生成）与 GitHubCliIssueCreator（gh 命令创建 issue）。

覆盖：标题取法的各分支（冒号前够 6 字 / 冒号前不足 6 字落到第一句 / 无句读整段
截断加省略号）、正文五节齐全、排除单三类证据不进草稿、玩家名替换、三反引号回执
被四反引号围栏完整包住、同一输入两次产出逐字一致；gh 侧用假执行器覆盖命令拼装、
成功解析地址、超时、非零退出、进程起不起来、输出里没有地址、repo 非法形态被拒。

夹具 1-4 抄自实施计划附录 A 的真实记录 #3、#4、#1、#7；夹具 5 是人工构造，
补齐三反引号回执、超长无句号 observed 与玩家名替换三个分支。
"""

from __future__ import annotations

from typing import Optional, Sequence

import pytest

from src.agents.minecraft.problem_feedback_issue import (
    DRAFT_NAME_REPLACEMENT,
    GH_TIMEOUT_S,
    TITLE_PREFIX,
    GitHubCliIssueCreator,
    build_issue_draft,
)
from src.agents.minecraft.problem_feedback_issue import GhCommandResult

# ---------------------------------------------------------------------------
# 夹具（真实记录的想做成/实际怎样两段，抄自实施计划附录 A）
# ---------------------------------------------------------------------------

INTENT_3 = "用 maigo_post_to_group 带 photo_id=photo_10 把重拍好的小窝截图发到粉丝群。"
OBSERVED_3 = (
    '第三次带图发群仍是同一错误：MaiGORejected: HTTP 422 {"detail":[{"type":"extra_forbidden",'
    '"loc":["body","mime_type"],"input":"image/jpeg"}]}。纯文字发群正常（两次成功）。'
    "看起来客户端上传请求多带了 mime_type 字段，服务端拒绝。"
    "截图已存本地：screenshots/maicraft/photo-20261205-220327-804.jpg，需要人工发或修接口。"
)

INTENT_4 = "想用 use 对流浪商人（minecraft:wandering_trader）点开交易界面，看清他卖什么货再决定换取。"
OBSERVED_4 = (
    "use 提交成功、游戏确认右键生效并打开了界面，但结果是 failed/UNSUPPORTED："
    "「点开了不在支持布局里的界面，看不出里面有什么，已关上界面」。之后界面已被关闭，"
    "无法再用 observe(what=menu) 或 picture(with_menu=true) 看一眼内容。"
    "希望支持读取原版流浪商人的交易列表（或至少在 USE 结果里附上未识别界面的截图/物品清单）。"
)

INTENT_1 = "在岸边水线钓 4 条鱼（count=4, max_seconds=240）"
OBSERVED_1 = (
    "fish 两次都以 STUCK 提前结束：第一次 count=8 时只抛了 3 竿、钓到 2 次（拿到 1 条鳕鱼 + 1 瓶药水）"
    '就说"收竿成功了，但没有钓获进背包"；第二次 count=4 只抛 1 竿、0 次钓获就同样报 STUCK 结束，'
    "都在远没到 count/max_seconds 时中止。"
)

INTENT_7 = (
    "给 Mekanism 热能发电机（mekanismgenerators:heat_generator）投煤发电："
    "先试 machine_run(item=minecraft:coal,count=16)，再打算从机器顶上放漏斗+箱子自动喂煤。"
)
OBSERVED_7 = (
    "1) machine_run 直接 UNSUPPORTED：『这种界面认不出两侧怎么分，角色侧是 41 格而不是 36 格』，"
    "一件煤也投不进去。Mekanism 机器界面（发电机带能量条）似乎让格数识别错位。"
    "2) 这次目标失败后，那张 heat_generator 界面一直开着（observe menu 报 opened_by=task、recognized=false），"
    "之后 obtain（从自家箱子拿 hopper/chest）和 travel（走 7 格到旁边）都 STUCK，"
    "各跑满 1200 刻/659 刻零进展，且每次结果里都写着『开着模组界面 heat_generator』。"
    "怀疑任务点开的未识别界面残留会锁住角色动作，没有可用的关闭界面动作（eat 因饱食度 20 被拒也没能关掉）。"
)

# 夹具 5（人工构造）：玩家名"星野"，observed 是 80 个汉字、无句号、不含冒号
PLAYER_NAME = "星野"
INTENT_5 = "带星野一起把羊群赶到新的围栏里。"
OBSERVED_5 = (
    "第三次尝试把围栏门关上之后星野还是从缺口走出去了，随后跟进的两次赶羊也都在同一个缺口"
    "散开，围栏东南角的栅栏块始终没有被识别为可放置的位置，重复放置动作每次都报告目标位置被占用"
    "而且没有任何失败原因说明，看起来这一带的方块状态和客户端看到的不一致"
)


def _evidence_3() -> list[dict]:
    return [
        {
            "type": "tool_receipt",
            "tool": "maicraft_execute",
            "arguments": '{"action":"maigo_post_to_group"}',
            "result": '{"ok":false,"error":"MaiGORejected: HTTP 422"}',
            "at_ms": 1_760_000_000_000,
        },
    ]


def _evidence_5() -> list[dict]:
    return [
        {
            "type": "environment",
            "amaidesu": "2.3.1+a1b2c3d",
            "maicraft": "0.9.0",
            "at_ms": 1_760_000_000_000,
        },
        {
            "type": "task_instruction",
            "text": "带星野去赶羊（这条不该出现在草稿里）",
            "task_id": None,
            "at_ms": 1_760_000_000_000,
        },
        {
            "type": "tool_receipt",
            "tool": "maicraft_execute",
            "arguments": '{"action":"place_block"}',
            "result": '```\n{"ok":false}\n```',
            "at_ms": 1_760_000_001_000,
        },
        {
            "type": "tool_receipt",
            "tool": "maicraft_execute",
            "arguments": '{"action":"open_gate"}',
            "result": '{"ok":true,"observer":"星野"}',
            "at_ms": 1_760_000_000_500,
        },
        {
            "type": "goal_purpose",
            "goal_id": 12,
            "purpose": "把羊圈起来（这条不该出现在草稿里）",
            "status": "running",
            "at_ms": 1_760_000_000_000,
        },
        {
            "type": "self_state",
            "x": 100.0,
            "y": 64.0,
            "z": -32.5,
            "dimension": "minecraft:overworld",
            "held_item": None,
            "at_ms": 1_760_000_000_000,
        },
        {
            "type": "snapshot",
            "path": "screenshots/demo.png",
            "width": 1280,
            "height": 720,
            "at_ms": 1_760_000_000_000,
        },
    ]


def _draft(kind: str, intent: str, observed: str, evidence: list[dict], *, with_players: bool = False):
    return build_issue_draft(
        feedback_id=3,
        kind=kind,
        intent=intent,
        observed=observed,
        evidence_items=evidence,
        player_names=[PLAYER_NAME] if with_players else [],
    )


# ---------------------------------------------------------------------------
# 标题取法
# ---------------------------------------------------------------------------


def test_title_takes_colon_prefix_when_long_enough() -> None:
    draft = _draft("unexpected", INTENT_1, OBSERVED_1, _evidence_3())
    assert draft.title == f"{TITLE_PREFIX}fish 两次都以 STUCK 提前结束"


def test_title_takes_colon_prefix_for_record_3() -> None:
    draft = _draft("blocked", INTENT_3, OBSERVED_3, _evidence_3())
    assert draft.title == f"{TITLE_PREFIX}第三次带图发群仍是同一错误"


def test_title_falls_back_to_first_sentence_when_colon_prefix_too_short() -> None:
    draft = _draft("blocked", INTENT_3, "失败：因为参数被拒。", [])
    assert draft.title == f"{TITLE_PREFIX}失败：因为参数被拒"


def test_title_takes_first_sentence_when_no_colon() -> None:
    draft = _draft("blocked", INTENT_3, "这个界面点开就关上了。", [])
    assert draft.title == f"{TITLE_PREFIX}这个界面点开就关上了"


def test_title_truncates_long_sentence_with_ellipsis() -> None:
    draft = _draft("blocked", INTENT_3, OBSERVED_5, [])
    assert draft.title == f"{TITLE_PREFIX}{OBSERVED_5[:50]}…"


def test_title_matches_real_long_records() -> None:
    draft_4 = _draft("blocked", INTENT_4, OBSERVED_4, [])
    assert draft_4.title == (f"{TITLE_PREFIX}use 提交成功、游戏确认右键生效并打开了界面，但结果是 failed/UNSUPPORTED")
    draft_7 = _draft("blocked", INTENT_7, OBSERVED_7, [])
    assert draft_7.title == f"{TITLE_PREFIX}1) machine_run 直接 UNSUPPORTED"


# ---------------------------------------------------------------------------
# 正文五节、排除单、围栏、玩家名、确定性
# ---------------------------------------------------------------------------


def test_body_contains_all_five_sections_and_kind_label() -> None:
    evidence = [
        {"type": "environment", "amaidesu": "2.3.1+a1b2c3d", "maicraft": "0.9.0", "at_ms": 1_760_000_000_000},
        *_evidence_3(),
    ]
    draft = _draft("blocked", INTENT_1, OBSERVED_1, evidence)
    assert "类型：想做但做不成" in draft.body
    assert f"想做成：\n{INTENT_1}" in draft.body
    assert f"实际怎样：\n{OBSERVED_1}" in draft.body
    assert "Amaidesu 版本：2.3.1+a1b2c3d" in draft.body
    assert "工具回执（按时间先后，共 1 条）：" in draft.body
    assert "完整证据在管理后台的问题反馈页" in draft.body


def test_unexpected_kind_uses_its_label() -> None:
    draft = _draft("unexpected", INTENT_1, OBSERVED_1, [])
    assert "类型：表现不对劲" in draft.body


def test_unknown_kind_falls_back_to_raw_value() -> None:
    draft = _draft("mystery", INTENT_1, OBSERVED_1, [])
    assert "类型：mystery" in draft.body


def test_excluded_evidence_types_do_not_enter_body() -> None:
    draft = _draft("blocked", INTENT_5, OBSERVED_5, _evidence_5())
    assert "带星野去赶羊" not in draft.body
    assert "把羊圈起来" not in draft.body
    assert "screenshots/demo.png" not in draft.body
    assert "Amaidesu 版本：2.3.1+a1b2c3d" in draft.body
    assert "所在位置：minecraft:overworld（100, 64, -32.5）" in draft.body
    assert "手上：空" in draft.body


def test_tool_receipts_sorted_by_time_and_fenced_with_four_backticks() -> None:
    draft = _draft("blocked", INTENT_5, OBSERVED_5, _evidence_5(), with_players=True)
    fence = "````"
    assert draft.body.count(fence) == 8
    assert draft.body.index("#### 1. maicraft_execute") < draft.body.index("#### 2. maicraft_execute")
    # 三反引号回执原文被四反引号围栏完整包住、逐字保留
    triple_receipt = f'{fence}\n```\n{{"ok":false}}\n```\n{fence}'
    assert triple_receipt in draft.body


def test_player_names_masked_everywhere() -> None:
    draft = _draft("blocked", INTENT_5, OBSERVED_5, _evidence_5(), with_players=True)
    assert PLAYER_NAME not in draft.title
    assert PLAYER_NAME not in draft.body
    assert DRAFT_NAME_REPLACEMENT in draft.title
    assert DRAFT_NAME_REPLACEMENT in draft.body
    assert f"想做成：\n带{DRAFT_NAME_REPLACEMENT}一起把羊群赶到新的围栏里。" in draft.body


def test_player_name_in_tool_receipt_result_masked() -> None:
    draft = _draft("blocked", INTENT_5, OBSERVED_5, _evidence_5(), with_players=True)
    assert '{"ok":true,"observer":"' + DRAFT_NAME_REPLACEMENT + '"}' in draft.body
    assert PLAYER_NAME not in draft.body


def test_same_input_produces_identical_draft() -> None:
    first = _draft("blocked", INTENT_5, OBSERVED_5, _evidence_5(), with_players=True)
    second = _draft("blocked", INTENT_5, OBSERVED_5, _evidence_5(), with_players=True)
    assert first == second


# ---------------------------------------------------------------------------
# gh 命令创建（假执行器，绝不真调 gh）
# ---------------------------------------------------------------------------


class FakeGhExecutor:
    """假 gh 执行器：按构造参数决定结果，记录收到的调用供断言。"""

    def __init__(
        self,
        *,
        result: Optional[GhCommandResult] = None,
        error: Optional[BaseException] = None,
    ) -> None:
        self._result = result
        self._error = error
        self.calls: list[dict] = []

    async def run(self, args: Sequence[str], *, stdin_text: str, timeout_s: float) -> GhCommandResult:
        self.calls.append({"args": list(args), "stdin_text": stdin_text, "timeout_s": timeout_s})
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


def _creator(executor: FakeGhExecutor) -> GitHubCliIssueCreator:
    return GitHubCliIssueCreator(executor=executor)


async def test_create_issue_success_parses_url() -> None:
    executor = FakeGhExecutor(
        result=GhCommandResult(returncode=0, stdout="https://github.com/Mai-with-u/Amaidesu/issues/12\n")
    )
    creator = _creator(executor)
    ok, value = await creator.create_issue(repo="Mai-with-u/Amaidesu", title="标题", body="正文")
    assert (ok, value) == (True, "https://github.com/Mai-with-u/Amaidesu/issues/12")
    call = executor.calls[0]
    assert call["args"] == [
        "gh",
        "issue",
        "create",
        "--repo=Mai-with-u/Amaidesu",
        "--title=标题",
        "--body-file",
        "-",
    ]
    assert call["stdin_text"] == "正文"
    assert call["timeout_s"] == GH_TIMEOUT_S


async def test_create_issue_timeout_reports_timeout_reason() -> None:
    executor = FakeGhExecutor(error=TimeoutError())
    ok, value = await _creator(executor).create_issue(repo="a/b", title="标题", body="正文")
    assert (ok, value) == (False, "gh 执行超时")


async def test_create_issue_nonzero_exit_reports_stderr_tail() -> None:
    executor = FakeGhExecutor(result=GhCommandResult(returncode=1, stdout="", stderr="第一行错误\n  尾行 错误细节  \n"))
    ok, value = await _creator(executor).create_issue(repo="a/b", title="标题", body="正文")
    assert ok is False
    assert value == "gh 退出码 1：尾行 错误细节"


async def test_create_issue_nonzero_exit_falls_back_to_stdout_when_stderr_empty() -> None:
    executor = FakeGhExecutor(result=GhCommandResult(returncode=2, stdout="标准输出里的报错\n", stderr=""))
    ok, value = await _creator(executor).create_issue(repo="a/b", title="标题", body="正文")
    assert ok is False
    assert value == "gh 退出码 2：标准输出里的报错"


async def test_create_issue_missing_binary_reports_start_failure() -> None:
    executor = FakeGhExecutor(error=FileNotFoundError(2, "No such file or directory", "gh"))
    ok, value = await _creator(executor).create_issue(repo="a/b", title="标题", body="正文")
    assert ok is False
    assert value.startswith("本机找不到 gh 命令（")


async def test_create_issue_rejects_output_without_url() -> None:
    executor = FakeGhExecutor(result=GhCommandResult(returncode=0, stdout="创建好了，但没有地址\n"))
    ok, value = await _creator(executor).create_issue(repo="a/b", title="标题", body="正文")
    assert ok is False
    assert value == "gh 没有返回 issue 地址：创建好了，但没有地址"


@pytest.mark.parametrize(
    "repo",
    ["owner", "owner/repo/extra", "own er/repo", "/repo", "owner/", "", "owner/re po"],
)
async def test_create_issue_rejects_invalid_repo(repo: str) -> None:
    with pytest.raises(ValueError):
        await _creator(FakeGhExecutor(result=GhCommandResult(returncode=0, stdout=""))).create_issue(
            repo=repo, title="标题", body="正文"
        )
