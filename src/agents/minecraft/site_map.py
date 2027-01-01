"""把 Mod 所见的选址网格画成北朝上的地图。地图不参与碰撞或许可判断。"""

from __future__ import annotations

import base64
from io import BytesIO
from typing import Any, Mapping

from PIL import Image, ImageDraw, ImageFont

from src.modules.logging import get_logger

# 符号与文字回执共用图例。未知和冲突保留各自的标记，避免只靠颜色区分。
_TILES = {
    "?": "#dce1e6",
    ".": "#b8dbb8",
    "#": "#9e795e",
    "B": "#835c43",
    "M": "#2860ab",
    "F": "#467cbb",
    "D": "#f6c65d",
    "S": "#f6c65d",
    "^": "#4f906a",
    "v": "#99a8b5",
    "~": "#80cfea",
}


def render_site_map(grid: Mapping[str, Any]) -> str:
    """一格一方块，边缘数字为世界坐标，标出玩家脚位和计划范围。"""
    rows = grid["rows"]
    n = len(rows)
    if not 1 <= n <= 33 or any(len(row) != n for row in rows):
        raise ValueError("选址地图的行列与范围不符")
    x, y, z = (int(grid[k]) for k in ("x", "y", "z"))
    heights = [row.split() for row in grid["heights"]]
    overlay = grid.get("overlay") or ["." * n] * n
    player = [int(v) for v in grid["player"].split(",")] if grid.get("player") else None
    tile = min(40, 756 // n)
    side = n * tile
    left, top = 68, 90
    width = max(580, side + left + 28)
    image = Image.new("RGB", (width, top + side + 78), "#f8fafc")
    draw = ImageDraw.Draw(image)
    ink = "#16293c"
    # 缺中文字体的无界面主机只换图例文字，仍可借助符号与完整的中文结果判读。
    try:
        label = ImageFont.truetype("msyh.ttc", size=16)
        title = ImageFont.truetype("msyh.ttc", size=22)
        chinese = True
    except OSError as exc:
        get_logger("MinecraftAgent").debug(f"选址地图使用内置字体，系统中文字体不可用：{exc}")
        label = ImageFont.load_default(size=16)
        title = ImageFont.load_default(size=22)
        chinese = False
    symbol = ImageFont.load_default(size=min(19, tile - 6))
    layer = "SURFACE" if grid.get("layer") == "地表" else "FLOOR"
    if chinese:
        layer = "地表高度" if grid.get("layer") == "地表" else "施工勘查" if grid.get("overlay") else "楼层平面"
    draw.text((left, 18), f"{layer}    Y {y}", fill=ink, font=title)
    draw.text((width - 28, 22), "北  ↑" if chinese else "NORTH   ^", fill=ink, anchor="ra", font=label)
    for i, row in enumerate(rows):
        if i % (2 if tile >= 30 else 4) == 0:
            draw.text((left + (i + 0.5) * tile, top - 18), str(x + i), fill=ink, font=label, anchor="mm")
            draw.text((left - 12, top + (i + 0.5) * tile), str(z + i), fill=ink, font=label, anchor="rm")
        for k, mark in enumerate(row):
            px, py = left + k * tile, top + i * tile
            box = (px, py, px + tile - 2, py + tile - 2)
            h = heights[i][k]
            cover = overlay[i][k]
            color = _TILES[mark]
            if mark == "." and h not in ("0", "?"):
                shade = min(50, max(-50, int(h) * 8))
                color = (184 + shade, 209 + shade // 2, 184 + shade)
            draw.rectangle(box, fill=color)
            text = mark if mark not in (".", "?") else ("?" if mark == "?" else h if h != "0" else "")
            if cover in "+-":
                draw.rectangle(box, outline="#7338c3", width=3)
                text = text or cover
            if cover == "!":
                draw.rectangle(box, fill="#c12b43")
                text = "!"
            if text:
                dark = mark in "BMF#^" or cover == "!"
                draw.text((px + tile / 2, py + tile / 2), text, font=symbol, fill="white" if dark else ink, anchor="mm")
            if player and (player[0], player[2]) == (x + k, z + i):
                dot_x = px + (7 if text else tile // 2)
                dot_y = py + (7 if text else tile // 2)
                draw.ellipse((dot_x - 6, dot_y - 6, dot_x + 6, dot_y + 6), fill="#101820", outline="white", width=2)
    for index, (color, name) in enumerate(
        (("#101820", "You"), ("#7338c3", "Plan"), ("#c12b43", "Conflict"), ("#2860ab", "Device"), ("#f6c65d", "Access"))
    ):
        px, py = left + index * ((width - left - 12) // 5), top + side + 32
        draw.rectangle((px, py - 6, px + 12, py + 6), fill=color)
        if chinese:
            name = ("你的位置", "计划占地", "冲突", "设备", "门与楼梯")[index]
        draw.text((px + 18, py), name, fill=ink, font=label, anchor="lm")
    output = BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
