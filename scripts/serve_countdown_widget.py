"""无需启动 Amaidesu 的独立倒计时小部件预览与 OBS 浏览器源服务。

直接托管 WebUI 的构建产物 ``dashboard/dist/``，与 Amaidesu 共用唯一一份前端代码：
- 访问 ``/widgets?widget=countdown``：打开 WebUI 小部件挑款与 16:9 预览页，选好样式与配色后一键复制 OBS 链接；
- 访问 ``/widget/countdown?minutes=5&text=STARTING%20SOON``：在 OBS 浏览器源中直接独立倒计时（不依赖后端 WebSocket）；
- 附带轻量只读 ``/api/v1/config`` 与 ``/api/v1/live/sessions/residual`` 响应，离线预览时控制台无报错。
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import sys
from typing import Any
from urllib.parse import unquote, urlsplit
import webbrowser

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = REPO_ROOT / "dashboard" / "dist"

# 离线只读模式下提供给 /widgets 的默认配置占位，避免页面出现读取失败提示
OFFLINE_CONFIG_PAYLOAD: dict[str, Any] = {
    "config": {
        "dashboard": {
            "danmaku_widget": {"enabled": False},
            "subtitle_widget": {"enabled": False},
            "game2048_widget": {"enabled": False},
            "countdown_widget": {
                "enabled": True,
                "font_size": 84,
                "font_color": "#ffffff",
                "sub_label": "距开播",
                "maintenance_label": "技术调整中",
            },
        }
    }
}


def make_handler(dist_dir: Path, assets_dir: Path | None) -> type[SimpleHTTPRequestHandler]:
    """构造托管指定构建产物目录与可选本地挂件目录的请求处理器。"""

    resolved_dist = dist_dir.resolve()
    resolved_assets = assets_dir.resolve() if assets_dir is not None else None

    class CountdownWidgetHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, directory=str(resolved_dist), **kwargs)

        def end_headers(self) -> None:
            # 禁用缓存并放开跨域，确保 OBS 刷新立即看到最新构建与挂件图
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            super().end_headers()

        def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_local_asset(self, rel_path: str) -> bool:
            if resolved_assets is None:
                return False
            clean_rel = unquote(rel_path).lstrip("/")
            candidate = (resolved_assets / clean_rel).resolve()
            # 阻止目录穿越，只允许读取指定的本地挂件目录
            if not candidate.is_relative_to(resolved_assets) or not candidate.is_file():
                return False
            content = candidate.read_bytes()
            mime_type, _ = mimetypes.guess_type(str(candidate))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime_type or "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return True

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            route = parsed.path

            # 1. 根路径引导：带参数直进倒计时嵌入页，无参数进 WebUI 挑款预览页
            if route == "/":
                target = f"/widget/countdown?{parsed.query}" if parsed.query else "/widgets?widget=countdown"
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", target)
                self.end_headers()
                return

            # 2. 离线只读 API 兜底：保证 WebUI 壳与小部件管理页零报错加载
            if route == "/api/v1/config":
                self._send_json(OFFLINE_CONFIG_PAYLOAD)
                return
            if route == "/api/v1/live/sessions/residual":
                self._send_json({"items": []})
                return

            # 3. 可选本地吉祥物挂件图片目录（/local-assets/<文件名>）
            if route.startswith("/local-assets/"):
                if self._serve_local_asset(route.removeprefix("/local-assets/")):
                    return
                self.send_error(HTTPStatus.NOT_FOUND, "未找到指定的本地挂件文件")
                return

            # 4. 命中构建产物中的真实静态文件（/assets/*、/icon.png 等）直接返回
            rel_file = unquote(route).lstrip("/")
            candidate = (resolved_dist / rel_file).resolve()
            if rel_file and candidate.is_relative_to(resolved_dist) and candidate.is_file():
                super().do_GET()
                return

            # 5. SPA 路由回退（/widgets、/widget/countdown 等全部交由 index.html 前端路由渲染）
            if not route.startswith("/api/") and not route.startswith("/ws/"):
                self.path = "/index.html"
                super().do_GET()
                return

            self.send_error(HTTPStatus.NOT_FOUND, "离线预览模式未提供该接口")

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            content_len = int(self.headers.get("Content-Length") or 0)
            if content_len > 0:
                self.rfile.read(content_len)
            if parsed.path == "/api/v1/config/batch":
                self._send_json(
                    {
                        "success": False,
                        "message": "当前为离线预览服务，样式参数已自动拼入嵌入网址；保存后台配置请启动 Amaidesu",
                        "requires_restart": False,
                    }
                )
                return
            self.send_error(HTTPStatus.NOT_FOUND, "离线预览模式未提供该接口")

        def log_message(self, format: str, *args: object) -> None:
            message = format % args
            print(f"[倒计时离线预览] {self.address_string()} - {message}", flush=True)

    return CountdownWidgetHandler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="无需启动 Amaidesu，直接托管 dashboard/dist 提供 WebUI 挑款预览与 OBS 倒计时源"
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1，跨机器可设为 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8788, help="监听端口（默认 8788）")
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=DIST_DIR,
        help="WebUI 静态构建产物目录（默认仓库内 dashboard/dist）",
    )
    parser.add_argument(
        "--assets-dir",
        type=Path,
        default=None,
        help="可选本地吉祥物图片目录，挂载到 /local-assets/<文件名>",
    )
    parser.add_argument("--open", action="store_true", help="启动后自动在默认浏览器打开 WebUI 挑款预览页")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    dist_dir: Path = args.dist_dir
    index_file = dist_dir / "index.html"

    if not index_file.is_file():
        print(f"未找到前端构建产物：{index_file}", file=sys.stderr)
        print("请先在 dashboard 目录执行构建：cd dashboard && npm run build", file=sys.stderr)
        return 1

    handler_cls = make_handler(dist_dir, args.assets_dir)
    try:
        server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    except OSError as exc:
        print(f"端口 {args.host}:{args.port} 启动失败：{exc}", file=sys.stderr)
        print(f"可改用其他端口，例如：python scripts/serve_countdown_widget.py --port {args.port + 1}", file=sys.stderr)
        return 1

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    webui_url = f"http://{display_host}:{args.port}/widgets?widget=countdown"
    obs_demo_url = f"http://{display_host}:{args.port}/widget/countdown?minutes=5&text=STARTING%20SOON"

    print("============================================================")
    print("  倒计时小部件离线预览服务已启动（与 WebUI 共用同一份前端）")
    print("------------------------------------------------------------")
    print(f"  WebUI 挑款预览页  : {webui_url}")
    print(f"  OBS 独立倒计时例  : {obs_demo_url}")
    print(f"  前端静态产物目录  : {dist_dir}")
    if args.assets_dir is not None:
        print(f"  本地挂件图片目录  : {args.assets_dir} -> /local-assets/<文件名>")
    print("  提示：在离线服务中给 OBS 用时，请在页面里填写“独立定时分钟”或带 ?minutes=5")
    print("  按 Ctrl+C 停止服务")
    print("============================================================", flush=True)

    if args.open:
        webbrowser.open(webui_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[倒计时离线预览] 收到停止信号，已退出。")
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
