"""切片 API：录播匹配读面、段增删改查、切割受理与组件缺席语义。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from types import SimpleNamespace

from src.modules.clipping.cutter import ClipCutError, ClipMediaTimeInfo, CutPortion
from src.modules.session.manager import default_session_title
from src.modules.clipping.overrides import RecordingOverrideStore
from src.modules.clipping.config_schema import ClippingConfigSchema
from src.modules.clipping.service import ClippingService
from tests.dashboard.fakes import FakeClipSelector


def _recording_name(started_at_ms: int, title: str = "测试") -> str:
    stamp = datetime.fromtimestamp(started_at_ms / 1000)
    return f"录制-10000-{stamp.strftime('%Y%m%d-%H%M%S')}-{stamp.microsecond // 1000:03d}-{title}.flv"


def _service(
    store, event_bus, recording_dir: Path, *, cutter=None, overrides: Path | None = None, selector=None
) -> ClippingService:
    # 人工覆盖存储默认落测试录播目录（json 不在视频扫描范围）：不传就写默认
    # 路径 data/clipping/overrides.json 会读写本机真数据文件，测试间互相污染
    return ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=None,
        config=ClippingConfigSchema(enabled=True, recording_dir=str(recording_dir)),
        cutter=cutter,
        override_store=RecordingOverrideStore(overrides if overrides else recording_dir / "overrides.json"),
        selector=selector,
    )


class _FakeCutter:
    """受控切割替身：记录调用，按 fail 开关决定出片还是抛错；含预览重封装替身。

    media_info / media_by_name 控制自动识别探测（文件名解析失败的文件
    ffprobe 读 creation_time 与时长）的返回；probe_calls 记录探测过的文件名。
    """

    def __init__(
        self,
        *,
        fail: bool = False,
        remux_fail: bool = False,
        media_info: ClipMediaTimeInfo | None = None,
        media_by_name: dict[str, ClipMediaTimeInfo] | None = None,
    ) -> None:
        self.calls: list[Path] = []
        self.remux_calls: list[Path] = []
        self.fail = fail
        self.remux_fail = remux_fail
        self.media_info = media_info
        self.media_by_name = media_by_name or {}
        self.probe_calls: list[str] = []

    async def cut(self, portion: CutPortion, output: Path, *, log_dir: Path) -> Path:
        if self.fail:
            raise ClipCutError("假切割失败")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"fake-clip")
        self.calls.append(output)
        return output

    async def remux_range_to_mp4(
        self, source: Path, output: Path, *, start_s: float, duration_s: float, log_dir: Path
    ) -> Path:
        if self.remux_fail:
            raise ClipCutError("假段级重封装失败")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(f"fake-range-{start_s:.0f}-{duration_s:.0f}".encode())
        self.remux_calls.append(output)
        return output

    async def remux_to_mp4(self, source: Path, output: Path, *, log_dir: Path) -> Path:
        if self.remux_fail:
            raise ClipCutError("假重封装失败")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"fake-mp4-preview")
        self.remux_calls.append(output)
        return output

    async def probe_media_info(self, source: Path) -> ClipMediaTimeInfo | None:
        self.probe_calls.append(source.name)
        if source.name in self.media_by_name:
            return self.media_by_name[source.name]
        return self.media_info

    async def probe_creation_time_ms(self, source: Path) -> int | None:
        info = await self.probe_media_info(source)
        return info.creation_time_ms if info is not None else None


async def test_clips_sessions_lists_matched(store, event_bus, tmp_path: Path, api) -> None:
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started, title="一场测试")
    default_started = started + 3_600_000
    default_session_id = await store.sessions.insert_live_session(
        started_at_ms=default_started, title=default_session_title(default_started)
    )
    await store.sessions.update_live_session_overview(
        live_session_id=session_id, overview="这场刷了石英机", updated_at_ms=started
    )
    await store.sessions.update_live_session_notes(
        live_session_id=session_id, notes="这场是接口透传验证用备注", updated_at_ms=started
    )
    (tmp_path / _recording_name(started)).write_bytes(b"x")
    (tmp_path / "手工改名.mp4").write_bytes(b"x")  # 解析不了 → unmatched

    service = _service(store, event_bus, tmp_path, cutter=_FakeCutter())  # 探测恒 None：保持 unmatched
    client = await api(clipping_service=service)
    resp = await client.get("/api/v1/clips/sessions")
    assert resp.status_code == 200
    body = resp.json()
    # 列表按开播时间倒序：默认标题场在后开的先头
    assert [item["live_session_id"] for item in body["sessions"]] == [default_session_id, session_id]
    assert body["sessions"][0]["title"] is None  # 默认时间名在读模型置空，接口不出现
    assert body["sessions"][1]["file_count"] == 1
    assert body["sessions"][1]["overview"] == "这场刷了石英机"
    assert body["sessions"][1]["notes"] == "这场是接口透传验证用备注"
    assert body["sessions"][1]["title"] == "一场测试"  # 自定义标题原样下发

    detail = await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")
    assert detail.status_code == 200
    files = detail.json()["files"]
    unmatched = detail.json()["unmatched_files"]
    assert len(files) == 1
    assert files[0]["file_name"].startswith("录制-10000-")
    assert [u["file_name"] for u in unmatched] == ["手工改名.mp4"]


async def test_segments_crud_and_cut_without_files(store, event_bus, tmp_path: Path, api) -> None:
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    service = _service(store, event_bus, tmp_path)  # 空目录：无录播文件
    client = await api(clipping_service=service)

    created = await client.post(
        f"/api/v1/clips/sessions/{session_id}/segments",
        json={"start_ms": started + 1000, "end_ms": started + 61_000, "title": "手建"},
    )
    assert created.status_code == 200
    segment_id = created.json()["segment"]["id"]

    listed = await client.get(f"/api/v1/clips/sessions/{session_id}/segments")
    assert [s["id"] for s in listed.json()["segments"]] == [segment_id]

    updated = await client.put(f"/api/v1/clips/segments/{segment_id}", json={"title": "改名", "status": "confirmed"})
    assert updated.json()["segment"]["title"] == "改名"

    deleted = await client.delete(f"/api/v1/clips/segments/{segment_id}")
    assert deleted.json()["deleted"] is True

    # 该场没有录播文件 → 切割受理 422 可读错误
    cut = await client.post(f"/api/v1/clips/sessions/{session_id}/cut", json={"segment_ids": [1]})
    assert cut.status_code == 422

    # 起止颠倒 → 422
    bad = await client.post(
        f"/api/v1/clips/sessions/{session_id}/segments",
        json={"start_ms": started + 5000, "end_ms": started + 1000},
    )
    assert bad.status_code == 422

    # 单边改动撞 end>=start CHECK 也走 422（不是 500）
    created2 = await client.post(
        f"/api/v1/clips/sessions/{session_id}/segments",
        json={"start_ms": started + 1000, "end_ms": started + 61_000},
    )
    segment2 = created2.json()["segment"]["id"]
    one_sided = await client.put(f"/api/v1/clips/segments/{segment2}", json={"start_ms": started + 120_000})
    assert one_sided.status_code == 422


async def test_segment_merge_guards_and_roundtrip(store, event_bus, tmp_path: Path, api) -> None:
    """段合并：区间取并集、被并行删除；跨场/状态/吞第三段的守卫给可读 422。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    other_session_id = await store.sessions.insert_live_session(started_at_ms=started + 86_400_000)
    service = _service(store, event_bus, tmp_path)
    client = await api(clipping_service=service)

    async def make_segment(session: int, start_off: int, end_off: int, title: str) -> dict:
        resp = await client.post(
            f"/api/v1/clips/sessions/{session}/segments",
            json={"start_ms": started + start_off, "end_ms": started + end_off, "title": title},
        )
        assert resp.status_code == 200
        return resp.json()["segment"]

    first = await make_segment(session_id, 60_000, 180_000, "前段")
    second = await make_segment(session_id, 180_000, 300_000, "后段")

    # 常规合并（首尾相接）：区间取并集、标题沿用保留段、后段行删除
    resp = await client.post(f"/api/v1/clips/segments/{first['id']}/merge", json={"other_id": second["id"]})
    assert resp.status_code == 200
    merged = resp.json()["segment"]
    assert (merged["start_ms"], merged["end_ms"], merged["title"]) == (started + 60_000, started + 300_000, "前段")
    listed = (await client.get(f"/api/v1/clips/sessions/{session_id}/segments")).json()["segments"]
    assert [s["id"] for s in listed] == [first["id"]]

    # 404：另一段不存在
    missing = await client.post(f"/api/v1/clips/segments/{first['id']}/merge", json={"other_id": 99999})
    assert missing.status_code == 404

    # 跨场 422
    foreign = await make_segment(other_session_id, 60_000, 180_000, "别场段")
    cross = await client.post(f"/api/v1/clips/segments/{first['id']}/merge", json={"other_id": foreign["id"]})
    assert cross.status_code == 422
    assert "场次" in cross.json()["detail"]

    # 状态守卫：已出片的段不能合并
    done_seg = await make_segment(session_id, 300_000, 360_000, "已出段")
    await client.put(f"/api/v1/clips/segments/{done_seg['id']}", json={"status": "done"})
    done_guard = await client.post(f"/api/v1/clips/segments/{first['id']}/merge", json={"other_id": done_seg["id"]})
    assert done_guard.status_code == 422

    # 吞第三段 422：甲∪乙的区间里有丙（非弃用）→ 点名拦下
    first_of_three = await make_segment(session_id, 400_000, 520_000, "甲")
    second_of_three = await make_segment(session_id, 520_000, 640_000, "乙")
    third_of_three = await make_segment(session_id, 560_000, 700_000, "丙")
    swallowed = await client.post(
        f"/api/v1/clips/segments/{first_of_three['id']}/merge", json={"other_id": second_of_three["id"]}
    )
    assert swallowed.status_code == 422
    assert "丙" in swallowed.json()["detail"]

    # 丙弃用后不再算障碍：同一次合并成功
    await client.put(f"/api/v1/clips/segments/{third_of_three['id']}", json={"status": "dismissed"})
    ok = await client.post(
        f"/api/v1/clips/segments/{first_of_three['id']}/merge", json={"other_id": second_of_three["id"]}
    )
    assert ok.status_code == 200
    assert ok.json()["segment"]["end_ms"] == started + 640_000


async def test_cut_accepts_immediately_and_runs_in_background(store, event_bus, tmp_path: Path, api) -> None:
    """切割是受理制：HTTP 立即返回段数，ffmpeg 在后台任务里逐段执行并回填状态。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    (tmp_path / _recording_name(started)).write_bytes(b"x")
    cutter = _FakeCutter()
    service = _service(store, event_bus, tmp_path, cutter=cutter)
    client = await api(clipping_service=service)

    created = await client.post(
        f"/api/v1/clips/sessions/{session_id}/segments",
        json={"start_ms": started + 1000, "end_ms": started + 31_000, "title": "要切的"},
    )
    segment_id = created.json()["segment"]["id"]

    cut = await client.post(f"/api/v1/clips/sessions/{session_id}/cut", json={"segment_ids": [segment_id]})
    assert cut.status_code == 200
    assert cut.json()["accepted"] == 1

    # 后台任务完成：段状态到 done，产物路径回填（汇合任务本身，不猜完成时机）
    await service.wait_background_tasks_done()
    segments = (await client.get(f"/api/v1/clips/sessions/{session_id}/segments")).json()["segments"]
    assert segments[0]["status"] == "done"
    assert segments[0]["output_path"].endswith(".mp4")
    assert len(cutter.calls) == 1

    # 失败路径：切割替身抛错 → 状态 failed + 可读原因
    failing = _FakeCutter(fail=True)
    service2 = _service(store, event_bus, tmp_path, cutter=failing)
    client = await api(clipping_service=service2)
    cut2 = await client.post(f"/api/v1/clips/sessions/{session_id}/cut", json={"segment_ids": [segment_id]})
    assert cut2.json()["accepted"] == 1
    await service2.wait_background_tasks_done()
    segments = (await client.get(f"/api/v1/clips/sessions/{session_id}/segments")).json()["segments"]
    assert segments[0]["status"] == "failed"
    assert "假切割失败" in segments[0]["error_message"]


async def test_select_accepts_immediately_and_replaces_in_background(store, event_bus, tmp_path: Path, api) -> None:
    """AI 选段是受理制：HTTP 立即受理，LLM 在后台跑完后整批替换该场 AI 段。

    同步等待形态会让 LLM 长调用占住请求、撞 HTTP 客户端超时（前端报失败但
    后端照常落库，重试即段重复），此处锁"受理即返回、结果经任务终态暴露"。
    """
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    suggestions = [
        SimpleNamespace(start_ms=started + 10_000, end_ms=started + 40_000, title="开场", reason="开场白"),
        SimpleNamespace(start_ms=started + 60_000, end_ms=started + 90_000, title="整活", reason="高潮段"),
    ]
    selector = FakeClipSelector(suggestions=suggestions)
    service = _service(store, event_bus, tmp_path, selector=selector)
    client = await api(clipping_service=service)

    resp = await client.post(f"/api/v1/clips/sessions/{session_id}/select", json={"selection_hint": "找开场互动"})
    assert resp.status_code == 200
    assert resp.json()["accepted"] is True

    await service.wait_background_tasks_done()
    segments = (await client.get(f"/api/v1/clips/sessions/{session_id}/segments")).json()["segments"]
    assert [s["title"] for s in segments] == ["开场", "整活"]
    assert all(s["origin"] == "ai" for s in segments)
    assert selector.calls == [session_id]
    assert selector.hints == ["找开场互动"]  # 运营补充指示透传到选段器

    # LLM 未装配 → 受理即 422 可读错误，不派任务
    service2 = _service(store, event_bus, tmp_path)
    client2 = await api(clipping_service=service2)
    denied = await client2.post(f"/api/v1/clips/sessions/{session_id}/select", json={})
    assert denied.status_code == 422
    assert "AI 选段" in denied.json()["detail"]

    # 失败路径：受理成功，selector 抛错在后台暴露；既有段不被误删
    failing = FakeClipSelector(error=RuntimeError("模型超时"))
    service3 = _service(store, event_bus, tmp_path, selector=failing)
    client3 = await api(clipping_service=service3)
    accepted = await client3.post(f"/api/v1/clips/sessions/{session_id}/select", json={})
    assert accepted.status_code == 200
    await service3.wait_background_tasks_done()
    segments = (await client3.get(f"/api/v1/clips/sessions/{session_id}/segments")).json()["segments"]
    assert len(segments) == 2  # 替换未发生，段保持原状


async def test_session_density_buckets_and_clamp(store, event_bus, tmp_path: Path, api) -> None:
    """密度端点：按桶计数从场起点补零成连续数组；桶宽夹取；未知场次 404。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started + 300_000)
    # 桶命中：0 桶 2 条、1~3 桶 0 条（补零）、4 桶 1 条、5 桶（恰为收播时刻）1 条
    for offset in (5_000, 10_000, 250_000, 300_000):
        await store.chat.insert_live_chat(
            live_session_id=session_id,
            timestamp_ms=started + offset,
            sender_role="viewer",
            content="弹幕",
            message_type="danmaku",
        )

    service = _service(store, event_bus, tmp_path)
    client = await api(clipping_service=service)
    resp = await client.get(f"/api/v1/clips/sessions/{session_id}/density?bucket_seconds=60")
    assert resp.status_code == 200
    body = resp.json()
    assert body["live_session_id"] == session_id
    assert body["bucket_ms"] == 60_000
    assert body["started_at_ms"] == started
    assert body["counts"] == [2, 0, 0, 0, 1, 1]  # 300 秒场 / 60 秒桶 = (300000//60000)+1 = 6 桶

    # 桶宽夹取：超界入参收到 10~300 秒
    clamped = await client.get(f"/api/v1/clips/sessions/{session_id}/density?bucket_seconds=9999")
    assert clamped.json()["bucket_ms"] == 300_000

    # 未知场次 404
    missing = await client.get("/api/v1/clips/sessions/999999/density")
    assert missing.status_code == 404


async def test_reveal_output_validates_subtree(store, event_bus, tmp_path: Path, api, monkeypatch) -> None:
    """产物定位：目录子树内且存在才调起文件管理器；越界/缺失 422。"""
    calls: list[list[str]] = []
    monkeypatch.setattr("src.modules.clipping.service.subprocess.Popen", lambda cmd, **kwargs: calls.append(cmd))
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    await store.sessions.insert_live_session(started_at_ms=started)
    service = _service(store, event_bus, tmp_path)
    output_file = service.output_dir / "切片-开场.mp4"
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_bytes(b"clip")
    client = await api(clipping_service=service)

    ok_resp = await client.post("/api/v1/clips/outputs/reveal", json={"path": str(output_file)})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["opened"] is True
    # Windows 与 macOS 定位到文件本身；Linux 没有通用的定位到文件的命令，打开它所在的文件夹
    assert calls and Path(calls[0][-1]).resolve() in (output_file.resolve(), service.output_dir.resolve())

    outside = tmp_path.parent / "外面.mp4"
    outside.write_bytes(b"x")
    escape = await client.post("/api/v1/clips/outputs/reveal", json={"path": str(outside)})
    assert escape.status_code == 422

    missing = await client.post(
        "/api/v1/clips/outputs/reveal",
        json={"path": str(service.output_dir / "不存在.mp4")},
    )
    assert missing.status_code == 422
    assert len(calls) == 1  # 两笔失败都没有调起文件管理器


async def test_metadata_fallback_recovers_custom_named_recording(store, event_bus, tmp_path: Path, api) -> None:
    """文件名解析失败的 OBS 录像自动读容器 creation_time 归场；结果进内存缓存。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started + 3600_000)
    custom_name = "我的OBS录像 20261104-200500-杂鱼命名.mkv"
    (tmp_path / custom_name).write_bytes(b"x")  # 文件名解析不出时刻
    cutter = _FakeCutter(
        media_by_name={custom_name: ClipMediaTimeInfo(creation_time_ms=started + 300_000, duration_s=None)}
    )
    service = _service(store, event_bus, tmp_path, cutter=cutter)
    client = await api(clipping_service=service)

    sessions = (await client.get("/api/v1/clips/sessions")).json()["sessions"]
    assert sessions[0]["live_session_id"] == session_id
    assert sessions[0]["file_count"] == 1

    detail = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert [f["file_name"] for f in detail["files"]] == [custom_name]
    assert detail["files"][0]["started_at_ms"] == started + 300_000
    assert detail["files"][0]["started_at_source"] == "metadata"
    assert detail["unmatched_files"] == []
    assert cutter.probe_calls == [custom_name]

    # 文件没变：第二次扫描命中内存缓存，不再跑 ffprobe
    (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings"))
    assert cutter.probe_calls == [custom_name]


async def test_inferred_fallback_recovers_by_mtime_minus_duration(store, event_bus, tmp_path: Path, api) -> None:
    """容器没有 creation_time 但有时长：修改时间−时长 推算开始，唯一落进某场
    时间窗就自动归场（标 inferred）；推算落窗外的保持待归档并附推断信息。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started + 7200_000)

    rec_name = "自定义命名-能推断.mkv"
    rec_path = tmp_path / rec_name
    rec_path.write_bytes(b"x")
    duration_s = 1800.0  # 推算开始 = mtime − 30 分钟；把 mtime 拨到场次窗内
    in_window_mtime = started + 3600_000 + int(duration_s * 1000)
    import os

    os.utime(rec_path, (in_window_mtime / 1000, in_window_mtime / 1000))

    out_name = "自定义命名-推算落窗外.mkv"
    out_path = tmp_path / out_name
    out_path.write_bytes(b"x")
    out_mtime = started + 7200_000 + 3600_000 * 24 * 30  # 场次结束 30 天后
    os.utime(out_path, (out_mtime / 1000, out_mtime / 1000))

    cutter = _FakeCutter(
        media_by_name={
            rec_name: ClipMediaTimeInfo(creation_time_ms=None, duration_s=duration_s),
            out_name: ClipMediaTimeInfo(creation_time_ms=None, duration_s=1800.0),
        }
    )
    service = _service(store, event_bus, tmp_path, cutter=cutter)
    client = await api(clipping_service=service)

    detail = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert [f["file_name"] for f in detail["files"]] == [rec_name]
    assert detail["files"][0]["started_at_source"] == "inferred"
    assert detail["files"][0]["started_at_ms"] == in_window_mtime - int(duration_s * 1000)
    # 推算落窗外：留待归档，附推断信息供选择器展示
    assert [u["file_name"] for u in detail["unmatched_files"]] == [out_name]
    candidate = detail["unmatched_files"][0]
    assert candidate["duration_s"] == 1800.0
    assert candidate["mtime_ms"] == out_mtime
    assert candidate["inferred_start_ms"] == out_mtime - 1800_000
    assert candidate["inferred_end_ms"] == out_mtime


async def test_metadata_fallback_keeps_unmatched_and_zero_match_session_visible(
    store, event_bus, tmp_path: Path, api
) -> None:
    """容器没有 creation_time（FLV 典型）→ 保持未识别走人工指派；
    零匹配场次也要出现在列表里——否则这种场次在页面上没有入口（死锁）。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started + 3600_000)
    (tmp_path / "手工改名.flv").write_bytes(b"x")
    service = _service(
        store, event_bus, tmp_path, overrides=tmp_path / "overrides.json", cutter=_FakeCutter(media_info=None)
    )
    client = await api(clipping_service=service)

    sessions = (await client.get("/api/v1/clips/sessions")).json()["sessions"]
    assert [s["live_session_id"] for s in sessions] == [session_id]
    assert sessions[0]["file_count"] == 0

    detail = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert detail["files"] == []
    assert [u["file_name"] for u in detail["unmatched_files"]] == ["手工改名.flv"]

    # 人工指派后：文件以人工时刻进生效组，场次有文件
    assigned = await client.post(
        f"/api/v1/clips/sessions/{session_id}/recordings/assign",
        json={"path": str(tmp_path / "手工改名.flv"), "start_ms": started + 60_000},
    )
    assert assigned.status_code == 200
    detail = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert detail["files"][0]["started_at_ms"] == started + 60_000
    assert detail["unmatched_files"] == []


async def test_metadata_fallback_skips_manually_assigned_files(store, event_bus, tmp_path: Path, api) -> None:
    """人工 assign 登记过的文件不参与兜底探测（人工表态优先，时刻以人工为准）。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started + 3600_000)
    custom_name = "不合规命名.mp4"
    (tmp_path / custom_name).write_bytes(b"x")
    # 若被兜底会拿到这个错误时刻（推算开始在场次结束后 30 天，必然落窗外）
    cutter = _FakeCutter(media_info=ClipMediaTimeInfo(creation_time_ms=None, duration_s=1800.0))
    service = _service(store, event_bus, tmp_path, overrides=tmp_path / "overrides.json", cutter=cutter)
    client = await api(clipping_service=service)

    assigned = await client.post(
        f"/api/v1/clips/sessions/{session_id}/recordings/assign",
        json={"path": str(tmp_path / custom_name), "start_ms": started + 60_000},
    )
    assert assigned.status_code == 200

    detail = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert detail["files"][0]["started_at_ms"] == started + 60_000  # 人工时刻，不是兜底时刻
    assert custom_name not in cutter.probe_calls  # 兜底探测根本没跑它


async def test_recording_catalog_lists_all_videos_with_ownership(store, event_bus, tmp_path: Path, api) -> None:
    """目录清单：合法命名与自定义命名都在列，带识别状态与场次归属（选择器数据源）。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started + 3600_000)
    (tmp_path / _recording_name(started)).write_bytes(b"x")
    custom_name = "自定义命名-没识别.mkv"
    (tmp_path / custom_name).write_bytes(b"x")
    dated_name = "Maicraft直播- 20261122-刷石英机.mp4"  # 手工命名：带裸日期，两种完整形态都不匹配
    (tmp_path / dated_name).write_bytes(b"x")
    service = _service(
        store,
        event_bus,
        tmp_path,
        overrides=tmp_path / "overrides.json",
        cutter=_FakeCutter(media_by_name={custom_name: ClipMediaTimeInfo(creation_time_ms=None, duration_s=1800.0)}),
    )
    client = await api(clipping_service=service)

    resp = await client.get("/api/v1/clips/recordings/catalog")
    assert resp.status_code == 200
    catalog = {entry["file_name"]: entry for entry in resp.json()}
    assert len(catalog) == 3

    matched = catalog[_recording_name(started)]
    assert matched["started_at_ms"] == started
    assert matched["started_at_source"] == "filename"
    assert matched["matched_session_ids"] == [session_id]
    assert matched["assigned_session_id"] is None
    assert matched["duration_s"] is None  # 合法名文件不被兜底探测（识别已成功）

    unidentified = catalog[custom_name]
    assert unidentified["started_at_ms"] is None
    assert unidentified["matched_session_ids"] == []
    assert unidentified["duration_s"] == 1800.0
    assert unidentified["inferred_start_ms"] == unidentified["mtime_ms"] - 1800_000
    assert unidentified["filename_date_ms"] is None  # 文件名里没有日期线索

    dated = catalog[dated_name]
    assert dated["started_at_ms"] is None  # 日期线索不参与自动归属
    assert dated["matched_session_ids"] == []
    assert dated["filename_date_ms"] == int(datetime(2026, 11, 22).timestamp() * 1000)
    assert matched["filename_date_ms"] is None  # 识别成功的文件不需要线索

    # 人工指派后：归属翻正
    await client.post(
        f"/api/v1/clips/sessions/{session_id}/recordings/assign",
        json={"path": str(tmp_path / custom_name), "start_ms": started + 60_000},
    )
    catalog = {entry["file_name"]: entry for entry in (await client.get("/api/v1/clips/recordings/catalog")).json()}
    assert catalog[custom_name]["assigned_session_id"] == session_id


async def test_clips_endpoints_503_when_not_assembled(api) -> None:
    client = await api()  # 不挂 clipping_service
    resp = await client.get("/api/v1/clips/sessions")
    assert resp.status_code == 503
    assert "切片" in resp.json()["detail"]


def test_service_skips_subscription_without_recording_dir(event_bus) -> None:
    """enabled 但没配录播目录：start() 不订阅（装配降级），enabled 属性为 False。"""
    service = ClippingService(
        event_bus=event_bus,
        database=None,  # type: ignore[arg-type]
        llm_manager=None,
        config=ClippingConfigSchema(enabled=True, recording_dir=""),
    )
    service.start()  # 不应抛
    service.stop()  # 未订阅时幂等
    assert service.enabled is False


async def test_config_roundtrip_reassembles_without_restart(
    store, event_bus, initialized_config, tmp_path: Path, api
) -> None:
    """页内配置卡闭环：未装配可读配置 → 保存写盘 + 工厂重装配 → 场次接口从 503 变 200。"""

    async def factory():
        raw = initialized_config.get_section("clipping", {}) or {}
        return ClippingService(
            event_bus=event_bus,
            database=store,
            llm_manager=None,
            config=ClippingConfigSchema(**raw),
            # 与 _service 同理：人工覆盖存储隔离到测试目录，不碰本机真数据文件
            override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
        )

    client = await api(config_service=initialized_config, clipping_factory=factory)

    before = await client.get("/api/v1/clips/config")
    assert before.status_code == 200
    assert before.json()["assembled"] is False
    # 未装配时场次接口 503
    assert (await client.get("/api/v1/clips/sessions")).status_code == 503

    recording_dir = tmp_path / "rec"
    recording_dir.mkdir()
    payload = {
        "enabled": True,
        "recording_dir": str(recording_dir),
        "ffmpeg_path": "",
        "output_dir": "",
        "llm_profile": "settle",
        "reencode": False,
        "min_segment_seconds": 30,
        "max_segment_seconds": 300,
    }
    saved = await client.post("/api/v1/clips/config", json=payload)
    assert saved.status_code == 200
    body = saved.json()
    assert body["success"] is True
    assert body["assembled"] is True
    assert body["recording_dir_exists"] is True

    # 免重启：场次接口立即可用；配置写盘落在了 infra.toml（语义读回，不比 TOML 转义形态）
    assert (await client.get("/api/v1/clips/sessions")).status_code == 200
    written = initialized_config.get_section("clipping", {})
    assert written.get("recording_dir") == str(recording_dir)
    assert written.get("enabled") is True

    # 再读：装配态与目录存在性都翻正
    after = (await client.get("/api/v1/clips/config")).json()
    assert after["assembled"] is True
    assert after["recording_dir_exists"] is True

    # 停用：服务被摘除，场次接口回到 503
    payload["enabled"] = False
    disabled = await client.post("/api/v1/clips/config", json=payload)
    assert disabled.json()["assembled"] is False
    assert (await client.get("/api/v1/clips/sessions")).status_code == 503


async def test_preview_path_validation_and_conversion_flow(store, event_bus, tmp_path: Path, api) -> None:
    """预览：mp4 直服；越界路径 422；flv 走"202 转换中 → 后台重封装 → 200 可播"。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    source_flv = tmp_path / _recording_name(started)
    source_flv.write_bytes(b"flv-data")
    source_mp4 = tmp_path / "2026-11-04 20-00-00.mp4"
    source_mp4.write_bytes(b"mp4-data")
    cutter = _FakeCutter()
    service = _service(store, event_bus, tmp_path, cutter=cutter)
    client = await api(clipping_service=service)

    # mp4 直服（Range 由 FileResponse 层处理，这里验状态与媒体类型）
    direct = await client.get("/api/v1/clips/preview", params={"path": str(source_mp4)})
    assert direct.status_code == 200
    assert direct.headers["content-type"] == "video/mp4"
    assert direct.content == b"mp4-data"

    # 录播目录外的文件拒绝（防目录越界读任意文件）
    outside = tmp_path.parent / "外面.mp4"
    outside.write_bytes(b"x")
    escape = await client.get("/api/v1/clips/preview", params={"path": str(outside)})
    assert escape.status_code == 422

    # flv：首次 202 转换中；后台重封装完成后同一端点返回缓存 mp4
    converting = await client.get("/api/v1/clips/preview", params={"path": str(source_flv)})
    assert converting.status_code == 202
    assert converting.json()["converting"] is True
    await service.wait_background_tasks_done()
    ready = await client.get("/api/v1/clips/preview", params={"path": str(source_flv)})
    assert ready.status_code == 200
    assert ready.content == b"fake-mp4-preview"
    assert len(cutter.remux_calls) == 1

    # 批量预热幂等：已就绪的不再发起
    warmed = await client.post("/api/v1/clips/preview/prepare", json={"paths": [str(source_flv), str(source_mp4)]})
    assert warmed.json()["started"] == 0


async def test_preview_range_serves_segment_without_full_conversion(store, event_bus, tmp_path: Path, api) -> None:
    """段级预览：整场未转换也立即回该段的 mp4（现转现缓存）；越界范围 422。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    source_flv = tmp_path / _recording_name(started)
    source_flv.write_bytes(b"flv-data")
    cutter = _FakeCutter()
    service = _service(store, event_bus, tmp_path, cutter=cutter)
    client = await api(clipping_service=service)

    ranged = await client.get(
        "/api/v1/clips/preview/range",
        params={"path": str(source_flv), "start_s": 92.0, "duration_s": 185.0},
    )
    assert ranged.status_code == 200
    assert ranged.content == b"fake-range-92-185"
    assert ranged.headers["content-type"] == "video/mp4"
    assert len(cutter.remux_calls) == 1

    # 同段再取：缓存命中，不再跑 ffmpeg
    again = await client.get(
        "/api/v1/clips/preview/range",
        params={"path": str(source_flv), "start_s": 92.0, "duration_s": 185.0},
    )
    assert again.status_code == 200
    assert len(cutter.remux_calls) == 1

    # 非法范围（负起点）→ 422
    bad = await client.get(
        "/api/v1/clips/preview/range",
        params={"path": str(source_flv), "start_s": -1.0, "duration_s": 10.0},
    )
    assert bad.status_code == 422


async def test_recording_assignment_roundtrip(store, event_bus, tmp_path: Path, api) -> None:
    """归属人工修正：移出→detached 组；指派未识别文件（带人工时刻）→进生效组；恢复→回自动匹配。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    source = tmp_path / _recording_name(started)
    source.write_bytes(b"x")
    renamed = tmp_path / "手工改名-烤海带.mp4"
    renamed.write_bytes(b"x")
    overrides_path = tmp_path / "overrides.json"
    service = _service(store, event_bus, tmp_path, overrides=overrides_path, cutter=_FakeCutter())
    client = await api(clipping_service=service)

    # 移出自动匹配的文件
    detached = await client.post(f"/api/v1/clips/sessions/{session_id}/recordings/detach", json={"path": str(source)})
    assert detached.status_code == 200
    body = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert body["files"] == []
    assert [f["file_name"] for f in body["detached_files"]] == [source.name]

    # 指派未识别文件（人工给开始时刻）
    assigned = await client.post(
        f"/api/v1/clips/sessions/{session_id}/recordings/assign",
        json={"path": str(renamed), "start_ms": started + 60_000},
    )
    assert assigned.status_code == 200
    body = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert [f["file_name"] for f in body["files"]] == [renamed.name]
    assert body["unmatched_files"] == []  # 已指派的不再出现在候选里

    # 恢复：移出与指派两类覆盖一并撤销，回自动匹配
    restored = await client.post(f"/api/v1/clips/sessions/{session_id}/recordings/restore", json={"path": str(source)})
    assert restored.status_code == 200
    body = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    # source 回到自动匹配；先前指派的烤海带文件仍在生效（其覆盖未被恢复）
    assert [f["file_name"] for f in body["files"]] == [source.name, renamed.name]
    assert [f["file_name"] for f in body["detached_files"]] == []

    # 无覆盖的恢复 → 422 可读错误
    noop = await client.post(f"/api/v1/clips/sessions/{session_id}/recordings/restore", json={"path": str(source)})
    assert noop.status_code == 422

    # 越界路径 422（同预览的目录校验）
    outside = tmp_path.parent / "外面.flv"
    outside.write_bytes(b"x")
    escape = await client.post(
        f"/api/v1/clips/sessions/{session_id}/recordings/assign",
        json={"path": str(outside), "start_ms": started},
    )
    assert escape.status_code == 422


async def test_rename_and_creation_time_endpoints(store, event_bus, tmp_path: Path, api) -> None:
    """WebUI 改名：同目录改名成功、覆盖记录随迁、扩展名不可改、重名拒绝；元数据端点回包。"""
    started = int(datetime(2026, 11, 4, 20, 0).timestamp() * 1000)
    session_id = await store.sessions.insert_live_session(started_at_ms=started)
    source = tmp_path / _recording_name(started)
    source.write_bytes(b"x")
    overrides_path = tmp_path / "overrides.json"
    service = _service(store, event_bus, tmp_path, overrides=overrides_path, cutter=_FakeCutter())
    client = await api(clipping_service=service)

    # 先人工移出，改名后覆盖记录应随新路径迁移
    await client.post(f"/api/v1/clips/sessions/{session_id}/recordings/detach", json={"path": str(source)})

    renamed = await client.post(
        "/api/v1/clips/recordings/rename",
        json={"path": str(source), "new_name": "录制-10000-20261104-200000-000-正式直播.flv"},
    )
    assert renamed.status_code == 200
    new_path = Path(renamed.json()["path"])
    assert new_path.is_file() and not source.exists()

    body = (await client.get(f"/api/v1/clips/sessions/{session_id}/recordings")).json()
    assert [f["file_name"] for f in body["detached_files"]] == [new_path.name]

    # 扩展名不可改 / 重名 / 越界路径 → 422
    bad_ext = await client.post(
        "/api/v1/clips/recordings/rename",
        json={"path": str(new_path), "new_name": "改成mp4.mp4"},
    )
    assert bad_ext.status_code == 422
    dup = await client.post(
        "/api/v1/clips/recordings/rename",
        json={"path": str(new_path), "new_name": new_path.name},
    )
    assert dup.status_code == 422

    # 元数据端点：假 ffmpeg 场景下 ffprobe 多半不存在 → 回 None（而非报错）
    moment = await client.get(
        "/api/v1/clips/recordings/creation-time",
        params={"path": str(new_path)},
    )
    assert moment.status_code == 200
    assert moment.json()["creation_time_ms"] is None
