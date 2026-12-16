"""测试用本地 HTTP 模拟服务。

所有测试都在 127.0.0.1 的临时端口上完成，不访问真实网络。该模块本身不
以 test_ 开头，因此不会被 pytest 当作测试用例收集。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit


@dataclass
class MockResponse:
    """模拟 HTTP 响应。"""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class RequestRecord:
    """服务端收到的一次请求，供断言使用。"""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text) if self.text else None

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")


def json_response(payload: Any, status: int = 200, headers: Mapping[str, str] | None = None) -> MockResponse:
    """构造 JSON 响应。"""

    merged = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        merged.update(headers)
    return MockResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=merged,
    )


def text_response(text: str, status: int = 200, content_type: str = "text/html; charset=utf-8") -> MockResponse:
    """构造文本/HTML 响应。"""

    return MockResponse(
        status=status,
        body=text.encode("utf-8"),
        headers={"Content-Type": content_type},
    )


def chat_completion(content: str, model: str = "test-model") -> dict[str, Any]:
    """构造 OpenAI Chat Completions 兼容响应。"""

    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }


RouteHandler = Callable[[RequestRecord], MockResponse]


class _MockHTTPServer(ThreadingHTTPServer):
    """携带路由与请求记录的 ThreadingHTTPServer。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], owner: "MockWebServer") -> None:
        super().__init__(address, _MockRequestHandler)
        self.owner = owner


class _MockRequestHandler(BaseHTTPRequestHandler):
    """把请求交给 MockWebServer 路由处理。"""

    server_version = "WebMonitorMock/1.0"
    protocol_version = "HTTP/1.1"

    def _handle(self) -> None:  # noqa: C901 - HTTP 分发逻辑集中在此处更直观
        length_header = self.headers.get("Content-Length")
        try:
            content_length = int(length_header) if length_header else 0
        except ValueError:
            content_length = 0
        body = self.rfile.read(content_length) if content_length > 0 else b""
        record = RequestRecord(
            method=self.command,
            path=self.path,
            headers={key.lower(): value for key, value in self.headers.items()},
            body=body,
        )
        owner: MockWebServer = self.server.owner  # type: ignore[attr-defined]
        owner.requests.append(record)
        handler = owner.route_for(record.path)
        try:
            response = handler(record) if handler is not None else json_response(
                {"error": f"no mock route for {record.path}"}, status=404
            )
        except Exception as exc:  # 测试路由自身异常时返回 500，便于定位
            response = json_response({"error": f"mock handler failed: {exc}"}, status=500)

        self.send_response(response.status)
        has_content_type = any(key.lower() == "content-type" for key in response.headers)
        if not has_content_type:
            self.send_header("Content-Type", "application/octet-stream")
        for key, value in response.headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and response.body:
            try:
                self.wfile.write(response.body)
            except (BrokenPipeError, ConnectionResetError):
                # 客户端提前断开（例如超时测试）属于预期情况。
                pass
        self.close_connection = True

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_HEAD = _handle

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """静默 HTTP 访问日志，避免测试输出被刷屏。"""


class MockWebServer:
    """本地多路由 HTTP 模拟服务，支持上下文管理。"""

    def __init__(self) -> None:
        self._routes: dict[str, RouteHandler] = {}
        self.requests: list[RequestRecord] = []
        self._httpd: _MockHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def add_route(self, path: str, handler: RouteHandler) -> None:
        """注册路由；path 只匹配 URL 的路径部分（忽略查询串）。"""

        if not path.startswith("/"):
            raise ValueError("路由路径必须以 / 开头")
        self._routes[path] = handler

    def route_for(self, raw_path: str) -> RouteHandler | None:
        """按路径查找处理器；未命中返回 None。"""

        path = urlsplit(raw_path).path
        if path in self._routes:
            return self._routes[path]
        return None

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        if self._httpd is None:
            raise RuntimeError("模拟服务尚未启动")
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def start(self) -> "MockWebServer":
        """在随机空闲端口启动后台服务线程。"""

        if self._httpd is not None:
            return self
        self._httpd = _MockHTTPServer((self.host, 0), self)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="mock-web-server",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """关闭服务并等待线程退出。"""

        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "MockWebServer":
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    def requests_for(self, path: str) -> list[RequestRecord]:
        """返回命中某个路径（忽略查询串）的全部请求。"""

        return [record for record in self.requests if urlsplit(record.path).path == path]

    def clear_requests(self) -> None:
        """清空已捕获的请求，便于分段断言。"""

        self.requests.clear()


def find_free_port() -> int:
    """获取一个当前空闲的本机端口（用于子进程/外部服务测试）。"""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
