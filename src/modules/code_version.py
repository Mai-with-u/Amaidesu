"""运行中的 Amaidesu 代码版本标识。

拼一条人能读懂的版本串给诊断信息用（如问题反馈证据里的 environment）：发布版本 +
git 提交短哈希，工作区有未提交改动时追加 ``.dirty``。只读、进程内缓存——第一次
调用算一次，之后原样返回，避免每次都起子进程。
"""

from __future__ import annotations

import importlib.metadata
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional, Sequence

from src.modules.logging import get_logger

logger = get_logger("CodeVersion")

# 仓库根（本文件位于 src/modules/ 下，上溯两级）
_REPO_ROOT = Path(__file__).resolve().parents[2]

# 读不到包元数据时使用的发布版本
_FALLBACK_RELEASE_VERSION = "0.0.0"

RunGit = Callable[[Sequence[str]], Optional[str]]


class CodeVersionResolver:
    """代码版本标识解析器：发布版本 + 提交短哈希（+ 未提交改动标记），结果缓存。

    ``run_git`` 注入 git 命令执行（成功返回标准输出文本，失败返回 ``None``）；
    ``release_version`` 注入发布版本读取。测试注入假的两个回调即可覆盖全部分支，
    不触碰真实子进程与包元数据。
    """

    def __init__(self, *, run_git: RunGit, release_version: Callable[[], str]) -> None:
        self._run_git = run_git
        self._release_version = release_version
        self._cached: Optional[str] = None
        # 首次计算加锁（双检）：并发首次调用只算一次，不各起一套子进程
        self._lock = threading.Lock()

    def current(self) -> str:
        """返回版本标识；首次调用计算并缓存，之后重复调用不再执行命令。"""
        if self._cached is not None:
            return self._cached
        with self._lock:
            if self._cached is None:
                self._cached = self._resolve()
            return self._cached

    def _resolve(self) -> str:
        release = self._release_version()
        commit = self._run_git(("rev-parse", "--short", "HEAD"))
        if not commit:
            return release
        label = f"{release}+{commit.strip()}"
        dirty = self._run_git(("status", "--porcelain", "--untracked-files=no"))
        if dirty:
            label += ".dirty"
        return label


def _run_git_default(args: Sequence[str]) -> Optional[str]:
    """默认 git 执行：仓库根下运行；起不来进程、超时或非零退出都返回 ``None``。"""
    try:
        proc = subprocess.run(  # noqa: S603 - 固定调用 git，参数由本模块拼出
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=_REPO_ROOT,
        )
    except subprocess.TimeoutExpired as exc:
        logger.info(f"读取代码版本时 git 命令超时（{args[0]}）", exc=exc)
        return None
    except OSError as exc:
        logger.info(f"读取代码版本时 git 进程启动失败（{args[0]}）", exc=exc)
        return None
    if proc.returncode != 0:
        logger.info(f"读取代码版本时 git 命令失败（{args[0]}，退出码 {proc.returncode}）")
        return None
    return proc.stdout


def _release_version_default() -> str:
    """读 amaidesu 包的发布版本；读不到按未知版本并记警告（与系统状态页同口径）。"""
    try:
        return importlib.metadata.version("amaidesu")
    except Exception as exc:  # noqa: BLE001 - 包未安装/元数据损坏都按未知版本降级
        logger.warning("读取 amaidesu 包版本失败，按 0.0.0 展示", exc=exc)
        return _FALLBACK_RELEASE_VERSION


_default_resolver = CodeVersionResolver(run_git=_run_git_default, release_version=_release_version_default)


def current_code_version() -> str:
    """当前代码版本标识（模块级默认实现，结果进程内缓存）。"""
    return _default_resolver.current()


__all__ = ["CodeVersionResolver", "current_code_version"]
