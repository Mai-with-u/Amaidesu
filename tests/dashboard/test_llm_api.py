"""LLM API：用量聚合、趋势、请求历史与上下文分段占用，数据源为真实临时库（直连 insert_llm_call 造数）"""

from __future__ import annotations

import base64
import io
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict

import pytest
from PIL import Image

import src.modules.dashboard.api.llm as llm_api
import src.modules.dashboard.services.llm_stats as llm_stats
import src.modules.dashboard.services.request_thumbnails as request_thumbnails
from src.modules.dashboard.dependencies import get_dashboard_server
from src.modules.llm.embedding import EmbeddingError, EmbeddingSetup
from src.modules.llm.quota import ProviderQuota, QuotaWindow
from src.modules.llm.request_history_manager import RequestHistoryManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.repos.llm import LLMRequestInsert, LLMUsageInsert
from tests.modules.llm.fakes import FakeEmbeddingServer, FakeLLMManager

from tests.dashboard.fakes import database_stub

MODEL_A = "test-model-a"
MODEL_B = "test-model-b"


@pytest.fixture(autouse=True)
def _isolate_thumbnail_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缩略缓存落盘目录指到临时目录，测试不写真实 ``data/``。"""
    monkeypatch.setattr(request_thumbnails, "THUMBNAIL_CACHE_DIR", tmp_path / "request_thumbnails")


@pytest.fixture
async def llm_client(api, store: SQLiteDatabase, event_bus):
    """llm_client(windows=None)：/history* 经注入的 history_manager 读库，与组合根同款注入。"""

    async def _make(windows: Dict[str, int] | None = None):
        extra: Dict[str, Any] = {"request_history_manager": RequestHistoryManager(llm_repo=store.llm)}
        if windows:
            extra["llm_manager"] = FakeLLMManager(context_windows=windows)
        return await api(event_bus=event_bus, database=database_stub(llm=store.llm), **extra)

    yield _make


async def _seed_call(
    store: SQLiteDatabase,
    request_id: str,
    model_name: str,
    *,
    cache_hit: int = 0,
    cache_miss: int = 0,
    prompt: int = 100,
    cost: float = 0.01,
    timestamp_ms: int = 1_700_000_000_000,
    profile_name: str = "streamer",
    **request_extra: Any,
) -> None:
    """一次带缓存用量的调用：聚合记录 + 请求明细同事务写入。"""
    tokens = {"prompt_tokens": prompt, "completion_tokens": 50, "total_tokens": prompt + 50}
    cache = {"cache_hit_tokens": cache_hit, "cache_miss_tokens": cache_miss}
    await store.llm.insert_llm_call(
        usage=LLMUsageInsert(
            model_name=model_name,
            provider_name="test",
            request_type="chat",
            cost=cost,
            request_id=request_id,
            timestamp_ms=timestamp_ms,
            **tokens,
            **cache,
        ),
        request=LLMRequestInsert(
            request_id=request_id,
            timestamp_ms=timestamp_ms,
            profile_name=profile_name,
            model_name=model_name,
            cost=cost,
            latency_ms=120,
            **tokens,
            **cache,
            **request_extra,
        ),
    )


def _breakdown_payload(request_id: str, model_name: str, prompt: int, profile_name: str = "replier") -> Dict[str, Any]:
    """一份上下文分段占用解剖（诊断文件数据形态）。"""
    return {
        "request_id": request_id,
        "profile_name": profile_name,
        "model_name": model_name,
        "timestamp_ms": 1_700_000_000_000,
        "api_prompt_tokens": prompt,
        "local_total_tokens": 90,
        "calibrated": True,
        "sections": [
            {"key": "system", "tokens": 10, "raw_tokens": 9, "count": 1, "items": [{"name": "system", "tokens": 10}]},
            {"key": "messages", "tokens": 60, "raw_tokens": 54, "count": 2, "items": []},
            {"key": "tools", "tokens": 30, "raw_tokens": 27, "count": 1, "items": [{"name": "reply", "tokens": 30}]},
        ],
    }


async def _seed_breakdown(
    store: SQLiteDatabase, request_id: str, model_name: str, timestamp_ms: int, prompt: int = 100, **kwargs: Any
) -> None:
    """带上下文分段解剖的请求明细（库行只存统计；分段占用经诊断文件回查）。"""
    profile_name = kwargs.get("profile_name", "replier")
    await store.llm.insert_llm_request(
        request_id=request_id,
        timestamp_ms=timestamp_ms,
        profile_name=profile_name,
        model_name=model_name,
        prompt_tokens=prompt,
    )


async def test_usage_and_summary_aggregate_cache(llm_client, store) -> None:
    client = await llm_client()
    # 冷启动：空库返回 200 空数据，不是 500
    assert (await client.get("/api/v1/llm/usage")).json() == {}
    empty = (await client.get("/api/v1/llm/usage/summary")).json()
    assert (empty["total_calls"], empty["total_tokens"], empty["model_count"]) == (0, 0, 0)

    await _seed_call(store, "r1", MODEL_A, cache_hit=300, cache_miss=700, cost=0.02)
    await _seed_call(store, "r2", MODEL_A, cache_hit=200, cache_miss=800)
    await _seed_call(store, "r3", MODEL_B, cache_miss=500)

    body = (await client.get("/api/v1/llm/usage")).json()
    model_a = body[MODEL_A]
    assert (model_a["cache_hit_tokens"], model_a["cache_miss_tokens"], model_a["total_calls"]) == (500, 1500, 2)
    assert model_a["cache_hit_rate"] == pytest.approx(0.25) and model_a["total_prompt_tokens"] == 200
    assert model_a["first_call_time"] is not None and model_a["last_call_time"] is not None
    assert (body[MODEL_B]["cache_hit_tokens"], body[MODEL_B]["cache_hit_rate"]) == (0, 0.0)

    summary = (await client.get("/api/v1/llm/usage/summary")).json()
    assert (summary["cache_hit_tokens"], summary["cache_miss_tokens"]) == (500, 2000)
    assert summary["cache_hit_rate"] == pytest.approx(500 / 2500)
    assert (summary["total_calls"], summary["model_count"]) == (3, 2)
    assert summary["total_cost"] == pytest.approx(0.04)


async def test_statistics_aggregate_cache_with_time_window(llm_client, store) -> None:
    client = await llm_client()
    await _seed_call(store, "s1", MODEL_A, cache_hit=300, cache_miss=700)
    await _seed_call(
        store, "s2", MODEL_B, cache_hit=100, cache_miss=400, profile_name="game", timestamp_ms=1_700_000_005_000
    )

    stats = (await client.get("/api/v1/llm/history/statistics")).json()
    assert (stats["cache_hit_tokens"], stats["cache_miss_tokens"]) == (400, 1100)
    assert stats["cache_hit_rate"] == pytest.approx(400 / 1500)
    assert stats["model_stats"][MODEL_A]["cache_hit_tokens"] == 300
    assert stats["model_stats"][MODEL_B]["cache_hit_rate"] == pytest.approx(0.2)

    windowed = (await client.get("/api/v1/llm/history/statistics", params={"start_time": 1_700_000_000_001})).json()
    assert (windowed["cache_hit_tokens"], windowed["cache_miss_tokens"]) == (100, 400)


async def test_usage_trends_daily_aggregation(llm_client, store) -> None:
    """逐日聚合、缺失日期补零（命中率 None：未上报 ≠ 零命中），按模型细分只列有数据的日子。"""
    client = await llm_client()
    empty = (await client.get("/api/v1/llm/usage/trends", params={"days": 3})).json()
    assert len(empty["points"]) == 3 and empty["model_points"] == []
    assert all(p["total_calls"] == 0 and p["cache_hit_rate"] is None for p in empty["points"])

    today_ms = int(datetime.now().timestamp() * 1000)
    yesterday_ms = today_ms - 86_400_000
    await _seed_call(store, "t1", MODEL_A, cache_hit=300, cache_miss=200, cost=0.03, timestamp_ms=yesterday_ms)
    await _seed_call(store, "t2", MODEL_A, cache_hit=100, cost=0.01, timestamp_ms=yesterday_ms + 60_000)
    await _seed_call(store, "t3", MODEL_B, cache_miss=400, cost=0.02, timestamp_ms=today_ms)

    body = (await client.get("/api/v1/llm/usage/trends", params={"days": 7})).json()
    assert body["days"] == 7 and len(body["points"]) == 7
    points = {p["date"]: p for p in body["points"]}
    today = datetime.now().date()
    today_str, yesterday_str = today.isoformat(), (today - timedelta(days=1)).isoformat()

    t, y = points[today_str], points[yesterday_str]
    assert (t["total_calls"], t["cache_hit_tokens"], t["cache_miss_tokens"], t["cache_hit_rate"]) == (1, 0, 400, 0.0)
    assert t["cost"] == pytest.approx(0.02)
    assert (y["total_calls"], y["cache_hit_tokens"], y["cache_miss_tokens"]) == (2, 400, 200)
    assert y["cache_hit_rate"] == pytest.approx(400 / 600)
    gap = points[(today - timedelta(days=3)).isoformat()]
    assert (gap["total_calls"], gap["total_tokens"], gap["cache_hit_rate"]) == (0, 0, None)

    model_points = body["model_points"]
    assert {(p["date"], p["model_name"]) for p in model_points} == {(yesterday_str, MODEL_A), (today_str, MODEL_B)}
    model_a = next(p for p in model_points if p["model_name"] == MODEL_A)
    assert model_a["total_calls"] == 2 and model_a["cache_hit_rate"] == pytest.approx(400 / 600)

    for days in (0, 366):
        assert (await client.get("/api/v1/llm/usage/trends", params={"days": days})).status_code == 422


async def test_history_rows_carry_tool_call_preview_and_usage_details(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列表行只带统计与摘要；详情正文经诊断文件回查合并（tool_calls / 原始 usage 随详情透出）。"""
    client = await llm_client()
    raw_usage = json.dumps({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150})
    tool_calls = [
        {
            "id": "c1",
            "type": "function",
            "function": {"name": "reply", "arguments": {"speech": "今天开的就是《我的世界》"}},
        }
    ]
    await _seed_call(
        store,
        "tc1",
        MODEL_A,
        cache_hit=3840,
        cache_miss=84,
        profile_name="planner",
        reasoning_tokens=42,
        image_count=2,
    )
    payload = {"request_params": {}, "tool_calls": tool_calls, "reasoning_content": None, "usage_raw_json": raw_usage}
    monkeypatch.setattr(
        llm_stats, "read_llm_request_payload", lambda request_id, ts, writer: payload if request_id == "tc1" else None
    )

    body = (await client.get("/api/v1/llm/history", params={"page": 1, "page_size": 10})).json()
    row = next(item for item in body["items"] if item["request_id"] == "tc1")
    # 0/0 = 未上报 ≠ 零命中，前端据此算命中率；列表正名为 profile_name
    assert (row["cache_hit_tokens"], row["cache_miss_tokens"], row["profile_name"]) == (3840, 84, "planner")
    assert row["reasoning_tokens"] == 42
    assert row["usage_raw_json"] is None  # 正文字段不再随列表行透出，详情接口回查诊断文件
    detail = (await client.get("/api/v1/llm/history/tc1")).json()
    assert detail["usage_raw_json"] == raw_usage
    assert detail["tool_calls"] == tool_calls
    # 注入截图计数随列表行透出（WebUI 徽标数据源）；详情响应不携带
    assert row["image_count"] == 2
    assert "image_count" not in detail


async def test_request_images_return_data_urls_in_message_order(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取图端点按消息顺序回传正文里的内嵌图片 data URL，原样透传不解析。"""
    client = await llm_client()
    await _seed_breakdown(store, "img-1", MODEL_A, 1_000)
    payload = {
        "request_params": {
            "messages": [
                {
                    "role": "user",
                    "parts": [
                        {"type": "text", "text": "看看这个"},
                        {"type": "image", "image": "data:image/png;base64,AAAA"},
                    ],
                },
                {"role": "assistant", "parts": [{"type": "text", "text": "好的"}]},
                {"role": "user", "parts": [{"type": "image", "image": "data:image/jpeg;base64,BBBB"}]},
            ]
        }
    }
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: payload)

    body = (await client.get("/api/v1/llm/history/img-1/images")).json()
    assert body["request_id"] == "img-1"
    assert body["images"] == ["data:image/png;base64,AAAA", "data:image/jpeg;base64,BBBB"]


async def test_request_images_unknown_id_returns_404(llm_client, store) -> None:
    client = await llm_client()
    resp = await client.get("/api/v1/llm/history/nonexistent/images")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "请求不存在"


async def test_request_images_missing_payload_returns_404(llm_client, store, monkeypatch: pytest.MonkeyPatch) -> None:
    """库行在但诊断正文查不到（文件缺失/被清理）→ 404，detail 由前端弹层展示。"""
    client = await llm_client()
    await _seed_breakdown(store, "img-gone", MODEL_A, 1_000)
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: None)

    resp = await client.get("/api/v1/llm/history/img-gone/images")
    assert resp.status_code == 404
    assert "保留期" in resp.json()["detail"]


def _solid_data_url(rgb: tuple[int, int, int], size: tuple[int, int], image_format: str) -> str:
    """纯色图片的 data URL（缩略端点测试的正文素材）。"""
    buffer = io.BytesIO()
    Image.new("RGB", size, rgb).save(buffer, format=image_format)
    return f"data:image/{image_format.lower()};base64,{base64.b64encode(buffer.getvalue()).decode('ascii')}"


async def test_request_image_thumbnail_returns_scaled_first_image(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缩略端点回第一张图的 JPEG 缩略：最长边 256、等比缩放、长缓存头；第二张图不参与。"""
    client = await llm_client()
    await _seed_breakdown(store, "thumb-1", MODEL_A, 1_000)
    payload = {
        "request_params": {
            "messages": [
                {
                    "role": "user",
                    "parts": [{"type": "image", "image": _solid_data_url((200, 30, 30), (1024, 512), "PNG")}],
                },
                {
                    "role": "user",
                    "parts": [{"type": "image", "image": _solid_data_url((30, 30, 200), (512, 512), "JPEG")}],
                },
            ]
        }
    }
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: payload)

    resp = await client.get("/api/v1/llm/history/thumb-1/images/thumbnail")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert "max-age=31536000" in resp.headers["cache-control"]
    with Image.open(io.BytesIO(resp.content)) as thumb:
        # 1024x512 等比缩到最长边 256 → 256x128；首像素仍是首图的红色（JPEG 有损，容忍色差）
        assert thumb.size == (256, 128)
        red, green, blue = thumb.convert("RGB").getpixel((0, 0))
        assert abs(red - 200) < 20 and green <= 30 and blue <= 30


async def test_request_image_thumbnail_unknown_id_returns_404(llm_client, store) -> None:
    client = await llm_client()
    resp = await client.get("/api/v1/llm/history/nonexistent/images/thumbnail")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "请求不存在"


async def test_request_image_thumbnail_missing_payload_returns_404(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库行在但诊断正文查不到（文件缺失/被清理）→ 404，与 images 端点同语义。"""
    client = await llm_client()
    await _seed_breakdown(store, "thumb-gone", MODEL_A, 1_000)
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: None)

    resp = await client.get("/api/v1/llm/history/thumb-gone/images/thumbnail")
    assert resp.status_code == 404
    assert "保留期" in resp.json()["detail"]


async def test_request_image_thumbnail_cache_hit_skips_payload_scan(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次生成落盘缓存后，正文查不到（过保留期）也照样回缓存图，不再回查诊断文件。"""
    client = await llm_client()
    await _seed_breakdown(store, "thumb-cache", MODEL_A, 1_000)
    payload = {
        "request_params": {
            "messages": [
                {
                    "role": "user",
                    "parts": [{"type": "image", "image": _solid_data_url((10, 200, 10), (256, 256), "PNG")}],
                }
            ]
        }
    }
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: payload)
    first = await client.get("/api/v1/llm/history/thumb-cache/images/thumbnail")
    assert first.status_code == 200

    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: None)
    second = await client.get("/api/v1/llm/history/thumb-cache/images/thumbnail")
    assert second.status_code == 200
    assert second.content == first.content


async def test_request_image_thumbnail_without_images_returns_404(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """统计计数有图而正文无图片片段：按 404 降级（前端胶囊退化为纯文本）。"""
    client = await llm_client()
    await _seed_breakdown(store, "thumb-empty", MODEL_A, 1_000)
    payload = {"request_params": {"messages": [{"role": "user", "parts": [{"type": "text", "text": "纯文本消息"}]}]}}
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: payload)

    resp = await client.get("/api/v1/llm/history/thumb-empty/images/thumbnail")
    assert resp.status_code == 404


async def test_request_image_thumbnail_corrupt_image_returns_404(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首图是解不开的脏数据：按 404 降级，且不落缓存。"""
    client = await llm_client()
    await _seed_breakdown(store, "thumb-corrupt", MODEL_A, 1_000)
    payload = {
        "request_params": {
            "messages": [
                {"role": "user", "parts": [{"type": "image", "image": "data:image/jpeg;base64,not-valid-base64!!"}]}
            ]
        }
    }
    monkeypatch.setattr(llm_api, "read_llm_request_payload", lambda request_id, ts, writer: payload)

    resp = await client.get("/api/v1/llm/history/thumb-corrupt/images/thumbnail")
    assert resp.status_code == 404
    assert list(request_thumbnails.THUMBNAIL_CACHE_DIR.glob("*")) == []


async def test_request_stats_batch_includes_image_count(llm_client, store) -> None:
    """批量统计随行透出注入截图数（卡片图片徽标数据源），未命中 id 不在映射中。"""
    client = await llm_client()
    await _seed_call(store, "st-img", MODEL_A, image_count=3)
    await _seed_call(store, "st-plain", MODEL_A)

    body = (await client.post("/api/v1/llm/history/stats", json={"request_ids": ["st-img", "st-plain", "nope"]})).json()
    assert body["stats"]["st-img"]["image_count"] == 3
    assert body["stats"]["st-plain"]["image_count"] == 0
    assert "nope" not in body["stats"]


async def test_history_models_are_distinct_and_sorted(llm_client, store) -> None:
    client = await llm_client()
    for request_id, model in (("m1", "z-model"), ("m2", "a-model"), ("m3", "a-model")):
        await _seed_call(store, request_id, model)
    assert (await client.get("/api/v1/llm/history/models")).json() == ["a-model", "z-model"]


async def test_history_profiles_are_distinct_and_sorted(llm_client, store) -> None:
    """用途候选取历史里实际出现过的名字（去重升序）：早期记录里的旧用途名同样要能被筛到。"""
    client = await llm_client()
    for request_id, profile in (("p1", "planner"), ("p2", "llm_fast"), ("p3", "planner")):
        await _seed_call(store, request_id, "a-model", profile_name=profile)
    assert (await client.get("/api/v1/llm/history/profiles")).json() == ["llm_fast", "planner"]


async def test_history_filters_by_latency_floor(llm_client, store) -> None:
    """``latency_gt_ms`` 只返回耗时超过下限的请求（复盘页慢调用卡深链口径）。"""
    client = await llm_client()
    base = 1_700_000_000_000
    for i, latency in enumerate((100, 200, 300)):
        await store.llm.insert_llm_request(
            request_id=f"lat-{i}",
            timestamp_ms=base + i * 1_000,
            profile_name="replier",
            model_name=MODEL_A,
            prompt_tokens=100,
            latency_ms=latency,
        )

    body = (await client.get("/api/v1/llm/history", params={"latency_gt_ms": 150})).json()
    assert body["total"] == 2
    assert {item["request_id"] for item in body["items"]} == {"lat-1", "lat-2"}

    unfiltered = (await client.get("/api/v1/llm/history")).json()
    assert unfiltered["total"] == 3


async def test_history_filters_by_live_session(llm_client, store) -> None:
    """``live_session_id`` 只返回归属那一场的请求（含失败行；场间消耗 NULL 行不入选）。"""
    client = await llm_client()
    base = 1_700_000_000_000
    await store.llm.insert_llm_request(
        request_id="in-s1",
        timestamp_ms=base,
        profile_name="replier",
        model_name=MODEL_A,
        live_session_id=1,
    )
    await store.llm.insert_llm_request(
        request_id="fail-s1",
        timestamp_ms=base + 1_000,
        profile_name="replier",
        model_name=MODEL_A,
        success=False,
        error="upstream 500",
        live_session_id=1,
    )
    await store.llm.insert_llm_request(
        request_id="in-s2",
        timestamp_ms=base + 2_000,
        profile_name="replier",
        model_name=MODEL_A,
        live_session_id=2,
    )
    await store.llm.insert_llm_request(
        request_id="between-sessions",
        timestamp_ms=base + 3_000,
        profile_name="replier",
        model_name=MODEL_A,
    )

    body = (await client.get("/api/v1/llm/history", params={"live_session_id": 1})).json()
    assert body["total"] == 2
    assert {item["request_id"] for item in body["items"]} == {"in-s1", "fail-s1"}

    body = (await client.get("/api/v1/llm/history", params={"live_session_id": 2})).json()
    assert body["total"] == 1
    assert body["items"][0]["request_id"] == "in-s2"

    unfiltered = (await client.get("/api/v1/llm/history")).json()
    assert unfiltered["total"] == 4


@pytest.mark.parametrize("windows", [None, {MODEL_A: 128_000, MODEL_B: 0}], ids=["no_llm_manager", "with_windows"])
async def test_usage_context_window_and_peak_prompt(llm_client, store, windows) -> None:
    """窗口来自引擎装配索引（未注入或未配置为 0，前端据此隐藏占比条）。

    峰值分子是全历史最大一笔的 prompt（非最新一笔、非累加），并透传峰值行请求 ID。
    """
    client = await llm_client(windows)
    await _seed_call(store, "lp-0", MODEL_A, prompt=100, timestamp_ms=1_700_000_000_000)
    await _seed_call(store, "lp-1", MODEL_A, prompt=800, timestamp_ms=1_700_000_010_000)
    await _seed_call(store, "lp-2", MODEL_A, prompt=400, timestamp_ms=1_700_000_020_000)
    await _seed_call(store, "lp-b", MODEL_B, prompt=200)

    body = (await client.get("/api/v1/llm/usage")).json()
    assert (body[MODEL_A]["total_prompt_tokens"], body[MODEL_A]["peak_prompt_tokens"]) == (1300, 800)
    assert body[MODEL_A]["peak_request_id"] == "lp-1"  # 峰值在中段，不是最新一笔 lp-2
    assert (body[MODEL_B]["peak_prompt_tokens"], body[MODEL_B]["peak_request_id"]) == (200, "lp-b")
    expected = windows or {MODEL_A: 0, MODEL_B: 0}
    assert {m: body[m]["context_window"] for m in (MODEL_A, MODEL_B)} == expected


async def test_context_breakdown_latest_endpoint_retired(llm_client) -> None:
    """每模型"最新一笔"分段端点已随用量页悬停改按峰值请求 ID 回查而下线（404）；
    按请求 ID 查单笔端点保留。"""
    client = await llm_client()
    assert (await client.get("/api/v1/llm/context-breakdown")).status_code == 404


async def test_context_breakdown_by_request(llm_client, store, monkeypatch: pytest.MonkeyPatch) -> None:
    """按请求 ID 取分段：诊断文件命中返回明细，未命中或行不存在返回 null，前端按空态渲染。"""
    client = await llm_client()
    await _seed_breakdown(store, "cbr-1", MODEL_A, 1_000, prompt=2_933)
    await _seed_breakdown(store, "cbr-2", MODEL_A, 2_000)

    def _read_from_file(request_id: str, timestamp_ms: int, writer):
        if request_id == "cbr-1":
            return _breakdown_payload("cbr-1", MODEL_A, 2_933)
        return None

    monkeypatch.setattr(llm_api, "read_request_breakdown", _read_from_file)

    body = (await client.get("/api/v1/llm/context-breakdown/cbr-1")).json()
    assert (body["request_id"], body["api_prompt_tokens"]) == ("cbr-1", 2_933)
    assert {section["key"] for section in body["sections"]} == {"system", "messages", "tools"}
    for missing in ("cbr-2", "nonexistent"):
        assert (await client.get(f"/api/v1/llm/context-breakdown/{missing}")).json() is None


async def test_context_breakdown_threads_window_from_llm_manager(
    llm_client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按请求 ID 回查端点同样透传装配窗口：free = max(0, window - used)；窗口未配置时 free 为 None。"""
    client = await llm_client({MODEL_A: 128_000, MODEL_B: 0})
    await _seed_breakdown(store, "cbw-a1", MODEL_A, 1_000, prompt=10_000)
    snapshots = {MODEL_A: _breakdown_payload("cbw-a1", MODEL_A, 10_000)}
    monkeypatch.setattr(
        llm_api,
        "read_request_breakdown",
        lambda request_id, ts, writer: snapshots[MODEL_A] if request_id == "cbw-a1" else None,
    )

    single = (await client.get("/api/v1/llm/context-breakdown/cbw-a1")).json()
    assert (single["context_window"], single["free_tokens"]) == (128_000, 118_000)


async def test_quota_is_null_without_llm_manager_and_forwards_slashed_model_identifiers(llm_client) -> None:
    """上下文面板 Usage 区数据源：未注入 LLMManager 时返回 null（前端隐藏 Usage 区）而非报错；
    模型标识走查询参数，OpenRouter 式带斜杠的标识原样到达额度服务。"""
    client = await llm_client()
    resp = await client.get("/api/v1/llm/quota", params={"model_name": MODEL_A})
    assert resp.status_code == 200 and resp.json() is None

    received: list[str] = []

    class _StubQuotaService:
        async def get_quota_for_model(self, model_identifier: str) -> ProviderQuota:
            received.append(model_identifier)
            return ProviderQuota(
                provider_name="or",
                platform="openrouter",
                platform_label="OpenRouter",
                plan_label="Pay-as-you-go",
                windows=[QuotaWindow(kind="balance", label="Credits", amount=12.5, currency="USD")],
                fetched_at_ms=1_700_000_000_000,
            )

    get_dashboard_server().provider_quota = _StubQuotaService()
    body = (await client.get("/api/v1/llm/quota", params={"model_name": "anthropic/claude-sonnet"})).json()
    assert received == ["anthropic/claude-sonnet"]
    assert (body["platform"], body["windows"][0]["amount"]) == ("openrouter", 12.5)


@pytest.mark.parametrize(
    ("setup", "ready", "text"),
    [
        (None, False, "语义检索没开：没有装配嵌入服务"),
        ("unconfigured", False, "没填 api_key"),
        ("ready", True, "语义检索开着"),
        ("failing", False, "连续失败 1 次，退避中"),
    ],
)
async def test_embedding_status_reports_what_actually_runs(api, setup: Any, ready: bool, text: str) -> None:
    """语义检索区的状态看启动时嵌入客户端建没建起来、是不是在退避，不看配置里的密钥字段。"""
    embedding_setup = None
    if setup == "unconfigured":
        embedding_setup = EmbeddingSetup(client=None, note="语义检索没开：嵌入未配置（siliconflow 没填 api_key）")
    elif setup in ("ready", "failing"):
        server = FakeEmbeddingServer()
        client = server.client()
        if setup == "failing":
            server.fail = True
            with pytest.raises(EmbeddingError):
                await client.embed(["芝麻"])
        embedding_setup = EmbeddingSetup(client=client, note="语义检索开着：嵌入模型 toy（provider p）")
    client_http = await api(embedding_setup=embedding_setup)

    resp = await client_http.get("/api/v1/llm/embedding")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ready"] is ready and text in body["text"]
