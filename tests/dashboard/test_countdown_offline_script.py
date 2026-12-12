"""倒计时离线预览脚本（scripts/serve_countdown_widget.py）的路由重定向与端口读取测试。"""

from __future__ import annotations

import http.client
from http.server import ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import threading
from types import ModuleType

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "serve_countdown_widget.py"


def _load_script_module() -> ModuleType:
    """按路径加载脚本模块，避免依赖根目录 scripts 包结构。"""

    spec = importlib.util.spec_from_file_location("serve_countdown_widget", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCRIPT_MOD = _load_script_module()


@pytest.mark.parametrize(
    ("route", "query", "default_minutes", "expected"),
    [
        # 根路径不再误跳进 WebUI，直接导向倒计时并补默认时长
        ("/", "", 5.0, "/widget/countdown?minutes=5"),
        (
            "/",
            "style=ticket&theme=berry&text=%E9%A9%AC%E4%B8%8A%E5%BC%80%E6%92%AD",
            5.0,
            "/widget/countdown?style=ticket&theme=berry&text=%E9%A9%AC%E4%B8%8A%E5%BC%80%E6%92%AD&minutes=5",
        ),
        ("/", "minutes=10", 5.0, "/widget/countdown?minutes=10"),
        # OBS 直接填正式地址（无定时参数）时，离线服务自动补默认倒计时
        ("/widget/countdown", "", 5.0, "/widget/countdown?minutes=5"),
        (
            "/widget/countdown",
            "style=console&theme=cyber",
            5.0,
            "/widget/countdown?style=console&theme=cyber&minutes=5",
        ),
        ("/widget/countdown", "", 1.5, "/widget/countdown?minutes=1.5"),
        ("/widget/countdown", "", 0.0, "/widget/countdown?minutes=0"),
        # 已显式指定定时参数或管理页预览态时原样放行
        ("/widget/countdown", "minutes=3", 5.0, None),
        ("/widget/countdown", "seconds=90", 5.0, None),
        ("/widget/countdown", "to=20:00", 5.0, None),
        ("/widget/countdown", "preview=1&bg=checker", 5.0, None),
        # WebUI 挑款页保持原路由
        ("/widgets", "widget=countdown", 5.0, None),
    ],
)
def test_resolve_offline_countdown_redirect(
    route: str,
    query: str,
    default_minutes: float,
    expected: str | None,
) -> None:
    assert SCRIPT_MOD.resolve_offline_countdown_redirect(route, query, default_minutes) == expected


@pytest.mark.parametrize(
    ("toml_text", "expected_port"),
    [
        ("[dashboard]\nport = 60214\n", 60214),
        ("[dashboard]\nport = 61234\n", 61234),
        ("[dashboard]\nport = true\n", 60214),
        ("[dashboard]\nport = 99999\n", 60214),
        ("broken = [toml", 60214),
        (None, 60214),
    ],
)
def test_read_default_dashboard_port(tmp_path: Path, toml_text: str | None, expected_port: int) -> None:
    cfg = tmp_path / "infra.toml"
    if toml_text is not None:
        cfg.write_text(toml_text, encoding="utf-8")
    assert SCRIPT_MOD.read_default_dashboard_port(cfg) == expected_port


def test_offline_server_redirects_obs_and_serves_spa_and_config(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<!doctype html><div id='app'>countdown-spa</div>", encoding="utf-8")

    handler_cls = SCRIPT_MOD.make_handler(dist_dir, None, default_minutes=5.0)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            # 根路径 302 到倒计时而非 WebUI
            conn.request("GET", "/")
            resp_root = conn.getresponse()
            resp_root.read()
            assert resp_root.status == 302
            assert resp_root.getheader("Location") == "/widget/countdown?minutes=5"

            # 无参 /widget/countdown 302 补默认倒计时
            conn.request("GET", "/widget/countdown")
            resp_widget = conn.getresponse()
            resp_widget.read()
            assert resp_widget.status == 302
            assert resp_widget.getheader("Location") == "/widget/countdown?minutes=5"

            # 带定时参数直接返回前端 SPA
            conn.request("GET", "/widget/countdown?minutes=5")
            resp_spa = conn.getresponse()
            body_spa = resp_spa.read().decode("utf-8")
            assert resp_spa.status == 200
            assert "countdown-spa" in body_spa

            # WebUI 挑款页与离线配置兜底接口正常工作
            conn.request("GET", "/widgets?widget=countdown")
            resp_webui = conn.getresponse()
            assert resp_webui.status == 200
            assert "countdown-spa" in resp_webui.read().decode("utf-8")

            conn.request("GET", "/api/v1/config")
            resp_cfg = conn.getresponse()
            assert resp_cfg.status == 200
            cfg_data = json.loads(resp_cfg.read().decode("utf-8"))
            assert cfg_data["config"]["dashboard"]["countdown_widget"]["enabled"] is True
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_offline_server_handles_missing_ws_api_and_assets_without_encoding_error_or_spam(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """回归：/ws/*、/api/* 与缺失本地挂件返回 UTF-8 JSON 404（不触发 latin-1 状态行异常），且默认静默后台重连刷屏。"""

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<!doctype html><div id='app'>countdown-spa</div>", encoding="utf-8")

    handler_cls = SCRIPT_MOD.make_handler(dist_dir, tmp_path, default_minutes=5.0, verbose=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            for method, path in (
                ("GET", "/ws/widget/danmaku"),
                ("GET", "/ws/events"),
                ("GET", "/api/v1/health"),
                ("POST", "/api/v1/unknown"),
                ("GET", "/local-assets/missing.png"),
            ):
                conn.request(method, path)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                assert resp.status == 404
                payload = json.loads(body)
                assert isinstance(payload["detail"], str) and payload["detail"]
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "UnicodeEncodeError" not in captured.err
    assert "/ws/widget/danmaku" not in captured.out
    assert "/api/v1/health" not in captured.out
    # 本地挂件 404 是显式配置的静态文件缺失，仍正常留痕便于排查路径写错
    assert "/local-assets/missing.png" in captured.out
