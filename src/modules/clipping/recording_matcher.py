"""录播文件名解析与场次时间窗匹配。

匹配只依赖一件事：文件名里带**录制开始时刻**（本地时间）。支持两类命名：

- 录播姬（BililiveRecorder）原始命名
  ``录制-<房间号>-<YYYYMMDD>-<HHMMSS>-<毫秒>-<标题>.<flv|mp4>``；
- OBS 等通用录制软件的日期时间命名
  ``YYYY-MM-DD HH-MM-SS.<ext>``（分隔符兼容空格/连字符/下划线，可带
  `` (N)`` 分片序号），房间号缺省为空；
- 自定义 strftime 风格模板命名（配置 ``custom_filename_patterns``）：模板里
  支持 ``%Y %m %d %H %M %S %f``，做前缀匹配——模板只写到最后的取值字段，
  其后尾巴（标题、结束时刻等）自动忽略，适合手工命名的录播文件。

前两种与自定义模板都解析不出来的文件（手工改名归档等）单独返回，供 WebUI
手动查看。
一场直播可能对应多个文件（断流重录、分段各带自己的开始时刻），匹配结果
按场次聚合、按开始时刻排序；切割时的文件内偏移 = 段时刻 − 文件开始时刻。

对解析不了的文件还有一层日期线索兜底（``extract_filename_date``）：从
文件名里提取裸日期（如手工命名的"直播-20261122-刷石英机.mp4"）。日期
定位不到时刻，只供匹配弹窗做推荐排序与预填，不参与自动归属。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from src.modules.logging import get_logger

logger = get_logger("RecordingMatcher")

# 录播姬原始文件名（标题段可能自带连字符，用贪婪匹配兜到最后一个扩展名前）
_FILENAME_RE = re.compile(
    r"^录制-(?P<room>\d+)-(?P<date>\d{8})-(?P<time>\d{6})-(?P<ms>\d{1,3})-(?P<title>.+)\.(?P<ext>flv|mp4)$"
)

# 通用日期时间命名（OBS 默认形态）：日期与时刻内部分隔符为 -/_，日期与时刻
# 之间为空格/连字符/下划线；可选 " (N)" 分片序号（同刻多文件，按序号定先后）
_GENERIC_NAME_RE = re.compile(
    r"^(?P<date>\d{4}[-._]\d{2}[-._]\d{2})[ _-](?P<time>\d{2}[-._]\d{2}[-._]\d{2})"
    r"(?:[ ._-]\((?P<part>\d+)\))?\.(?P<ext>flv|mp4|mkv|mov|ts|avi)$"
)

# 裸日期线索：夹在非数字边界里的 8 位数字段（手工改名/导出文件名里的日期）
_FILENAME_DATE_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")
# 裸日期线索的次选形态：连字符/下划线/点分隔的日期（如 2026-10-14），
# 两侧不贴数字，避免从更长数字段里截出假日期
_FILENAME_DELIMITED_DATE_RE = re.compile(r"(?<!\d)(\d{4}[-._]\d{2}[-._]\d{2})(?!\d)")

# 文件开始时刻允许早于开播的余量（录制软件可能在开播信号前后一点启动）
_SESSION_MATCH_MARGIN_MS = 10 * 60 * 1000

# 参与匹配的视频扩展名
_VIDEO_EXTS = {".flv", ".mp4", ".mkv", ".mov", ".ts", ".avi"}


@dataclass
class RecordingFile:
    """一个解析成功的录播文件：文件系统事实 + 开始时刻与它的来源。"""

    path: Path
    room_id: str
    started_at_ms: int
    title: str
    # 同刻分片的先后序号（OBS 手动切分 "(2)" 等；无分片为 0）。只用于排序，
    # 不参与时刻换算——分片没有各自的开始时刻
    sort_index: int = 0
    # 开始时刻来源：filename=文件名解析；metadata=容器 creation_time（元数据
    # 兜底）；inferred=修改时间−时长推算（置信最低，界面上标"按时间推断"）。
    # 人工指派的时刻不落这个字段（人工表态高于一切来源）
    started_at_source: str = "filename"


@dataclass
class SessionWindow:
    """匹配用的场次时间窗（从 live_sessions 读面摘出，避免依赖完整模型）。"""

    live_session_id: int
    started_at_ms: int
    ended_at_ms: Optional[int]  # None = 进行中


@dataclass
class RecordingScan:
    """一次目录扫描的结果：解析成功的文件与解析不了的文件。"""

    parsed: List[RecordingFile]
    unmatched: List[Path]


def parse_recording_filename(name: str) -> Optional[RecordingFile]:
    """解析录播姬原始文件名；不是该形态返回 None。

    文件名时刻按本地时区解释成墙钟毫秒（与 live_sessions 的时间戳同一坐标系）。
    """
    match = _FILENAME_RE.fullmatch(name)
    if match is None:
        return None
    try:
        naive = datetime.strptime(
            f"{match.group('date')}-{match.group('time')}-{match.group('ms')}", "%Y%m%d-%H%M%S-%f"
        )
    except ValueError:  # 形如日期但不合法（13 月 32 日）：当解析不了
        return None
    return RecordingFile(
        path=Path(name),
        room_id=match.group("room"),
        started_at_ms=int(naive.timestamp() * 1000),
        title=match.group("title"),
    )


def parse_generic_recording_filename(name: str) -> Optional[RecordingFile]:
    """解析通用日期时间命名（OBS 默认形态等）；不匹配返回 None。

    ``2026-11-08 20-00-00.mkv`` / ``2026-11-08_20-00-00.mp4`` /
    ``2026-11-08 20-00-00 (2).mp4`` 式的分片序号只进排序字段，开始时刻取
    文件名里的日期时间。房间号这类信息通用命名里没有，留空。
    """
    match = _GENERIC_NAME_RE.fullmatch(name)
    if match is None:
        return None
    date_text = match.group("date").replace("-", "").replace("_", "").replace(".", "")
    time_text = match.group("time").replace("-", "").replace("_", "").replace(".", "")
    try:
        naive = datetime.strptime(f"{date_text}-{time_text}", "%Y%m%d-%H%M%S")
    except ValueError:  # 形如日期但不合法（13 月 32 日）：当解析不了
        return None
    return RecordingFile(
        path=Path(name),
        room_id="",
        started_at_ms=int(naive.timestamp() * 1000),
        title="",
        sort_index=int(match.group("part") or 0),
    )


def parse_any_recording_filename(name: str, custom_patterns: Sequence[str] = ()) -> Optional[RecordingFile]:
    """依次尝试录播姬命名、通用日期时间命名与自定义模板（按配置顺序），都失败返回 None。

    先命中的先用；多条自定义模板之间的先后次序由配置者负责（更具体的放前面）。
    """
    return (
        parse_recording_filename(name)
        or parse_generic_recording_filename(name)
        or parse_custom_recording_filename(name, custom_patterns)
    )


def extract_filename_date(name: str) -> Optional[datetime]:
    """从文件名提取裸日期线索（当日 00:00，本地时区）；找不到合法日期返回 None。

    兜底层：各种完整命名都解析失败时（手工改名/导出的文件名）使用。先逐段
    尝试夹在非数字边界里的 8 位数字段（如 ``20261122``），取第一个能按
    ``%Y%m%d`` 校验通过的（13 月 32 日之类非法日期拒绝）；全部不合法时再
    尝试连字符/下划线/点分隔的日期形态（如 ``Maicraft直播-2026-10-14.mp4``
    里的 ``2026-10-14``），取第一个能按 ``%Y-%m-%d`` 校验通过的。已知误判
    面：形如日期的房间号/编号（如 20240115）会被当日期；分隔形态只认
    "两侧不贴数字"的边界，避免从更长数字段里截出假日期——日期线索只进
    匹配弹窗的推荐排序与预填，人工确认兜底，不影响自动归属。
    """
    for match in _FILENAME_DATE_RE.finditer(name):
        try:
            return datetime.strptime(match.group(1), "%Y%m%d")
        except ValueError:
            continue
    for match in _FILENAME_DELIMITED_DATE_RE.finditer(name):
        # 形态允许 -/_/. 三种分隔符，统一成连字符后再按 %Y-%m-%d 校验
        date_text = match.group(1).replace("_", "-").replace(".", "-")
        try:
            return datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            continue
    return None


# 自定义模板支持的 strftime 指令 → 正则片段；不在表里的指令视为非法模板
_TEMPLATE_DIRECTIVE_RE: Dict[str, str] = {
    "Y": r"\d{4}",
    "m": r"\d{1,2}",
    "d": r"\d{1,2}",
    "H": r"\d{1,2}",
    "M": r"\d{1,2}",
    "S": r"\d{1,2}",
    "f": r"\d{1,6}",
}

# 模板必须包含的指令：缺时刻（%H/%M）的文件名无法自动归场，没有配置价值
_TEMPLATE_REQUIRED_DIRECTIVES = ("Y", "m", "d", "H", "M")

# 模板编译结果缓存：模板来自配置条目（数量有界），按模板字符串缓存正则或
# 非法标记（None），避免每个文件重复编译与重复告警
_TEMPLATE_COMPILE_CACHE: Dict[str, Optional[re.Pattern[str]]] = {}


def _compile_custom_template(pattern: str) -> Optional[re.Pattern[str]]:
    """把 strftime 风格模板编译成前缀匹配的正则；非法模板返回 None。

    非法判定两条：含未支持的指令（如 %A/%B/%j），或缺少 %Y/%m/%d/%H/%M
    任一。首次失败记 warning，之后同一条模板直接走缓存不再告警。
    """
    cached = _TEMPLATE_COMPILE_CACHE.get(pattern)
    if cached is not None or pattern in _TEMPLATE_COMPILE_CACHE:
        return cached
    regex_parts: List[str] = []
    required_seen = set()
    valid = True
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "%" and index + 1 < len(pattern):
            directive = pattern[index + 1]
            if directive == "%":
                regex_parts.append(re.escape("%"))
            elif directive in _TEMPLATE_DIRECTIVE_RE:
                regex_parts.append(_TEMPLATE_DIRECTIVE_RE[directive])
                required_seen.add(directive)
            else:
                valid = False
                break
            index += 2
        else:
            # 单个 % 后面没有字符：当字面百分号处理
            regex_parts.append(re.escape(char))
            index += 1
    if valid and not set(_TEMPLATE_REQUIRED_DIRECTIVES) <= required_seen:
        valid = False
    if not valid:
        logger.warning(f"忽略非法的自定义文件名模板（含未支持指令或缺日期时刻字段）: {pattern}")
        _TEMPLATE_COMPILE_CACHE[pattern] = None
        return None
    compiled = re.compile("".join(regex_parts))
    _TEMPLATE_COMPILE_CACHE[pattern] = compiled
    return compiled


def parse_custom_recording_filename(name: str, patterns: Sequence[str]) -> Optional[RecordingFile]:
    """按自定义 strftime 风格模板解析手工命名的录播文件；都不匹配返回 None。

    模板做前缀匹配：去掉扩展名后，正则锚定文件名开头，其后内容（标题、
    "至23时08分" 这类结束时刻尾巴）忽略。正则命中后再用 ``strptime`` 按原
    模板对命中段做值校验，拒绝 13 月 32 日这类非法日期；非法模板跳过不抛错。
    """
    stem = name.rsplit(".", 1)[0]
    for pattern in patterns:
        compiled = _compile_custom_template(pattern)
        if compiled is None:
            continue
        match = compiled.match(stem)
        if match is None:
            continue
        try:
            naive = datetime.strptime(match.group(0), pattern)
        except (ValueError, re.error):
            # 值非法（如 13 月）→ ValueError；模板里同一指令出现两次 →
            # strptime 内部编译正则报 re.error。都按这条模板不匹配处理
            continue
        return RecordingFile(
            path=Path(name),
            room_id="",
            started_at_ms=int(naive.timestamp() * 1000),
            title="",
        )
    return None


def scan_recording_dir(
    root: Path, *, exclude_dirs: Sequence[Path] = (), custom_patterns: Sequence[str] = ()
) -> RecordingScan:
    """递归扫描录播目录下的视频文件（排除指定子树，如切片输出目录）。"""
    excluded = {item.resolve() for item in exclude_dirs}
    parsed: List[RecordingFile] = []
    unmatched: List[Path] = []
    if not root.is_dir():
        logger.warning(f"录播目录不存在或不是目录: {root}")
        return RecordingScan(parsed=parsed, unmatched=unmatched)
    for item in sorted(root.rglob("*")):
        if not item.is_file() or item.suffix.lower() not in _VIDEO_EXTS:
            continue
        try:
            resolved = item.resolve()
        except OSError:  # 文件在扫描间隙被移动/删除：跳过这一项
            continue
        if any(resolved == excluded_path or excluded_path in resolved.parents for excluded_path in excluded):
            continue
        info = parse_any_recording_filename(item.name, custom_patterns)
        if info is None:
            unmatched.append(item)
        else:
            info.path = item
            parsed.append(info)
    parsed.sort(key=lambda f: (f.started_at_ms, f.sort_index))
    return RecordingScan(parsed=parsed, unmatched=unmatched)


def file_covers_session_start(file: RecordingFile, session: SessionWindow) -> bool:
    """文件开始时刻是否落在该场的时间窗内（允许提前余量；进行中的场次不设上界）。"""
    upper = session.ended_at_ms if session.ended_at_ms is not None else float("inf")
    return session.started_at_ms - _SESSION_MATCH_MARGIN_MS <= file.started_at_ms <= upper


def match_files_to_sessions(
    files: Sequence[RecordingFile], sessions: Sequence[SessionWindow]
) -> Dict[int, List[RecordingFile]]:
    """把录播文件按时间窗归到场次，返回 场次id → 文件列表（按开始时刻排序）。

    一个文件只归一个场次（时间窗原则上不重叠）；同时落在多场窗内时归开始
    更早的那场。没有归属的文件不出现在结果里（unmatched 名单由扫描返回）。
    """
    result: Dict[int, List[RecordingFile]] = {}
    for file in files:
        candidates = [s for s in sessions if file_covers_session_start(file, s)]
        if not candidates:
            continue
        best = min(candidates, key=lambda s: s.started_at_ms)
        result.setdefault(best.live_session_id, []).append(file)
    for file_list in result.values():
        file_list.sort(key=lambda f: (f.started_at_ms, f.sort_index))
    return result
