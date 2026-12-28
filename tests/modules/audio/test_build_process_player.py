"""build_process_player 的映射单测：播放配置段到播放器构造参数的唯一映射点。

构造经 ``src.modules.audio.ProcessAudioDeviceManager`` 包级名字进行（与各 TTS
后端的测试同一接缝），patch 该名字断言收到的构造参数，不拉真实播放子进程。
"""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from src.modules.audio import build_process_player
from src.modules.config.core_schemas import SENTENCE_GAP_MIN_BUFFER_MS, StreamingPlaybackParams


@pytest.mark.parametrize(
    ("sample_rate", "channels", "dtype"),
    [(32000, 1, np.int16), (48000, 2, np.float32)],
)
def test_shape_params_and_sentence_gap_pass_through(sample_rate: int, channels: int, dtype: type) -> None:
    """形状参数逐字段透传，句间缓冲下限取自配置段。"""
    playback = StreamingPlaybackParams(sentence_gap_min_buffer_ms=1234)
    sink = object()
    with patch("src.modules.audio.ProcessAudioDeviceManager") as ctor:
        manager = build_process_player(playback, sample_rate=sample_rate, channels=channels, dtype=dtype, sink=sink)

    kwargs = ctor.call_args.kwargs
    assert kwargs["sample_rate"] == sample_rate
    assert kwargs["channels"] == channels
    assert kwargs["dtype"] is dtype
    assert kwargs["sink"] is sink
    assert kwargs["sentence_gap_min_buffer_ms"] == 1234
    assert manager is ctor.return_value


def test_default_sentence_gap_comes_from_config_schema_default() -> None:
    """配置段缺省时句间缓冲下限 = Schema 默认（4000），不发明新值。"""
    with patch("src.modules.audio.ProcessAudioDeviceManager") as ctor:
        build_process_player(StreamingPlaybackParams(), sample_rate=32000, channels=1, dtype=np.int16)
    assert ctor.call_args.kwargs["sentence_gap_min_buffer_ms"] == SENTENCE_GAP_MIN_BUFFER_MS == 4000


def test_prebuffer_seconds_absent_by_default_and_passed_when_given() -> None:
    """未给覆盖口时不传 prebuffer_seconds（吃播放器构造默认）；给了原值透传。"""
    with patch("src.modules.audio.ProcessAudioDeviceManager") as ctor:
        build_process_player(StreamingPlaybackParams(), sample_rate=32000, channels=1, dtype=np.int16)
    assert "prebuffer_seconds" not in ctor.call_args.kwargs

    with patch("src.modules.audio.ProcessAudioDeviceManager") as ctor:
        build_process_player(
            StreamingPlaybackParams(), sample_rate=32000, channels=1, dtype=np.int16, prebuffer_seconds=0.0
        )
    assert ctor.call_args.kwargs["prebuffer_seconds"] == 0.0
