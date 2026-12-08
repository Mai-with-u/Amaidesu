"""录播姬文件名解析与场次时间窗匹配。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from src.modules.clipping.recording_matcher import (
    RecordingFile,
    SessionWindow,
    extract_filename_date,
    match_files_to_sessions,
    parse_any_recording_filename,
    parse_custom_recording_filename,
    parse_recording_filename,
    scan_recording_dir,
)


def _make_file(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_bytes(b"x")
    return path


def test_parse_recording_filename_local_time() -> None:
    parsed = parse_recording_filename("录制-10000-20261104-232239-540-标题带-连字符.flv")
    assert parsed is not None
    assert parsed.room_id == "10000"
    assert parsed.title == "标题带-连字符"
    expected = datetime(2026, 11, 4, 23, 22, 39, 540000).timestamp() * 1000
    assert parsed.started_at_ms == int(expected)


def test_parse_rejects_non_recorder_names() -> None:
    assert parse_recording_filename("Maicraft直播-20261105-烤海带.mp4") is None
    assert parse_recording_filename("2026-10-07MC直播录屏.mp4") is None
    assert parse_recording_filename("录制-10000-20261104-232239-540-标题.txt") is None
    assert parse_recording_filename("随便.flv") is None


def test_parse_generic_obs_naming() -> None:
    from src.modules.clipping.recording_matcher import parse_generic_recording_filename

    # OBS 默认命名（空格分隔，秒级无毫秒）
    parsed = parse_generic_recording_filename("2026-11-08 20-00-05.mkv")
    assert parsed is not None
    assert parsed.room_id == ""
    expected = datetime(2026, 11, 8, 20, 0, 5).timestamp() * 1000
    assert parsed.started_at_ms == int(expected)
    # 分隔符兼容连字符/下划线；扩展名覆盖常见录制容器
    for name in ("2026-11-08_20-00-05.mp4", "2026-11-08-20-00-05.flv", "2026-11-08 20-00-05.mov"):
        assert parse_generic_recording_filename(name) is not None, name
    # 分片序号只进排序字段，不动开始时刻
    part2 = parse_generic_recording_filename("2026-11-08 20-00-05 (2).mp4")
    assert part2 is not None
    assert part2.sort_index == 2
    assert part2.started_at_ms == int(expected)
    # 不是日期时间命名的照样拒绝
    assert parse_generic_recording_filename("烤海带.mp4") is None
    assert parse_generic_recording_filename("2026-13-08 20-00-05.mp4") is None


def test_parse_any_prefers_recorder_naming() -> None:
    from src.modules.clipping.recording_matcher import parse_any_recording_filename

    # 录播姬命名优先走专用解析（带房间号与标题）
    parsed = parse_any_recording_filename("录制-10000-20261104-232239-540-测试.flv")
    assert parsed is not None
    assert parsed.room_id == "10000"
    assert parsed.title == "测试"
    # 通用命名兜第二位
    generic = parse_any_recording_filename("2026-11-08 20-00-05.mkv")
    assert generic is not None
    assert generic.room_id == ""
    # 都不认识 → None
    assert parse_any_recording_filename("手工改名.mp4") is None


def test_scan_splits_parsed_and_unmatched_and_excludes_output_dir(tmp_path: Path) -> None:
    parsed_file = _make_file(tmp_path, "录制-10000-20261104-232239-540-测试.flv")
    subdir = tmp_path / "原始录播"
    subdir.mkdir()
    nested = _make_file(subdir, "录制-10000-20261104-232756-448-测试.mp4")
    renamed = _make_file(tmp_path, "Maicraft直播-20261105-烤海带.mp4")
    ignored = _make_file(tmp_path, "notes.txt")

    output_dir = tmp_path / "切片"
    output_dir.mkdir()
    product = _make_file(output_dir, "录制-10000-20261104-232239-540-假产物.flv")

    scan = scan_recording_dir(tmp_path, exclude_dirs=[output_dir])
    parsed_paths = {f.path for f in scan.parsed}
    assert parsed_paths == {parsed_file, nested}
    assert renamed in scan.unmatched
    assert ignored not in scan.unmatched
    assert product not in scan.unmatched  # 输出目录整棵被排除
    # 已按开始时刻排序
    starts = [f.started_at_ms for f in scan.parsed]
    assert starts == sorted(starts)


def test_match_files_to_sessions_single_and_multi(tmp_path: Path) -> None:
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    ended = started + 3 * 3600 * 1000
    session = SessionWindow(live_session_id=1, started_at_ms=started, ended_at_ms=ended)

    def file_with_start(hour: int, minute: int, name: str) -> RecordingFile:
        ms = int(datetime(2026, 11, 4, hour, minute).timestamp() * 1000)
        return RecordingFile(path=Path(name), room_id="10000", started_at_ms=ms, title="t")

    f1 = file_with_start(20, 0, "a.flv")
    f2 = file_with_start(21, 30, "b.flv")
    before = file_with_start(19, 55, "c.flv")  # 提前 5 分钟：在余量内，归这场
    other = file_with_start(23, 5, "d.flv")  # 下播之后：不归这场

    matched = match_files_to_sessions([f2, f1, before, other], [session])
    assert matched[1] == [before, f1, f2]  # 按开始时刻排序

    # 进行中场次（ended=None）：开播之后开始的文件都归它
    ongoing = SessionWindow(live_session_id=2, started_at_ms=started, ended_at_ms=None)
    matched_ongoing = match_files_to_sessions([f1, f2, other], [ongoing])
    assert matched_ongoing[2] == [f1, f2, other]


def test_match_no_candidates_leaves_file_out() -> None:
    file = RecordingFile(path=Path("x.flv"), room_id="1", started_at_ms=10**12, title="t")
    session = SessionWindow(live_session_id=1, started_at_ms=10**12 + 3600 * 1000, ended_at_ms=10**12 + 7200 * 1000)
    assert match_files_to_sessions([file], [session]) == {}


def test_extract_filename_date_clue() -> None:
    # 手工改名/导出文件名里的裸日期：分隔符带空格、带切片序号后缀等形态都取到
    assert extract_filename_date("Maicraft直播- 20261122-刷石英机.mp4") == datetime(2026, 11, 22)
    assert extract_filename_date("Maicraft直播-20261120-制作刷石机和守卫村庄_切片000005-003630.mp4") == datetime(
        2026, 11, 20
    )
    # 录播姬形态里房间号段像日期但不合法（1229-09-73）→ 跳过，取后面的合法日期段
    assert extract_filename_date("录制-12290973-20261117-212000-638-测试.mp4") == datetime(2026, 11, 17)
    # 全是非法日期 / 没有 8 位数字段 → None
    assert extract_filename_date("直播-20261332-烤海带.mp4") is None
    assert extract_filename_date("手工改名.mp4") is None
    # 已知误判面：形如日期的房间号/编号会被当日期（只影响推荐排序，人工确认兜底）
    assert extract_filename_date("编号20240115备份.mp4") == datetime(2024, 1, 15)


def test_parse_custom_filename_full_forms() -> None:
    """自定义模板命中：时间范围尾巴忽略、单数字小时、非法日期回退下一条模板。"""
    patterns = ["Maicraft直播-%Y%m%d-%H时%M分"]
    parsed = parse_custom_recording_filename("Maicraft直播-20261123-21时44分至23时08分.mp4", patterns)
    assert parsed is not None
    expected = datetime(2026, 11, 23, 21, 44).timestamp() * 1000
    assert parsed.started_at_ms == int(expected)
    assert parsed.room_id == ""
    assert parsed.title == ""
    assert parsed.sort_index == 0

    # 单数字小时必须可用（strptime 对 %H 接受 1 位）
    single_digit = parse_custom_recording_filename("Maicraft直播-20261107-1时31分03秒至1时31分59秒.mp4", patterns)
    assert single_digit is not None
    assert single_digit.started_at_ms == int(datetime(2026, 11, 7, 1, 31).timestamp() * 1000)

    # 秒与毫秒指令
    seconds = parse_custom_recording_filename("直播-20261201-090503-记录.mp4", ["直播-%Y%m%d-%H%M%S"])
    assert seconds is not None
    assert seconds.started_at_ms == int(datetime(2026, 12, 1, 9, 5, 3).timestamp() * 1000)
    with_ms = parse_custom_recording_filename("rec-20261204090503123.mp4", ["rec-%Y%m%d%H%M%S%f"])
    assert with_ms is not None
    assert with_ms.started_at_ms == int(datetime(2026, 12, 4, 9, 5, 3, 123000).timestamp() * 1000)

    # 非法日期（13 月）：无论哪条模板都值校验不过 → None
    assert parse_custom_recording_filename("直播-20261301-10时00分.mp4", patterns) is None
    # 第一条模板正则不命中时回退到下一条：分隔词不同的两条模板，各接各的文件
    two_patterns = ["直播-%Y%m%d-%H时%M分", "直播-%Y%m%d-%H点%M分"]
    first = parse_custom_recording_filename("直播-20261123-10时05分.mp4", two_patterns)
    assert first is not None
    assert first.started_at_ms == int(datetime(2026, 11, 23, 10, 5).timestamp() * 1000)
    second = parse_custom_recording_filename("直播-20261123-10点05分.mp4", two_patterns)
    assert second is not None
    assert second.started_at_ms == int(datetime(2026, 11, 23, 10, 5).timestamp() * 1000)


def test_parse_custom_filename_pattern_order() -> None:
    """两条模板都能命中时按列表顺序取第一条。"""
    # "直播-20261123214455" 两条模板前缀都能命中：短模板读到 21:44，长模板读到 21:44:55
    name = "直播-20261123214455.mp4"
    longer_first = parse_custom_recording_filename(name, ["直播-%Y%m%d%H%M%S", "直播-%Y%m%d%H%M"])
    shorter_first = parse_custom_recording_filename(name, ["直播-%Y%m%d%H%M", "直播-%Y%m%d%H%M%S"])
    assert longer_first is not None
    assert longer_first.started_at_ms == int(datetime(2026, 11, 23, 21, 44, 55).timestamp() * 1000)
    assert shorter_first is not None
    assert shorter_first.started_at_ms == int(datetime(2026, 11, 23, 21, 44).timestamp() * 1000)


def test_parse_custom_filename_skips_invalid_patterns() -> None:
    """非法模板不抛错，只跳过，不影响后面的合法模板。"""
    # 依次含：缺 %H%M 的模板（缺时刻的文件名无法自动归场）、未支持指令 %A、合法模板
    patterns = ["直播-%Y%m%d", "直播-%Y%m%d-%A", "直播-%Y%m%d-%H时%M分"]
    assert parse_custom_recording_filename("直播-20261123-21时44分.mp4", patterns) is not None
    assert parse_custom_recording_filename("随便.mp4", patterns) is None


def test_parse_custom_filename_escapes_regex_metacharacters() -> None:
    """模板里的正则元字符按字面处理，不当通配。"""
    patterns = ["直播(记).%Y-%m-%d-%H-%M"]
    parsed = parse_custom_recording_filename("直播(记).2026-11-23-21-44-结尾.mp4", patterns)
    assert parsed is not None
    assert parsed.started_at_ms == int(datetime(2026, 11, 23, 21, 44).timestamp() * 1000)
    # 括号/点当通配时也能匹配的形态（如"直播X记"）必须被拒绝
    assert parse_custom_recording_filename("直播X记2026-11-23-21-44.mp4", patterns) is None


def test_parse_custom_filename_literal_percent() -> None:
    """%% 转成字面百分号。"""
    parsed = parse_custom_recording_filename("100%直播-20261123-2144.mp4", ["100%%直播-%Y%m%d-%H%M"])
    assert parsed is not None
    assert parsed.started_at_ms == int(datetime(2026, 11, 23, 21, 44).timestamp() * 1000)


def test_parse_any_chain_with_custom_patterns() -> None:
    """解析链：录播姬/通用命名不受自定义模板影响，手工命名走模板。"""
    patterns = ["直播-%Y%m%d-%H时%M分"]
    # 录播姬命名仍走专用解析，带房间号与标题
    recorder = parse_any_recording_filename("录制-10000-20261104-232239-540-测试.flv", patterns)
    assert recorder is not None
    assert recorder.room_id == "10000"
    # 通用命名仍走通用解析
    generic = parse_any_recording_filename("2026-11-08 20-00-05.mkv", patterns)
    assert generic is not None
    assert generic.started_at_ms == int(datetime(2026, 11, 8, 20, 0, 5).timestamp() * 1000)
    # 手工命名走模板；不带模板时认不出
    manual = "直播-20261123-21时44分.mp4"
    assert parse_any_recording_filename(manual) is None
    parsed = parse_any_recording_filename(manual, patterns)
    assert parsed is not None
    assert parsed.started_at_ms == int(datetime(2026, 11, 23, 21, 44).timestamp() * 1000)


def test_scan_with_custom_patterns(tmp_path: Path) -> None:
    """目录扫描透传自定义模板：配了模板进 parsed，不配留在 unmatched。"""
    manual = _make_file(tmp_path, "Maicraft直播-20261123-21时44分至23时08分.mp4")

    without = scan_recording_dir(tmp_path)
    assert manual in without.unmatched

    with_patterns = scan_recording_dir(tmp_path, custom_patterns=["Maicraft直播-%Y%m%d-%H时%M分"])
    assert with_patterns.unmatched == []
    assert len(with_patterns.parsed) == 1
    assert with_patterns.parsed[0].started_at_ms == int(datetime(2026, 11, 23, 21, 44).timestamp() * 1000)


def test_extract_filename_date_delimited_form() -> None:
    """连字符/下划线/点分隔的日期形态兜底；8 位形态仍优先。"""
    assert extract_filename_date("Maicraft直播-2026-10-14.mp4") == datetime(2026, 10, 14)
    assert extract_filename_date("2026-10-07MC直播录屏.mp4") == datetime(2026, 10, 7)
    assert extract_filename_date("直播_2026_10_07_备份.mp4") == datetime(2026, 10, 7)
    # 非法分隔日期 → None；两侧贴数字的段不当日期截取
    assert extract_filename_date("直播-2026-13-40.mp4") is None
    assert extract_filename_date("编号12026-10-07.mp4") is None
    # 8 位数字段仍优先于分隔形态
    assert extract_filename_date("2026-10-07-直播20261122.mp4") == datetime(2026, 11, 22)
