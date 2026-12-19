"""window_geometry 的 Windows 平台查询函数测试（虚拟桌面范围与显示器枚举）。

这些函数是平台 API 的薄封装：断言返回形态的合法性与一致性，不锁定具体
显示器布局（不同机器显示器数量不同，返回 None 的失败回退同样合法）。
"""

from __future__ import annotations

from src.modules.subtitle.backends.window_geometry import (
    MonitorRect,
    enumerate_monitors,
    virtual_screen_bounds,
)


def test_virtual_screen_bounds_returns_consistent_rect_or_none() -> None:
    bounds = virtual_screen_bounds()
    if bounds is not None:
        left, top, right, bottom = bounds
        assert right > left
        assert bottom > top


def test_enumerate_monitors_returns_rects_within_virtual_screen_or_none() -> None:
    monitors = enumerate_monitors()
    if monitors:
        bounds = virtual_screen_bounds()
        for rect in monitors:
            assert rect[2] > rect[0]
            assert rect[3] > rect[1]
        if bounds is not None:
            for rect in monitors:
                assert _inside(rect, bounds)


def _inside(rect: MonitorRect, bounds: tuple) -> bool:
    return rect[0] >= bounds[0] and rect[1] >= bounds[1] and rect[2] <= bounds[2] and rect[3] <= bounds[3]
