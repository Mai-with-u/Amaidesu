"""CodeVersionResolver（运行中的代码版本标识）。

四类情况：有提交且干净、有提交且有未提交改动、取不到提交、重复调用只算一次。
全部经构造注入假回调，不 patch 私有成员、不跑真实 git。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional, Sequence, Tuple

import pytest

from src.modules.code_version import CodeVersionResolver


class RecordingGit:
    """记录调用并按脚本返回的假 git 执行。"""

    def __init__(self, results: Tuple[str, str]) -> None:
        # 结果按调用顺序取用：先 rev-parse，再 status
        self._results = list(results)
        self.calls: List[Sequence[str]] = []

    def __call__(self, args: Sequence[str]) -> Optional[str]:
        self.calls.append(tuple(args))
        return self._results.pop(0)


def _resolver(results: Tuple[str, str], release: str = "2.3.1") -> Tuple[CodeVersionResolver, RecordingGit]:
    git = RecordingGit(results)
    return CodeVersionResolver(run_git=git, release_version=lambda: release), git


def test_clean_worktree_yields_release_plus_short_hash() -> None:
    resolver, git = _resolver(("a1b2c3d\n", ""))
    assert resolver.current() == "2.3.1+a1b2c3d"
    assert git.calls == [("rev-parse", "--short", "HEAD"), ("status", "--porcelain", "--untracked-files=no")]


def test_dirty_worktree_appends_dirty_marker() -> None:
    resolver, _git = _resolver(("a1b2c3d\n", " M src/main.py\n"))
    assert resolver.current() == "2.3.1+a1b2c3d.dirty"


def test_missing_commit_falls_back_to_release_version() -> None:
    resolver, git = _resolver((None, None))
    assert resolver.current() == "2.3.1"
    # 取不到提交时不再问工作区状态
    assert len(git.calls) == 1


def test_repeated_calls_compute_once() -> None:
    resolver, git = _resolver(("a1b2c3d\n", ""))
    assert resolver.current() == "2.3.1+a1b2c3d"
    assert resolver.current() == "2.3.1+a1b2c3d"
    assert len(git.calls) == 2  # 第二次调用直接读缓存，不再执行 git


# -------------------- 默认 git 执行器的失败路径 --------------------


def _fake_run(monkeypatch: pytest.MonkeyPatch, behavior: Any) -> None:
    """把默认执行器的 ``subprocess.run`` 换成指定行为（返回 CompletedProcess 或抛异常）。"""
    monkeypatch.setattr("src.modules.code_version.subprocess.run", behavior)


def test_default_runner_swallows_missing_git_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.modules.code_version import _run_git_default

    _fake_run(monkeypatch, lambda *_a, **_k: (_ for _ in ()).throw(OSError("git not found")))
    assert _run_git_default(("rev-parse", "--short", "HEAD")) is None


def test_default_runner_swallows_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.modules.code_version import _run_git_default

    _fake_run(monkeypatch, lambda *_a, **_k: SimpleNamespace(returncode=128, stdout=""))
    assert _run_git_default(("rev-parse", "--short", "HEAD")) is None


def test_default_runner_swallows_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from src.modules.code_version import _run_git_default

    def _timeout(*_a, **_k: Any) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=10)

    _fake_run(monkeypatch, _timeout)
    assert _run_git_default(("rev-parse", "--short", "HEAD")) is None


def test_concurrent_first_calls_compute_once() -> None:
    """线程安全的首次计算：并发首次调用只各算一次命令（结果一致且只执行一轮）。"""
    import threading

    git = RecordingGit(("a1b2c3d\n", ""))
    resolver = CodeVersionResolver(run_git=git, release_version=lambda: "2.3.1")
    results: List[str] = []
    threads = [threading.Thread(target=lambda: results.append(resolver.current())) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["2.3.1+a1b2c3d"] * 4
    assert len(git.calls) == 2
