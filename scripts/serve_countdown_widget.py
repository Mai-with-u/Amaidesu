"""无需启动 Amaidesu 的独立倒计时 OBS 预览服务。

直接托管 WebUI 的构建产物 ``dashboard/dist/``，与 Amaidesu 共用唯一一份前端代码：
- 默认监听 Amaidesu Dashboard 端口（读取 ``config/infra.toml`` 的 ``[dashboard].port``，
  缺省 ``60214``），OBS 里保留正式网址即可在不启动 Amaidesu 时直接刷新预览；
- 访问 ``/`` 或未带定时参数的 ``/widget/countdown``：自动补上默认独立倒计时分钟数
  （默认 5 分钟，可通过 ``--minutes`` 调整），OBS 打开即可见真透明跳秒贴纸；
- 访问 ``/widgets?widget=countdown``：打开 WebUI 挑款与预览页，选好样式后一键复制
  的正式网址在离线预览与正式直播间无缝通用；
- 附带轻量只读 ``/api/v1/config`` 与 ``/api/v1/live/sessions/residual`` 响应，离线挑款无报错。
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
from pathlib import Path
import sys
import tomllib
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit
import webbrowser

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = REPO_ROOT / "dashboard" / "dist"
INFRA_CONFIG_PATH = REPO_ROOT / "config" / "infra.toml"
DEFAULT_DASHBOARD_PORT = 60214
DEFAULT_OFFLINE_MINUTES = 5.0

_TIMER_QUERY_KEYS = frozenset({"minutes", "m", "seconds", "s", "to"})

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


def read_default_dashboard_port(config_path: Path = INFRA_CONFIG_PATH) -> int:
    """读取本机 ``config/infra.toml`` 中的 Dashboard 端口，缺省回退 60214。"""

    if not config_path.is_file():
        return DEFAULT_DASHBOARD_PORT
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(
            f"[倒计时离线预览] 读取 {config_path} 失败（{exc}），回退默认端口 {DEFAULT_DASHBOARD_PORT}",
            file=sys.stderr,
        )
        return DEFAULT_DASHBOARD_PORT

    dashboard = data.get("dashboard")
    if isinstance(dashboard, dict):
        raw_port = dashboard.get("port")
        if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
            return raw_port
    return DEFAULT_DASHBOARD_PORT


def format_minutes_param(minutes: float) -> str:
    """将分钟数格式化为简洁 URL 参数值（整数省略小数点）。"""

    if minutes.is_integer():
        return str(int(minutes))
    return f"{minutes:g}"


def resolve_offline_countdown_redirect(
    route: str,
    query: str,
    default_minutes: float = DEFAULT_OFFLINE_MINUTES,
) -> str | None:
    """决定离线服务下 ``/`` 与 ``/widget/countdown`` 是否需要重定向并补齐默认倒计时。

    规则：
    - 根路径 ``/`` 一律直达 ``/widget/countdown``（保留原有样式/配色/文案参数），
      避免 OBS 访问根地址时误落入 WebUI 管理页；
    - 离线服务下无后端 WebSocket 推送候场状态，因此未显式指定定时参数（``minutes`` /
      ``seconds`` / ``to``）且非管理页预览（``preview=1``）时，自动补齐默认 ``minutes``，
      让 OBS 打开即可直接看到透明跳秒贴纸；
    - 管理页预览（``preview=1``）与已带定时参数的请求原样放行。
    """

    if route not in ("/", "/widget/countdown", "/widget/countdown/"):
        return None

    pairs = parse_qsl(query, keep_blank_values=True)
    lower_keys = {key.lower() for key, _ in pairs}
    has_timer = bool(lower_keys & _TIMER_QUERY_KEYS)
    is_preview = any(key.lower() == "preview" and value.strip().lower() in ("1", "true") for key, value in pairs)

    needs_default_timer = not has_timer and not is_preview
    needs_path_rewrite = route != "/widget/countdown"
    if not needs_default_timer and not needs_path_rewrite:
        return None

    out_pairs = list(pairs)
    if needs_default_timer:
        out_pairs.append(("minutes", format_minutes_param(default_minutes)))

    encoded = urlencode(out_pairs)
    return f"/widget/countdown?{encoded}" if encoded else "/widget/countdown"


def make_handler(
    dist_dir: Path,
    assets_dir: Path | None,
    default_minutes: float = DEFAULT_OFFLINE_MINUTES,
    verbose: bool = False,
) -> type[SimpleHTTPRequestHandler]:
    """构造托管指定构建产物目录与可选本地挂件目录的请求处理器。"""

    resolved_dist = dist_dir.resolve()
    resolved_assets = assets_dir.resolve() if assets_dir is not None else None

    class CountdownWidgetHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            # 必须在 super().__init__ 之前初始化：父类构造期间就会立即进入 handle() 处理请求
            self._suppress_access_log = False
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
            self._suppress_access_log = False
            parsed = urlsplit(self.path)
            route = parsed.path

            # 离线倒计时直达与默认计时兜底：确保 OBS 不加额外参数也能立刻预览贴纸
            redirect_target = resolve_offline_countdown_redirect(route, parsed.query, default_minutes)
            if redirect_target is not None:
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", redirect_target)
                self.end_headers()
                return

            # 离线只读 API 兜底：保证手动打开 /widgets?widget=countdown 挑款页时零报错
            if route == "/api/v1/config":
                self._suppress_access_log = True
                self._send_json(OFFLINE_CONFIG_PAYLOAD)
                return
            if route == "/api/v1/live/sessions/residual":
                self._suppress_access_log = True
                self._send_json({"items": []})
                return

            # 可选本地吉祥物挂件图片目录（/local-assets/<文件名>）
            if route.startswith("/local-assets/"):
                if self._serve_local_asset(route.removeprefix("/local-assets/")):
                    return
                # HTTP 状态行按规范仅允许 latin-1，中文说明放 UTF-8 JSON 正文，避免 send_error 触发 UnicodeEncodeError
                self._send_json({"detail": "未找到指定的本地挂件文件"}, HTTPStatus.NOT_FOUND)
                return

            # 命中构建产物中的真实静态文件（/assets/*、/icon.png 等）直接返回
            rel_file = unquote(route).lstrip("/")
            candidate = (resolved_dist / rel_file).resolve()
            if rel_file and candidate.is_relative_to(resolved_dist) and candidate.is_file():
                super().do_GET()
                return

            # SPA 路由回退（/widgets、/widget/countdown 等交由 index.html 前端路由渲染）
            if not route.startswith("/api/") and not route.startswith("/ws/"):
                self.path = "/index.html"
                super().do_GET()
                return

            # OBS 中其他小部件（弹幕/字幕/2048）或旧标签页会周期重连 /ws/* 与 /api/*，
            # 默认静默其 404 访问日志防止终端刷屏（需排障时可加 --verbose 查看）
            self._suppress_access_log = True
            self._send_json({"detail": "离线预览模式未提供该接口"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            self._suppress_access_log = False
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
            self._suppress_access_log = True
            self._send_json({"detail": "离线预览模式未提供该接口"}, HTTPStatus.NOT_FOUND)

        def log_message(self, format: str, *args: object) -> None:
            if not verbose and self._suppress_access_log:
                return
            message = format % args
            print(f"[倒计时离线预览] {self.address_string()} - {message}", flush=True)

    return CountdownWidgetHandler


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_port = read_default_dashboard_port()
    parser = argparse.ArgumentParser(
        description="无需启动 Amaidesu，直接托管 dashboard/dist 让 OBS 离线预览倒计时小部件"
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1，跨机器可设为 0.0.0.0）")
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"监听端口（默认读取 config/infra.toml 的 dashboard.port，当前为 {default_port}）",
    )
    parser.add_argument(
        "--minutes",
        type=float,
        default=DEFAULT_OFFLINE_MINUTES,
        help="离线访问未指定定时参数时的默认倒计时分钟数（默认 5，设为 0 可直接看归零态）",
    )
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
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出所有 HTTP 访问日志（含 OBS 其他小部件对 /ws/* 与 /api/* 的后台重连）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not math.isfinite(args.minutes) or args.minutes < 0:
        print(f"无效的 --minutes 参数：{args.minutes}（须为非负数）", file=sys.stderr)
        return 1

    dist_dir: Path = args.dist_dir
    index_file = dist_dir / "index.html"

    if not index_file.is_file():
        print(f"未找到前端构建产物：{index_file}", file=sys.stderr)
        print("请先在 dashboard 目录执行构建：cd dashboard && npm run build", file=sys.stderr)
        return 1

    handler_cls = make_handler(
        dist_dir,
        args.assets_dir,
        default_minutes=args.minutes,
        verbose=args.verbose,
    )
    try:
        server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    except OSError as exc:
        print(f"端口 {args.host}:{args.port} 启动失败：{exc}", file=sys.stderr)
        print(
            "如果 Amaidesu 正在运行，OBS 浏览器源已可直接连接它；若仍需另起离线预览，可指定其他端口，"
            "例如：scripts\\start_countdown_widget.bat --port 8788",
            file=sys.stderr,
        )
        return 1

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    obs_url = f"http://{display_host}:{args.port}/widget/countdown"
    root_url = f"http://{display_host}:{args.port}/"
    webui_url = f"http://{display_host}:{args.port}/widgets?widget=countdown"
    minutes_text = format_minutes_param(args.minutes)

    print("============================================================")
    print("  倒计时小部件 OBS 离线预览服务已启动（与 WebUI 共用同一份前端）")
    print("------------------------------------------------------------")
    print(f"  OBS 浏览器源网址  : {obs_url}")
    print(f"  OBS 快捷入口      : {root_url}  (自动跳到倒计时)")
    print(f"  WebUI 挑款预览页  : {webui_url}")
    print(f"  默认离线演示时长  : {minutes_text} 分钟（URL 自带 ?minutes= 时以 URL 为准）")
    print(f"  前端静态产物目录  : {dist_dir}")
    if args.assets_dir is not None:
        print(f"  本地挂件图片目录  : {args.assets_dir} -> /local-assets/<文件名>")
    print("  提示：OBS 里保持与正式 Amaidesu 相同的网址，直接刷新浏览器源即可预览")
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
