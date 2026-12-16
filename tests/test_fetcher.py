"""core.fetcher 的离线单元测试。

测试策略：
- 用本地 ``http.server`` 线程模拟真实 HTTP 响应，覆盖成功、中文编码、自定义请求头、
  5xx 重试、429 Retry-After、4xx 不重试、max_bytes 超限等网络行为，不访问真实外网；
- 用 ``monkeypatch`` 替换 ``requests.get`` 模拟超时、连接错误与请求异常，覆盖重试次数、
  指数退避、异常类型与异常链；
- 所有退避等待都通过 monkeypatch ``time.sleep`` 记录参数，既验证等待时长又保证测试快速；
- autouse fixture 覆盖 ``config.settings`` 中的抓取参数，避免受本机 .env / 环境变量影响。
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import requests

import config
from core import fetcher
from core.fetcher import (
    FetchConnectionError,
    FetchError,
    FetchHTTPError,
    FetchTimeoutError,
    fetch,
)

# 测试用中文页面（UTF-8 / GBK 编码测试复用同一份 HTML）
CHINESE_PAGE = (
    "<html><head><title>中文标题</title></head>"
    "<body><p>你好，世界！这里是中文正文。</p></body></html>"
)
# 传统中文页面：用于验证 <meta charset="big5"> 嗅探
BIG5_PAGE = (
    "<html><head><meta charset='big5'><title>繁體中文標題</title></head>"
    "<body><p>這是一個繁體中文頁面，用來測試編碼嗅探。</p></body></html>"
)
# 未声明任何编码的传统中文页面：用于验证统计推断（apparent_encoding）兜底
BIG5_NO_META_PAGE = (
    "<html><head><title>繁體中文標題</title></head>"
    "<body><p>這是一個繁體中文頁面，用來測試編碼嗅探。</p></body></html>"
)
# 极短的 GBK 页面：统计推断容易误判为 big5hkscs / cp949，应优先按 GB18030 解码
SHORT_GBK_PAGE = "<html><body><p>中文内容</p></body></html>"

# 路由处理函数：(server, path) -> (status, body, content_type, extra_headers)
RouteHandler = Callable[["_TestServer", str], "tuple[int, bytes, str | None, dict[str, str] | None]"]


class _TestServer(ThreadingHTTPServer):
    """带路由表与请求记录的本地测试服务器。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_class: type[BaseHTTPRequestHandler]):
        super().__init__(server_address, handler_class)
        self.routes: dict[str, RouteHandler] = {}
        self.request_log: list[dict[str, Any]] = []
        self.call_counts: dict[str, int] = {}

    def handle_error(self, request: Any, client_address: Any) -> None:
        """客户端提前断开（例如 max_bytes 超限主动关闭连接）属于预期行为，不打印堆栈。"""
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    """极简测试处理器：按路径返回预设响应，并记录收到的请求头。"""

    protocol_version = "HTTP/1.1"
    server_version = "MonitorTestServer/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        """静默测试服务器访问日志，避免污染 pytest 输出（覆盖基类签名）。"""

    def do_GET(self) -> None:
        """处理 GET 请求（方法名由 http.server 约定）。"""
        server: _TestServer = self.server  # type: ignore[assignment]
        route = self.path.split("?", 1)[0]
        server.request_log.append(
            {"path": self.path, "headers": dict(self.headers.items())}
        )
        server.call_counts[route] = server.call_counts.get(route, 0) + 1

        if route == "/big-stream":
            # 故意不发送 Content-Length，验证流式读取时 max_bytes 的提前中止逻辑。
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            payload = b"<html><body>" + "流式内容".encode() * 100 + b"</body></html>"
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):  # 客户端提前断开属预期行为
                pass
            self.close_connection = True
            return

        handler = server.routes.get(route)
        if handler is None:
            self._send(404, b"not found", "text/plain; charset=utf-8", None)
            return
        status, body, content_type, extra_headers = handler(server, self.path)
        self._send(status, body, content_type, extra_headers)

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str | None,
        extra_headers: dict[str, str] | None,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):  # 客户端提前断开属预期行为
                pass


class _LiveServer:
    """测试服务器的易用封装。"""

    def __init__(self) -> None:
        self.httpd = _TestServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def url(self, path: str = "/") -> str:
        return self.base_url + path

    def route(self, path: str, handler: RouteHandler) -> None:
        self.httpd.routes[path] = handler

    def count(self, path: str) -> int:
        return self.httpd.call_counts.get(path, 0)

    def last_headers(self, path: str | None = None) -> dict[str, str]:
        """返回最近一次（可指定路径）请求收到的请求头。"""
        for entry in reversed(self.httpd.request_log):
            if path is None or entry["path"].split("?", 1)[0] == path:
                return entry["headers"]
        raise AssertionError(f"没有记录到请求：{path}")


# ---------------------------------------------------------------------------
# 测试辅助函数与 fixtures
# ---------------------------------------------------------------------------


def _static(
    status: int = 200,
    body: bytes = b"",
    content_type: str | None = "text/html; charset=utf-8",
    headers: dict[str, str] | None = None,
) -> RouteHandler:
    """构造固定响应的路由处理函数。"""

    def handler(server: _TestServer, path: str) -> tuple[int, bytes, str | None, dict[str, str] | None]:
        return status, body, content_type, headers

    return handler


def _sequence(
    responses: list[tuple[int, bytes, str | None, dict[str, str] | None]],
) -> RouteHandler:
    """按调用次序依次返回响应；调用次数超出后重复最后一个响应。"""

    def handler(server: _TestServer, path: str) -> tuple[int, bytes, str | None, dict[str, str] | None]:
        route = path.split("?", 1)[0]
        index = min(server.call_counts.get(route, 1) - 1, len(responses) - 1)
        return responses[index]

    return handler


def _header(headers: dict[str, str], name: str) -> str | None:
    """大小写不敏感地读取请求头。"""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


@pytest.fixture
def server():
    """启动本地 HTTP 测试服务器，测试结束后关闭。"""
    live = _LiveServer()
    live.thread.start()
    try:
        yield live
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()
        live.thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _fast_settings(monkeypatch):
    """隔离本机 .env / 环境变量：测试默认使用 0 退避、4 次尝试上限与固定 UA。"""
    monkeypatch.setattr(config.settings, "http_timeout", 2.0)
    monkeypatch.setattr(config.settings, "http_max_retries", 3)
    monkeypatch.setattr(config.settings, "http_backoff_seconds", 0.0)
    monkeypatch.setattr(config.settings, "http_backoff_max_seconds", 5.0)
    monkeypatch.setattr(config.settings, "http_max_bytes", 1024 * 1024)
    monkeypatch.setattr(config.settings, "user_agent", "MonitorTestBot/1.0")


@pytest.fixture
def sleep_calls(monkeypatch) -> list[float]:
    """拦截 time.sleep 并记录每次等待的秒数，避免测试真的等待。"""
    calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(fetcher.time, "sleep", fake_sleep)
    return calls


# ---------------------------------------------------------------------------
# 成功抓取、请求头与动态配置
# ---------------------------------------------------------------------------


def test_fetch_success_returns_html_and_sends_default_headers(server: _LiveServer) -> None:
    """200 响应返回原文，并带上默认 UA、Accept、Accept-Language 请求头。"""
    server.route("/page", _static(200, CHINESE_PAGE.encode("utf-8")))

    text = fetch(server.url("/page"))

    assert text == CHINESE_PAGE
    assert server.count("/page") == 1
    headers = server.last_headers("/page")
    assert _header(headers, "User-Agent") == "MonitorTestBot/1.0"
    assert "text/html" in (_header(headers, "Accept") or "")
    assert (_header(headers, "Accept-Language") or "").startswith("zh-CN")


def test_fetch_reads_user_agent_from_settings_dynamically(
    server: _LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认 UA 每次调用都从 config.settings 动态读取，而不是模块导入时缓存。"""
    server.route("/ua", _static(200, b"<html>ua</html>"))

    monkeypatch.setattr(config.settings, "user_agent", "FirstUA/1.0")
    fetch(server.url("/ua"))
    assert _header(server.last_headers("/ua"), "User-Agent") == "FirstUA/1.0"

    monkeypatch.setattr(config.settings, "user_agent", "SecondUA/2.0")
    fetch(server.url("/ua"))
    assert _header(server.last_headers("/ua"), "User-Agent") == "SecondUA/2.0"


def test_fetch_custom_headers_override_ua_and_keep_other_defaults(
    server: _LiveServer,
) -> None:
    """自定义 headers 只覆盖同名默认头（大小写不敏感），其余默认头不丢失。"""
    server.route("/echo", _static(200, b"<html>echo</html>"))

    fetch(
        server.url("/echo"),
        headers={"user-agent": "CustomUA/9.0", "X-Trace-Id": "trace-001"},
    )
    headers = server.last_headers("/echo")

    assert _header(headers, "User-Agent") == "CustomUA/9.0"
    assert _header(headers, "X-Trace-Id") == "trace-001"
    assert "text/html" in (_header(headers, "Accept") or "")
    assert (_header(headers, "Accept-Language") or "").startswith("zh-CN")
    # 覆盖 UA 后不应再出现第二个 User-Agent 头
    assert len([key for key in headers if key.lower() == "user-agent"]) == 1

    # 自定义头只影响本次调用，下一次调用仍使用默认 UA
    fetch(server.url("/echo"))
    assert _header(server.last_headers("/echo"), "User-Agent") == "MonitorTestBot/1.0"


# ---------------------------------------------------------------------------
# 中文页面编码解码
# ---------------------------------------------------------------------------


def test_fetch_decodes_utf8_with_charset_header(server: _LiveServer) -> None:
    server.route("/utf8", _static(200, CHINESE_PAGE.encode("utf-8"), "text/html; charset=utf-8"))

    assert fetch(server.url("/utf8")) == CHINESE_PAGE


def test_fetch_decodes_utf8_without_charset(server: _LiveServer) -> None:
    """响应头没有 charset（requests 默认按 ISO-8859-1 处理）时仍能正确解码 UTF-8 中文。"""
    server.route("/utf8-nocharset", _static(200, CHINESE_PAGE.encode("utf-8"), "text/html"))

    text = fetch(server.url("/utf8-nocharset"))

    assert "中文标题" in text
    assert "你好，世界！这里是中文正文。" in text
    assert "Ã" not in text  # 若被按 latin-1 误解码会产生这类乱码字符


def test_fetch_decodes_utf8_when_header_claims_latin1(server: _LiveServer) -> None:
    """响应头错误声明 ISO-8859-1、实际为 UTF-8 的中文页面，应按回退逻辑正确解码。"""
    server.route(
        "/utf8-latin1",
        _static(200, CHINESE_PAGE.encode("utf-8"), "text/html; charset=ISO-8859-1"),
    )

    text = fetch(server.url("/utf8-latin1"))

    assert "中文标题" in text
    assert "你好，世界！" in text
    assert "Ã" not in text


def test_fetch_decodes_gbk_with_charset_header(server: _LiveServer) -> None:
    server.route("/gbk", _static(200, CHINESE_PAGE.encode("gbk"), "text/html; charset=gbk"))

    text = fetch(server.url("/gbk"))

    assert "中文标题" in text
    assert "你好，世界！这里是中文正文。" in text
    assert text == CHINESE_PAGE


def test_fetch_decodes_gbk_without_charset(server: _LiveServer) -> None:
    """没有任何 charset 声明、响应头被当作 ISO-8859-1 的短 GBK 页面，应回退到 GB18030 正确解码。"""
    server.route("/gbk-nocharset", _static(200, CHINESE_PAGE.encode("gbk"), "text/html"))

    text = fetch(server.url("/gbk-nocharset"))

    assert "中文标题" in text
    assert "你好，世界！这里是中文正文。" in text


def test_fetch_decodes_short_gbk_without_charset(server: _LiveServer) -> None:
    """极短 GBK 页面无任何编码声明时，统计推断易误判为 big5hkscs/cp949，应优先按 GB18030 解码。"""
    server.route("/gbk-short", _static(200, SHORT_GBK_PAGE.encode("gbk"), "text/html"))

    text = fetch(server.url("/gbk-short"))

    assert "中文内容" in text
    assert text == SHORT_GBK_PAGE


def test_fetch_decodes_big5_with_meta_charset(server: _LiveServer) -> None:
    """响应头无 charset 时，依据页面内 <meta charset="big5"> 解码传统中文。"""
    server.route("/big5-meta", _static(200, BIG5_PAGE.encode("big5"), "text/html"))

    text = fetch(server.url("/big5-meta"))

    assert "繁體中文標題" in text
    assert "這是一個繁體中文頁面" in text


def test_fetch_decodes_big5_without_charset_via_apparent_encoding(
    server: _LiveServer,
) -> None:
    """响应头与 <meta> 都没有编码声明时，Big5 字节流虽可被 GB18030 解码但会出现假名乱码，
    应依据统计推断（apparent_encoding）改用 Big5 正确解码。"""
    server.route(
        "/big5-no-meta", _static(200, BIG5_NO_META_PAGE.encode("big5"), "text/html")
    )

    text = fetch(server.url("/big5-no-meta"))

    assert "繁體中文標題" in text
    assert "這是一個繁體中文頁面" in text
    assert "い" not in text  # 若误用 GB18030 解码，Big5 的 A4-A9 区会变成假名乱码
    assert "繁體" in text


def test_fetch_decodes_utf8_with_bom(server: _LiveServer) -> None:
    """带 UTF-8 BOM 的页面应正确解码且不把 BOM 字符带进结果。"""
    body = b"\xef\xbb\xbf" + CHINESE_PAGE.encode("utf-8")
    server.route("/bom", _static(200, body, "text/html"))

    text = fetch(server.url("/bom"))

    assert not text.startswith("\ufeff")
    assert text == CHINESE_PAGE


# ---------------------------------------------------------------------------
# 5xx 重试、4xx 不重试、Retry-After 与指数退避
# ---------------------------------------------------------------------------


def test_fetch_retries_5xx_then_succeeds(server: _LiveServer, sleep_calls: list[float]) -> None:
    """502/503 可重试，连续失败后在后续尝试成功返回。"""
    server.route(
        "/flaky",
        _sequence(
            [
                (502, b"bad gateway", "text/plain; charset=utf-8", None),
                (503, b"service unavailable", "text/plain; charset=utf-8", None),
                (200, CHINESE_PAGE.encode("utf-8"), "text/html; charset=utf-8", None),
            ]
        ),
    )

    text = fetch(server.url("/flaky"), backoff=0.1)

    assert text == CHINESE_PAGE
    assert server.count("/flaky") == 3
    assert sleep_calls == [0.1, 0.2]


def test_fetch_retries_exhausted_raises_http_error_with_details(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """重试耗尽后抛 FetchHTTPError，消息与属性包含 URL、状态码、尝试次数。"""
    server.route("/down", _static(500, b"internal error", "text/plain; charset=utf-8"))

    with pytest.raises(FetchHTTPError) as excinfo:
        fetch(server.url("/down"), retries=2, backoff=0.25)

    exc = excinfo.value
    assert exc.url == server.url("/down")
    assert exc.status_code == 500
    assert isinstance(exc, FetchError)
    assert server.count("/down") == 3  # retries=2 → 共 3 次尝试
    assert sleep_calls == [0.25, 0.5]

    message = str(exc)
    assert server.url("/down") in message
    assert "HTTP 状态码 500" in message
    assert "第 3/3 次尝试" in message
    assert "已重试 2 次" in message
    assert "失败" in message


def test_fetch_uses_settings_retries_by_default(
    server: _LiveServer, sleep_calls: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """未显式传 retries 时使用 settings.http_max_retries：默认 3 表示共 4 次尝试。"""
    server.route("/down-default", _static(500, b"err", "text/plain; charset=utf-8"))
    with pytest.raises(FetchHTTPError):
        fetch(server.url("/down-default"))
    assert server.count("/down-default") == 4
    assert sleep_calls == []  # autouse fixture 把 backoff 设为 0，不产生等待

    # 修改 settings 后下一次调用立即生效
    monkeypatch.setattr(config.settings, "http_max_retries", 1)
    server.route("/down-one", _static(500, b"err", "text/plain; charset=utf-8"))
    with pytest.raises(FetchHTTPError) as excinfo:
        fetch(server.url("/down-one"))
    assert server.count("/down-one") == 2
    assert "第 2/2 次尝试" in str(excinfo.value)


@pytest.mark.parametrize("status", [400, 403, 404, 410])
def test_fetch_4xx_is_not_retried(
    server: _LiveServer, sleep_calls: list[float], status: int
) -> None:
    """4xx（429 除外）只请求一次，直接抛 FetchHTTPError，不等待也不重试。"""
    path = f"/status-{status}"
    server.route(path, _static(status, b"client error", "text/plain; charset=utf-8"))

    with pytest.raises(FetchHTTPError) as excinfo:
        fetch(server.url(path), retries=3, backoff=0.5)

    exc = excinfo.value
    assert exc.status_code == status
    assert exc.url == server.url(path)
    assert server.count(path) == 1
    assert sleep_calls == []

    message = str(exc)
    assert f"HTTP 状态码 {status}" in message
    assert "第 1/4 次尝试" in message
    assert "已重试 0 次" in message


def test_fetch_backoff_is_exponential_and_capped(
    server: _LiveServer, sleep_calls: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """指数退避：第 n 次重试前等待 backoff * 2**(n-1)，并封顶到 http_backoff_max_seconds。"""
    monkeypatch.setattr(config.settings, "http_backoff_max_seconds", 100.0)
    server.route("/exp", _static(503, b"busy", "text/plain; charset=utf-8"))

    with pytest.raises(FetchHTTPError):
        fetch(server.url("/exp"), retries=3, backoff=0.1)

    assert server.count("/exp") == 4
    assert sleep_calls == [0.1, 0.2, 0.4]

    # 退避上限生效：10 → min(10, 12) → min(20, 12) → min(40, 12)
    sleep_calls.clear()
    monkeypatch.setattr(config.settings, "http_backoff_max_seconds", 12.0)
    server.route("/cap", _static(503, b"busy", "text/plain; charset=utf-8"))

    with pytest.raises(FetchHTTPError):
        fetch(server.url("/cap"), retries=3, backoff=10.0)

    assert sleep_calls == [10.0, 12.0, 12.0]


def test_fetch_zero_backoff_does_not_sleep(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """backoff=0 时重试之间不产生等待（也不会无意义地调用 sleep）。"""
    server.route("/no-wait", _static(500, b"err", "text/plain; charset=utf-8"))

    with pytest.raises(FetchHTTPError):
        fetch(server.url("/no-wait"), retries=2, backoff=0.0)

    assert server.count("/no-wait") == 3
    assert sleep_calls == []


def test_fetch_retry_after_429_is_respected_and_capped(
    server: _LiveServer, sleep_calls: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """429 的 Retry-After 优先于指数退避，同时受配置上限与 30 秒绝对上限约束。"""
    monkeypatch.setattr(config.settings, "http_backoff_max_seconds", 3.0)
    server.route(
        "/ra-429",
        _sequence(
            [
                (429, b"slow down", "text/plain; charset=utf-8", {"Retry-After": "120"}),
                (200, CHINESE_PAGE.encode("utf-8"), "text/html; charset=utf-8", None),
            ]
        ),
    )

    assert fetch(server.url("/ra-429")) == CHINESE_PAGE
    assert server.count("/ra-429") == 2
    assert sleep_calls == [3.0]  # 120 秒被 http_backoff_max_seconds=3 封顶

    # Retry-After 小于退避上限时按服务器给的值等待，而不是按 backoff 指数增长
    sleep_calls.clear()
    server.route(
        "/ra-429-small",
        _sequence(
            [
                (429, b"slow down", "text/plain; charset=utf-8", {"Retry-After": "1.5"}),
                (200, b"<html>ok</html>", "text/html; charset=utf-8", None),
            ]
        ),
    )
    assert fetch(server.url("/ra-429-small"), backoff=0.5) == "<html>ok</html>"
    assert sleep_calls == [1.5]

    # 即使配置上限很大，Retry-After 仍受 30 秒绝对上限保护
    sleep_calls.clear()
    monkeypatch.setattr(config.settings, "http_backoff_max_seconds", 100.0)
    server.route(
        "/ra-429-huge",
        _sequence(
            [
                (429, b"slow down", "text/plain; charset=utf-8", {"Retry-After": "3600"}),
                (200, b"<html>ok-huge</html>", "text/html; charset=utf-8", None),
            ]
        ),
    )
    assert fetch(server.url("/ra-429-huge")) == "<html>ok-huge</html>"
    assert sleep_calls == [30.0]


def test_fetch_retry_after_on_503(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """503 响应同样尊重 Retry-After。"""
    server.route(
        "/ra-503",
        _sequence(
            [
                (503, b"maintenance", "text/plain; charset=utf-8", {"Retry-After": "2"}),
                (200, b"<html>ok-503</html>", "text/html; charset=utf-8", None),
            ]
        ),
    )

    assert fetch(server.url("/ra-503"), backoff=0.25) == "<html>ok-503</html>"
    assert sleep_calls == [2.0]


def test_fetch_retry_after_http_date_is_parsed(
    server: _LiveServer, sleep_calls: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry-After 支持 HTTP-date 格式，并与退避上限取较小值。"""
    future = formatdate(time.time() + 120, usegmt=True)
    monkeypatch.setattr(config.settings, "http_backoff_max_seconds", 2.0)
    server.route(
        "/ra-date",
        _sequence(
            [
                (429, b"slow", "text/plain; charset=utf-8", {"Retry-After": future}),
                (200, b"<html>ok-date</html>", "text/html; charset=utf-8", None),
            ]
        ),
    )

    assert fetch(server.url("/ra-date")) == "<html>ok-date</html>"
    assert sleep_calls == [2.0]  # 未来 120 秒被上限 2 秒封顶


def test_fetch_invalid_retry_after_falls_back_to_backoff(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """Retry-After 无法解析时忽略该头，退回指数退避。"""
    server.route(
        "/ra-invalid",
        _sequence(
            [
                (503, b"busy", "text/plain; charset=utf-8", {"Retry-After": "not-a-date"}),
                (200, b"<html>ok-invalid</html>", "text/html; charset=utf-8", None),
            ]
        ),
    )

    assert fetch(server.url("/ra-invalid"), backoff=0.25) == "<html>ok-invalid</html>"
    assert sleep_calls == [0.25]


# ---------------------------------------------------------------------------
# monkeypatch 模拟超时、连接错误与其他 requests 异常
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error_cls", [requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout]
)
def test_fetch_timeout_retries_and_raises_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
    sleep_calls: list[float],
    error_cls: type[requests.exceptions.RequestException],
) -> None:
    """超时（读超时/连接超时）按重试次数重试，耗尽后抛 FetchTimeoutError。"""
    monkeypatch.setattr(config.settings, "http_timeout", 3.5)
    calls: list[dict[str, Any]] = []

    def fake_get(url: str, **kwargs: Any) -> Any:
        calls.append({"url": url, "kwargs": kwargs})
        raise error_cls("simulated timeout")

    monkeypatch.setattr(fetcher.requests, "get", fake_get)
    url = "https://example.invalid/slow"

    with pytest.raises(FetchTimeoutError) as excinfo:
        fetch(url, retries=2, backoff=0.25)

    exc = excinfo.value
    assert type(exc) is FetchTimeoutError
    assert isinstance(exc, FetchError)
    assert len(calls) == 3  # retries=2 → 共 3 次尝试
    assert all(call["url"] == url for call in calls)
    assert all(call["kwargs"]["timeout"] == 3.5 for call in calls)  # 默认 timeout 来自 settings
    assert all(call["kwargs"]["stream"] is True for call in calls)
    assert all(
        call["kwargs"]["headers"]["User-Agent"] == "MonitorTestBot/1.0" for call in calls
    )
    assert sleep_calls == [0.25, 0.5]

    message = str(exc)
    assert url in message
    assert "超时" in message
    assert "第 3/3 次尝试" in message
    assert "已重试 2 次" in message
    # 对外类型已转换，异常链保留原始异常以便排查
    assert isinstance(exc.__cause__, error_cls)

    # 显式传入 timeout 时覆盖 settings
    calls.clear()
    sleep_calls.clear()
    with pytest.raises(FetchTimeoutError) as explicit_exc:
        fetch(url, timeout=1.25, retries=0, backoff=0.25)
    assert len(calls) == 1
    assert calls[0]["kwargs"]["timeout"] == 1.25
    assert sleep_calls == []
    assert "第 1/1 次尝试" in str(explicit_exc.value)


def test_fetch_connection_error_retries_and_raises_connection_error(
    monkeypatch: pytest.MonkeyPatch, sleep_calls: list[float]
) -> None:
    """连接错误按重试次数重试，耗尽后抛 FetchConnectionError。"""
    calls: list[dict[str, Any]] = []

    def fake_get(url: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(fetcher.requests, "get", fake_get)
    url = "https://example.invalid/down"

    with pytest.raises(FetchConnectionError) as excinfo:
        fetch(url, retries=2, backoff=0.1)

    exc = excinfo.value
    assert type(exc) is FetchConnectionError
    assert isinstance(exc, FetchError)
    assert len(calls) == 3
    assert sleep_calls == [0.1, 0.2]

    message = str(exc)
    assert url in message
    assert "连接失败" in message
    assert "connection refused" in message
    assert "第 3/3 次尝试" in message
    assert isinstance(exc.__cause__, requests.exceptions.ConnectionError)


@pytest.mark.parametrize(
    "error_cls",
    [requests.exceptions.RequestException, requests.exceptions.ChunkedEncodingError],
)
def test_fetch_other_request_exceptions_are_converted_and_retried(
    monkeypatch: pytest.MonkeyPatch,
    sleep_calls: list[float],
    error_cls: type[requests.exceptions.RequestException],
) -> None:
    """未归类的 requests 异常按连接类错误转换并重试，不向调用方泄漏原始异常类型。"""
    calls: list[int] = []

    def fake_get(url: str, **kwargs: Any) -> Any:
        calls.append(1)
        raise error_cls("boom")

    monkeypatch.setattr(fetcher.requests, "get", fake_get)
    url = "https://example.invalid/weird"

    with pytest.raises(FetchConnectionError) as excinfo:
        fetch(url, retries=1, backoff=0.0)

    exc = excinfo.value
    assert type(exc) is FetchConnectionError
    assert not isinstance(exc, requests.exceptions.RequestException)
    assert len(calls) == 2
    assert sleep_calls == []
    message = str(exc)
    assert url in message
    assert "boom" in message
    assert "第 2/2 次尝试" in message


@pytest.mark.parametrize("bad_url", ["not-a-url", "ftp://example.invalid/file", ""])
def test_fetch_invalid_url_is_converted_without_retry(
    bad_url: str, sleep_calls: list[float]
) -> None:
    """非法 URL（缺少协议 / 不支持的协议 / 空串）转换为 FetchError 且不重试。"""
    with pytest.raises(FetchError) as excinfo:
        fetch(bad_url, retries=2, backoff=0.5)

    exc = excinfo.value
    # 不是 HTTP / 超时 / 连接类异常，而是携带“未重试”说明的基类 FetchError
    assert type(exc) is FetchError
    assert not isinstance(exc, (FetchHTTPError, FetchTimeoutError, FetchConnectionError))
    assert sleep_calls == []
    message = str(exc)
    assert "未重试" in message
    assert "not-a-url" in message or "ftp://" in message or "失败" in message


def test_fetch_non_latin1_custom_header_is_converted_without_retry(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """自定义请求头含中文等无法按 latin-1 编码的字符时，不发出请求、不重试并转为 FetchError。"""
    server.route("/never-reached", _static(200, b"<html>never</html>"))

    with pytest.raises(FetchError) as excinfo:
        fetch(
            server.url("/never-reached"),
            headers={"X-Note": "中文值"},
            retries=2,
            backoff=0.5,
        )

    exc = excinfo.value
    assert type(exc) is FetchError
    assert not isinstance(exc, (FetchHTTPError, FetchTimeoutError, FetchConnectionError))
    assert server.count("/never-reached") == 0  # 请求在发送前就失败了
    assert sleep_calls == []
    message = str(exc)
    assert server.url("/never-reached") in message
    assert "请求头" in message
    assert "未重试" in message


# ---------------------------------------------------------------------------
# max_bytes 响应体上限
# ---------------------------------------------------------------------------


def test_fetch_max_bytes_content_length_aborts_and_does_not_retry(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """Content-Length 超过 max_bytes 时不下载正文、不重试，抛基类 FetchError。"""
    body = ("<html><body>" + "超长内容" * 50 + "</body></html>").encode("utf-8")
    server.route("/big", _static(200, body, "text/html; charset=utf-8"))

    with pytest.raises(FetchError) as excinfo:
        fetch(server.url("/big"), max_bytes=100, retries=3, backoff=0.5)

    exc = excinfo.value
    assert type(exc) is FetchError  # 明确选择基类 FetchError，而不是 FetchHTTPError
    assert not isinstance(exc, FetchHTTPError)
    message = str(exc)
    assert server.url("/big") in message
    assert "超过上限" in message
    assert "100" in message
    assert "字节" in message
    assert server.count("/big") == 1
    assert sleep_calls == []


def test_fetch_max_bytes_aborts_streaming_body(
    server: _LiveServer, sleep_calls: list[float]
) -> None:
    """响应没有 Content-Length 时，流式读取超过 max_bytes 立即中止下载且不重试。"""
    with pytest.raises(FetchError) as excinfo:
        fetch(server.url("/big-stream"), max_bytes=100, retries=2, backoff=0.5)

    exc = excinfo.value
    assert type(exc) is FetchError
    message = str(exc)
    assert server.url("/big-stream") in message
    assert "超过上限" in message
    assert "已读取" in message
    assert "100" in message
    assert server.count("/big-stream") == 1
    assert sleep_calls == []


def test_fetch_max_bytes_default_comes_from_settings(
    server: _LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未显式传 max_bytes 时使用 settings.http_max_bytes。"""
    monkeypatch.setattr(config.settings, "http_max_bytes", 64)
    body = ("<html><body>" + "内容" * 60 + "</body></html>").encode("utf-8")
    server.route("/settings-big", _static(200, body, "text/html; charset=utf-8"))

    with pytest.raises(FetchError) as excinfo:
        fetch(server.url("/settings-big"), retries=1)

    assert "64" in str(excinfo.value)
    assert "超过上限" in str(excinfo.value)
    assert server.count("/settings-big") == 1


# ---------------------------------------------------------------------------
# 日志行为
# ---------------------------------------------------------------------------


def test_fetch_logs_failures_without_sensitive_headers(
    server: _LiveServer, caplog: pytest.LogCaptureFixture
) -> None:
    """每次失败都记录 URL、尝试序号与原因；绝不把 Authorization 等敏感请求头写进日志。"""
    server.route(
        "/log-retry",
        _sequence(
            [
                (503, b"busy", "text/plain; charset=utf-8", {"Retry-After": "0"}),
                (200, b"<html>ok</html>", "text/html; charset=utf-8", None),
            ]
        ),
    )
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger="core.fetcher"):
        text = fetch(
            server.url("/log-retry"),
            headers={
                "Authorization": "Bearer super-secret-token",
                "X-Api-Key": "secret-key-123",
            },
        )

    assert text == "<html>ok</html>"
    records = [record for record in caplog.records if record.name == "core.fetcher"]
    assert len(records) == 1  # 一次可重试失败 → 一条 warning
    message = records[0].getMessage()
    assert "抓取失败" in message
    assert "第 1/4 次尝试" in message
    assert server.url("/log-retry") in message
    assert "HTTP 状态码 503" in message

    # 敏感请求头绝不能出现在任何日志记录里
    assert "super-secret-token" not in caplog.text
    assert "secret-key-123" not in caplog.text
    assert "Authorization" not in caplog.text
    assert "X-Api-Key" not in caplog.text


def test_fetch_logs_each_failed_attempt_and_terminal_error(
    server: _LiveServer, caplog: pytest.LogCaptureFixture, sleep_calls: list[float]
) -> None:
    """重试耗尽时每轮失败都有日志；最后一次与不可重试的 4xx 以 ERROR 记录。"""
    server.route("/always-503", _static(503, b"busy", "text/plain; charset=utf-8"))
    caplog.clear()

    with (
        caplog.at_level(logging.WARNING, logger="core.fetcher"),
        pytest.raises(FetchHTTPError),
    ):
        fetch(server.url("/always-503"), retries=1, backoff=0.0)

    records = [record for record in caplog.records if record.name == "core.fetcher"]
    assert len(records) == 2  # 第一次失败（warning）+ 重试耗尽（error）
    assert records[0].levelno == logging.WARNING
    assert records[1].levelno == logging.ERROR
    assert "第 1/2 次尝试" in records[0].getMessage()
    assert "HTTP 状态码 503" in records[0].getMessage()
    assert "第 2/2 次尝试" in records[1].getMessage()
    assert "重试次数已用尽" in records[1].getMessage()
    assert all(server.url("/always-503") in record.getMessage() for record in records)

    # 404 不重试，但同样记录一条 ERROR 日志
    caplog.clear()
    server.route("/always-404", _static(404, b"nope", "text/plain; charset=utf-8"))
    with (
        caplog.at_level(logging.WARNING, logger="core.fetcher"),
        pytest.raises(FetchHTTPError),
    ):
        fetch(server.url("/always-404"), retries=3, backoff=0.0)

    records = [record for record in caplog.records if record.name == "core.fetcher"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert server.url("/always-404") in records[0].getMessage()
    assert "第 1/4 次尝试" in records[0].getMessage()
    assert "不可重试" in records[0].getMessage()


def test_fetch_invalid_timeout_raises_value_error(sleep_calls: list[float]) -> None:
    """timeout <= 0 属于调用参数错误，直接抛 ValueError 且不发起请求。"""
    with pytest.raises(ValueError, match="timeout"):
        fetch("https://example.invalid/never", timeout=0)
    assert sleep_calls == []
