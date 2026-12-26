"""RoomState：热度滑动窗口、冷场判定、字符级话题聚合（去停用词）、话题摘要消费、观看人数推送、点赞窗口"""

from __future__ import annotations

from src.agents.streamer.room_state import (
    ENTER_DEDUP_MS,
    ENTER_WINDOW_MS,
    HEAT_HIGH_THRESHOLD_MPS,
    HEAT_LOW_THRESHOLD_MPS,
    HEAT_WINDOW_MS,
    LIKE_WINDOW_MS,
    RoomState,
)


class _Msg:
    def __init__(self, text: str) -> None:
        self.content = text


def test_initial_state_cold_detection_speech_and_message_counting() -> None:
    room = RoomState()
    snap = room.get_snapshot(now_ms=1_000)
    assert snap.heat == "low" and snap.topics == [] and room.is_cold(1000, now_ms=10_000) is True  # 没有消息一直冷场
    assert room.last_speech_ms is None
    room.record_speech(now_ms=5_000)
    assert room.last_speech_ms == 5_000

    room.update(_Msg("hi"), now_ms=1_000)
    assert room.is_cold(500, now_ms=2_000) is True and room.is_cold(500, now_ms=1_300) is False
    room.update(_Msg("hi again"), now_ms=HEAT_WINDOW_MS + 10_000)
    assert room.total_message_count == 2  # 累计计数不随窗口裁剪回退


def test_topics_are_char_frequencies_without_stopwords() -> None:
    room = RoomState()
    for text in ("主播好可爱", "主播好可爱", "主播好厉害"):
        room.update(_Msg(text), now_ms=1_000)
    assert {"主", "播", "好"} <= set(room.get_snapshot(now_ms=1_000).topics)

    stop = RoomState()
    stop.update(_Msg("的了吗啊呀呢吧哦呐"), now_ms=1_000)
    stop.update(_Msg("的的吗"), now_ms=2_000)
    assert not {"的", "吗"} & set(stop.get_snapshot(now_ms=2_000).topics)  # 停用词不进 top_k


def test_heat_follows_message_rate_inside_the_sliding_window() -> None:
    assert HEAT_LOW_THRESHOLD_MPS < HEAT_HIGH_THRESHOLD_MPS and HEAT_WINDOW_MS == 60_000  # 防误改

    busy = RoomState()
    for i in range(5):  # 1 秒内 5 条 → 远超高热阈值
        busy.update(_Msg(f"msg{i}"), now_ms=1_000 + i * 200)
    assert busy.get_snapshot(now_ms=1_800).heat == "high"

    quiet = RoomState()
    quiet.update(_Msg("hello"), now_ms=1_000)
    assert quiet.get_snapshot(now_ms=60_000).heat == "low"  # 60 秒 1 条，低于低热阈值


def test_topic_summary_is_consumed_once_until_the_background_writes_a_new_one() -> None:
    room = RoomState()
    room.set_topic_summary("观众在聊游戏", now_ms=1_000)
    snap = room.get_snapshot(now_ms=1_000)
    assert (snap.topic_summary, snap.topic_summary_at_ms) == ("观众在聊游戏", 1_000)

    assert room.consume_topic_summary() == "观众在聊游戏"  # 规划器侧取走即清空，同一段摘要不在多轮请求里重复注入
    assert room.consume_topic_summary() == ""
    snap = room.get_snapshot(now_ms=2_000)
    assert (snap.topic_summary, snap.topic_summary_at_ms) == ("", 0)


def test_audience_total_is_zero_until_pushed_and_the_latest_push_wins() -> None:
    room = RoomState()
    snap = room.get_snapshot(now_ms=1_000)
    assert (snap.audience_total, snap.audience_total_at_ms) == (0, 0)  # 语义是"未知"而非"没人看"

    room.set_audience_total(100, now_ms=1_000)
    room.set_audience_total(150, now_ms=2_000)
    snap = room.get_snapshot(now_ms=3_000)
    assert (snap.audience_total, snap.audience_total_at_ms) == (150, 2_000)  # 变化即推，最后一次推送即当前状态


def test_unwelcomed_enter_refreshes_after_render_window_instead_of_30min_lockout() -> None:
    """未欢迎观众仅在渲染窗口内防刷屏去重；过渲染窗口后再次进房允许刷新重新进入待欢迎名单，不被 30 分钟去重锁死。"""
    room = RoomState()
    t0 = 1_000_000

    # 首次进房：进入待欢迎名单
    assert room.record_enter("u_new", "新观众", now_ms=t0) is True
    assert room.recent_unwelcomed_enters(now_ms=t0 + 10_000) == [("u_new", "新观众")]

    # 渲染窗口（90s）内反复进出：短时防刷屏忽略，不重复追加
    assert room.record_enter("u_new", "新观众", now_ms=t0 + 20_000) is False
    assert room.recent_unwelcomed_enters(now_ms=t0 + 20_000) == [("u_new", "新观众")]

    # 14 分钟后（远超 90s 渲染窗口、但仍小于 30 分钟 ENTER_DEDUP_MS）：此前漏迎未进已欢迎表，再次进房必须允许刷新
    t_reenter = t0 + 14 * 60_000
    assert ENTER_WINDOW_MS < (t_reenter - t0) < ENTER_DEDUP_MS
    assert room.recent_unwelcomed_enters(now_ms=t_reenter - 1_000) == []
    assert room.record_enter("u_new", "新观众", now_ms=t_reenter) is True
    assert room.recent_unwelcomed_enters(now_ms=t_reenter) == [("u_new", "新观众")]

    # 一旦核销为已欢迎，本场内再次进房不再进入待欢迎名单
    room.note_spoken("欢迎新观众进来坐呀！")
    assert room.is_welcomed(user_id="u_new", user_name="新观众") is True
    assert room.record_enter("u_new", "新观众", now_ms=t_reenter + ENTER_DEDUP_MS + 10_000) is False
    assert room.recent_unwelcomed_enters(now_ms=t_reenter + ENTER_DEDUP_MS + 10_000) == []


def test_welcomed_viewer_leaves_unwelcomed_injection_channels() -> None:
    """欢迎完成后，观众同时退出两条 planner 注入通道：待欢迎进房名单与活跃度行的进房段。

    场次99 现场案例的回归断言：轻量欢迎通道出声欢迎后，planner 决策上下文里
    不得再以"未欢迎进房"形态出现这位观众。
    """
    room = RoomState()
    t0 = 1_000_000
    assert room.record_enter("u_a", "辞雾观众", now_ms=t0) is True

    # 欢迎前：两条注入通道都带她
    assert room.recent_unwelcomed_enters(now_ms=t0 + 5_000) == [("u_a", "辞雾观众")]
    assert "近 90 秒进房：辞雾观众" in room.activity_line(now_ms=t0 + 5_000)

    # 轻量欢迎通道出声即核销已欢迎
    room.mark_welcomed(user_id="u_a", user_name="辞雾观众")

    # 欢迎后：名单与活跃度行都不再以未欢迎形态注入
    assert room.recent_unwelcomed_enters(now_ms=t0 + 10_000) == []
    assert "近 90 秒进房" not in room.activity_line(now_ms=t0 + 10_000)
    assert room.is_welcomed(user_id="u_a", user_name="辞雾观众") is True


def test_like_window_accumulates_and_expires_without_touching_heat() -> None:
    """点赞窗口按聚合次数累加、按 60 秒窗口裁剪；只进快照数据，不改热度分级。"""
    assert LIKE_WINDOW_MS == HEAT_WINDOW_MS == 60_000  # 与热度窗口同规格（定案口径），防误改
    room = RoomState()
    room.record_like(3, now_ms=1_000)
    room.record_like(5, now_ms=2_000)
    assert room.get_snapshot(now_ms=2_500).like_count_60s == 8

    # 窗口滑出：60 秒前的样本不再计入
    assert room.get_snapshot(now_ms=1_000 + LIKE_WINDOW_MS + 2_000).like_count_60s == 0

    # 点赞不改变热度：窗口内只有点赞、没有弹幕时热度仍是 low
    assert room.get_snapshot(now_ms=3_000).heat == "low"

    # 非正数推送不计（采集器层滤 0，这里防负值穿透）
    room.record_like(0, now_ms=3_000)
    room.record_like(-1, now_ms=3_000)
    assert room.get_snapshot(now_ms=3_000).like_count_60s == 0


def test_like_window_is_cleared_on_session_reset() -> None:
    room = RoomState()
    room.record_like(4, now_ms=1_000)
    room.reset_session()
    assert room.get_snapshot(now_ms=1_500).like_count_60s == 0


def test_note_spoken_marks_welcomed_from_short_form_mention() -> None:
    """任一出口口播用昵称的尾字双字简称欢迎时同样核销已欢迎名单。

    场107 形态：进房名单记「超级邪恶老马」，规划器口播说「老马也来了，欢迎欢迎」——
    简称也要核销，另一出口不再重复欢迎。
    """
    room = RoomState()
    t0 = 1_000_000
    assert room.record_enter("u_ma", "超级邪恶老马", now_ms=t0) is True
    assert room.is_welcomed(user_id="u_ma", user_name="超级邪恶老马") is False

    room.note_spoken("哟，老马也来了，欢迎欢迎。")

    assert room.is_welcomed(user_id="u_ma", user_name="超级邪恶老马") is True
    assert room.recent_unwelcomed_enters(now_ms=t0 + 1_000) == []


def test_welcomed_list_is_cleared_on_session_reset() -> None:
    """场次结算清零本场已欢迎名单：下一场同一位观众重新进入待欢迎名单、可再次欢迎。"""
    room = RoomState()
    room.record_enter("u_a", "观众甲", now_ms=1_000)
    room.mark_welcomed(user_id="u_a", user_name="观众甲")
    assert room.is_welcomed(user_id="u_a", user_name="观众甲") is True

    room.reset_session()

    assert room.is_welcomed(user_id="u_a", user_name="观众甲") is False
    assert room.record_enter("u_a", "观众甲", now_ms=2_000) is True
    assert room.recent_unwelcomed_enters(now_ms=2_100) == [("u_a", "观众甲")]
