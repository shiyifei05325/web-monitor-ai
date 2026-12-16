"""core/summarizer.py 的单元测试。

所有测试都在本机回环地址上用临时 HTTP 服务模拟 OpenAI 兼容接口，
不访问真实网络、不消耗真实额度；重试退避基数设为 0，保证快速且确定。
"""

from __future__ import annotations

import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

import config
from core import summarizer

MODEL = "fake-model"
API_KEY = "sk-test-secret-key"
TITLE = "示例新闻标题"
URL = "https://example.com/news/1"
CONTENT = "这是正文第一段，包含唯一标记 BODY-MARKER-123。\n第二段内容。"
SUMMARY = f"{TITLE}\n- 要点一\n- 要点二\n原文链接：{URL}"


# ---------------------------------------------------------------------------
# 本地假 OpenAI 服务
# ---------------------------------------------------------------------------


def _completion(content: str | None) -> dict[str, Any]:
    """构造标准的 chat.completion 响应体。"""

    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }


def _error_body(
    message: str = "fake error",
    error_type: str = "server_error",
    code: str | None = None,
) -> dict[str, Any]:
    """构造 OpenAI 风格的错误响应体。"""

    return {
        "error": {
            "message": message,
            "type": error_type,
            "param": None,
            "code": code,
        }
    }


class _FakeLLMHandler(BaseHTTPRequestHandler):
    """记录请求并按预设队列返回响应的假 /v1/chat/completions 处理器。"""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = None
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": raw_body,
                "json": payload,
            }
        )

        responses: list[tuple[int, Any]] = self.server.responses  # type: ignore[attr-defined]
        if responses:
            status, body = responses.pop(0)
        else:
            # 队列耗尽时兜底返回成功，避免测试挂起；请求次数断言会暴露多余请求。
            status, body = 200, _completion("默认摘要")

        if isinstance(body, (dict, list)):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif isinstance(body, str):
            encoded = body.encode("utf-8")
            content_type = "text/plain; charset=utf-8"
        else:
            encoded = bytes(body)
            content_type = "application/octet-stream"

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """静默处理，避免测试输出被访问日志淹没。"""


@pytest.fixture()
def llm_server():
    """启动本地假 LLM 服务，测试结束后关闭。"""

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeLLMHandler)
    server.daemon_threads = True
    server.requests = []  # type: ignore[attr-defined]
    server.responses = []  # type: ignore[attr-defined]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _base_url(server: ThreadingHTTPServer) -> str:
    """返回假服务的 OpenAI 兼容 base_url。"""

    host, port = server.server_address[:2]
    return f"http://{host}:{port}/v1"


def _make_settings(base_url: str, **overrides: Any) -> config.Settings:
    """构造一份指向假服务、退避基数为 0 的测试配置。"""

    values: dict[str, Any] = {
        "llm_base_url": base_url,
        "llm_api_key": API_KEY,
        "llm_model": MODEL,
        "llm_timeout": 5.0,
        "llm_max_retries": 2,
        "llm_temperature": 0.2,
        "llm_max_tokens": 256,
        "llm_max_content_chars": 6000,
        "llm_retry_base_seconds": 0.0,
    }
    values.update(overrides)
    return config.Settings(**values)


def _get_unused_port() -> int:
    """拿一个当前空闲的本机端口，用于模拟连接失败。"""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _use_settings(
    monkeypatch: pytest.MonkeyPatch, base_url: str, **overrides: Any
) -> config.Settings:
    """替换全局 ``config.settings`` 并返回新配置。"""

    settings = _make_settings(base_url, **overrides)
    monkeypatch.setattr(config, "settings", settings)
    return settings


# ---------------------------------------------------------------------------
# 提示词模板
# ---------------------------------------------------------------------------


def test_prompt_template_is_exact() -> None:
    """提示词模板必须与需求逐字一致，避免误改关键约束。"""

    expected = """你是一名信息摘要助手。请根据下面的网页内容生成中文摘要，要求：
1. 第一行写标题；
2. 用 2-3 个要点概括核心信息，每个要点一句话，不超过 40 字；
3. 末尾附上原文链接；
4. 只基于给定内容总结，不补充、不编造、不发表评论；
5. 总字数控制在 150 字以内。
网页标题：{title}
网页内容：{content}
原文链接：{url}"""
    assert summarizer.SUMMARY_PROMPT_TEMPLATE == expected


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


def test_summarize_success_sends_expected_request(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功摘要：校验请求体、模型、提示词内容与返回值。"""

    llm_server.responses = [(200, _completion(SUMMARY))]  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=0)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    # 模型输出已包含标题与原文链接，后处理不应重复追加。
    assert result == SUMMARY
    assert len(llm_server.requests) == 1  # type: ignore[attr-defined]

    request = llm_server.requests[0]  # type: ignore[attr-defined]
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"].get("authorization") == f"Bearer {API_KEY}"
    assert request["headers"].get("content-type", "").startswith("application/json")

    payload = request["json"]
    assert payload["model"] == MODEL
    assert payload["temperature"] == pytest.approx(0.2)
    assert payload["max_tokens"] == 256
    assert payload.get("stream") in (None, False)
    assert len(payload["messages"]) == 1
    assert payload["messages"][0]["role"] == "user"

    prompt = payload["messages"][0]["content"]
    assert TITLE in prompt
    assert CONTENT in prompt
    assert URL in prompt
    # 模板核心句与字段标签必须保留。
    for phrase in (
        "你是一名信息摘要助手",
        "2-3 个要点",
        "不超过 40 字",
        "末尾附上原文链接",
        "只基于给定内容总结，不补充、不编造、不发表评论",
        "总字数控制在 150 字以内",
        "网页标题：",
        "网页内容：",
        "原文链接：",
    ):
        assert phrase in prompt
    assert "内容过长，已截断" not in prompt


# ---------------------------------------------------------------------------
# 重试与降级
# ---------------------------------------------------------------------------


def test_500_is_retried_then_succeeds(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """500 属于瞬时错误：重试后成功，共发出 3 次请求。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (500, _error_body("server exploded once")),
        (500, _error_body("server exploded twice")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=2)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == SUMMARY
    assert len(llm_server.requests) == 3  # type: ignore[attr-defined]


def test_retry_exhausted_returns_fallback(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重试次数用尽后返回降级摘要，请求次数为 首次 + max_retries。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (500, _error_body("always broken")),
        (500, _error_body("always broken")),
        (500, _error_body("always broken")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=2)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert len(llm_server.requests) == 3  # type: ignore[attr-defined]
    assert result == summarizer.build_fallback_summary(TITLE, CONTENT, URL)
    assert "摘要（自动降级）：" in result


def test_429_is_retried_then_succeeds(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 429 限流同样属于可重试错误。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (429, _error_body("rate limited", "rate_limit_error", "rate_limit")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=1)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == SUMMARY
    assert len(llm_server.requests) == 2  # type: ignore[attr-defined]


def test_401_is_not_retried_and_falls_back(
    llm_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """401 认证失败不可重试：只请求一次并直接返回降级摘要。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (401, _error_body("invalid api key", "invalid_request_error", "invalid_api_key")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=3)

    with caplog.at_level(logging.WARNING, logger="core.summarizer"):
        result = summarizer.summarize(TITLE, CONTENT, URL)

    assert len(llm_server.requests) == 1  # type: ignore[attr-defined]
    assert result == summarizer.build_fallback_summary(TITLE, CONTENT, URL)
    # 最终失败必须记录 error 级别日志，且不能泄露 API Key 或正文。
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors, "最终失败应记录 error 日志"
    assert API_KEY not in caplog.text
    assert "BODY-MARKER-123" not in caplog.text


def test_connection_failure_returns_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连接被拒绝时（如本地端口未监听）不抛异常，直接降级。"""

    closed_port = _get_unused_port()
    _use_settings(
        monkeypatch,
        f"http://127.0.0.1:{closed_port}/v1",
        llm_timeout=2.0,
        llm_max_retries=1,
    )

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == summarizer.build_fallback_summary(TITLE, CONTENT, URL)


def test_unconfigured_llm_returns_fallback_without_requests(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LLM 三要素未配齐时直接降级，不发送任何请求。"""

    # 只有 base_url、缺少 API Key 与模型名。
    _use_settings(
        monkeypatch,
        _base_url(llm_server),
        llm_api_key="",
        llm_model="",
        llm_max_retries=2,
    )

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == summarizer.build_fallback_summary(TITLE, CONTENT, URL)
    assert len(llm_server.requests) == 0  # type: ignore[attr-defined]


def test_empty_response_is_retried_then_succeeds(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """空响应视为失败并进入重试：空串与纯空白各一次后成功。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (200, _completion("")),
        (200, _completion("   \n  ")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=2)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == SUMMARY
    assert len(llm_server.requests) == 3  # type: ignore[attr-defined]


def test_empty_response_exhausted_returns_fallback(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续空响应耗尽重试次数后返回降级摘要。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (200, _completion("")),
        (200, _completion(None)),
        (200, _completion("")),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=2)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert len(llm_server.requests) == 3  # type: ignore[attr-defined]
    assert result == summarizer.build_fallback_summary(TITLE, CONTENT, URL)


def test_empty_choices_response_is_treated_as_empty_and_retried(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """choices 为空列表同样视为空响应：重试后成功。"""

    empty_choices = {
        "id": "chatcmpl-empty",
        "object": "chat.completion",
        "created": 1700000000,
        "model": MODEL,
        "choices": [],
    }
    llm_server.responses = [  # type: ignore[attr-defined]
        (200, empty_choices),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=1)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == SUMMARY
    assert len(llm_server.requests) == 2  # type: ignore[attr-defined]


def test_retry_uses_exponential_backoff(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退避时间按 base * 2**attempt 增长：0.5 秒后第一次重试，1.0 秒后第二次。"""

    delays: list[float] = []
    monkeypatch.setattr(summarizer.time, "sleep", lambda seconds: delays.append(seconds))
    llm_server.responses = [  # type: ignore[attr-defined]
        (500, _error_body("broken 1")),
        (500, _error_body("broken 2")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(
        monkeypatch,
        _base_url(llm_server),
        llm_max_retries=2,
        llm_retry_base_seconds=0.5,
    )

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == SUMMARY
    assert delays == [0.5, 1.0]


def test_retry_warnings_do_not_leak_key_or_content(
    llm_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """重试时记录 warning，但日志里不能出现 API Key 或网页正文。"""

    llm_server.responses = [  # type: ignore[attr-defined]
        (500, _error_body("server exploded")),
        (200, _completion(SUMMARY)),
    ]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=1)

    with caplog.at_level(logging.WARNING, logger="core.summarizer"):
        result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == SUMMARY
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "重试过程应记录 warning"
    assert any("重试" in record.getMessage() for record in warnings)
    assert API_KEY not in caplog.text
    assert "BODY-MARKER-123" not in caplog.text


# ---------------------------------------------------------------------------
# 正文截断
# ---------------------------------------------------------------------------


def test_content_is_truncated_before_sending(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正文超过 llm_max_content_chars 时只保留首部，并附带截断提示。"""

    llm_server.responses = [(200, _completion(SUMMARY))]  # type: ignore[attr-defined]
    long_content = "开头标记" + "甲" * 100 + "末尾标记TAIL"
    _use_settings(
        monkeypatch,
        _base_url(llm_server),
        llm_max_content_chars=10,
        llm_max_retries=0,
    )

    result = summarizer.summarize(TITLE, long_content, URL)

    assert result == SUMMARY
    request = llm_server.requests[0]  # type: ignore[attr-defined]
    prompt = request["json"]["messages"][0]["content"]

    # 保留正文前 10 个字符：“开头标记” + 6 个“甲”。
    assert "开头标记" + "甲" * 6 in prompt
    assert "甲" * 7 not in prompt
    assert "末尾标记TAIL" not in prompt
    assert "内容过长，已截断" in prompt
    # 截断只发生在正文部分，模板其他文字与标题、链接保持完整。
    assert TITLE in prompt
    assert URL in prompt
    assert "总字数控制在 150 字以内。" in prompt


def test_content_not_truncated_when_within_limit(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正文未超限时不出现截断提示，正文原样进入提示词。"""

    llm_server.responses = [(200, _completion(SUMMARY))]  # type: ignore[attr-defined]
    _use_settings(
        monkeypatch,
        _base_url(llm_server),
        llm_max_content_chars=len(CONTENT),
        llm_max_retries=0,
    )

    summarizer.summarize(TITLE, CONTENT, URL)

    prompt = llm_server.requests[0]["json"]["messages"][0]["content"]  # type: ignore[attr-defined]
    assert CONTENT in prompt
    assert "内容过长，已截断" not in prompt


# ---------------------------------------------------------------------------
# 后处理
# ---------------------------------------------------------------------------


def _run_with_response(
    llm_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    response_text: str,
    **overrides: Any,
) -> str:
    """让假服务返回指定文本并执行一次 summarize。"""

    llm_server.responses = [(200, _completion(response_text))]  # type: ignore[attr-defined]
    _use_settings(
        monkeypatch, _base_url(llm_server), llm_max_retries=0, **overrides
    )
    return summarizer.summarize(TITLE, CONTENT, URL)


def test_postprocess_adds_missing_title_and_link(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型输出既没有标题也没有链接时，补标题行并在末尾补链接。"""

    raw = "模型生成的摘要正文，没有标题也没有链接。"

    result = _run_with_response(llm_server, monkeypatch, raw)

    assert result == f"标题：{TITLE}\n{raw}\n原文链接：{URL}"
    assert result.count(URL) == 1
    assert result.count(TITLE) == 1


def test_postprocess_adds_only_missing_link(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型输出已有标题、缺少链接时，只补链接，不重复标题。"""

    raw = f"{TITLE}\n- 要点一\n- 要点二"

    result = _run_with_response(llm_server, monkeypatch, raw)

    assert result == f"{raw}\n原文链接：{URL}"
    assert result.count(TITLE) == 1
    assert result.count(URL) == 1


def test_postprocess_adds_only_missing_title(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型输出已有链接、缺少标题时，只在第一行前补标题。"""

    raw = f"- 要点一\n- 要点二\n原文链接：{URL}"

    result = _run_with_response(llm_server, monkeypatch, raw)

    assert result == f"标题：{TITLE}\n{raw}"
    assert result.count(TITLE) == 1
    assert result.count(URL) == 1


def test_postprocess_strips_and_keeps_existing_title_and_link(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标题与链接都齐全时不重复追加，并去掉首尾空白。"""

    raw = f"\n  {TITLE}\n- 要点一\n原文链接：{URL}  \n\n"

    result = _run_with_response(llm_server, monkeypatch, raw)

    assert result == f"{TITLE}\n- 要点一\n原文链接：{URL}"
    assert result.count(TITLE) == 1
    assert result.count(URL) == 1


def test_postprocess_skips_empty_title_and_url(
    llm_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标题、链接为空时不追加对应行。"""

    llm_server.responses = [(200, _completion("只有摘要正文"))]  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _base_url(llm_server), llm_max_retries=0)

    result = summarizer.summarize("", "正文内容", "")

    assert result == "只有摘要正文"
    assert "标题：" not in result
    assert "原文链接：" not in result


# ---------------------------------------------------------------------------
# 降级摘要
# ---------------------------------------------------------------------------


def test_build_fallback_summary_format_and_limit() -> None:
    """降级摘要规范空白、正文最多 200 字，格式固定。"""

    raw_content = "  第一段  内容\n\n第二段\t内容  " + "甲" * 500
    normalized = " ".join(raw_content.split())

    result = summarizer.build_fallback_summary(TITLE, raw_content, URL)

    expected = (
        f"标题：{TITLE}\n"
        f"摘要（自动降级）：{normalized[:200]}\n"
        f"原文链接：{URL}"
    )
    assert result == expected

    lines = result.splitlines()
    assert len(lines) == 3
    body = lines[1][len("摘要（自动降级）：") :]
    assert len(body) == 200
    assert body == normalized[:200]
    assert "\n" not in body
    assert "  " not in body


def test_build_fallback_summary_short_content() -> None:
    """短正文原样保留（仅规范空白），空标题与空链接省略对应行。"""

    assert (
        summarizer.build_fallback_summary("  多行\n标题  ", "  短正文\t内容  ", "")
        == "标题：多行 标题\n摘要（自动降级）：短正文 内容"
    )
    assert (
        summarizer.build_fallback_summary("", "短正文", URL)
        == f"摘要（自动降级）：短正文\n原文链接：{URL}"
    )


def test_build_fallback_summary_empty_content_placeholder() -> None:
    """正文为空（或只有空白）时使用占位文案，且标题/链接为空时省略对应行。"""

    assert summarizer.build_fallback_summary("", "   \n\t ", "") == (
        "摘要（自动降级）：（正文为空）"
    )
    assert summarizer.build_fallback_summary(TITLE, "", URL) == (
        f"标题：{TITLE}\n摘要（自动降级）：（正文为空）\n原文链接：{URL}"
    )


def test_summarize_never_raises_with_broken_settings_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使 config.settings 缺少全部属性，summarize 也返回降级摘要而不抛异常。"""

    monkeypatch.setattr(config, "settings", object())

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == summarizer.build_fallback_summary(TITLE, CONTENT, URL)


def test_client_is_closed_and_close_error_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """客户端在 finally 中关闭；即使 close() 抛异常也不影响摘要返回。"""

    created: list[Any] = []
    expected_summary = f"{TITLE}\n- 要点一\n原文链接：{URL}"

    class _FakeCompletions:
        def create(self, **kwargs: Any) -> dict[str, Any]:
            return {"choices": [{"message": {"content": expected_summary}}]}

    class _FakeChat:
        def __init__(self) -> None:
            self.completions = _FakeCompletions()

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.chat = _FakeChat()
            self.closed = False
            created.append(self)

        def close(self) -> None:
            self.closed = True
            raise RuntimeError("close failed")

    monkeypatch.setattr(summarizer, "OpenAI", _FakeClient)
    _use_settings(monkeypatch, "http://127.0.0.1:9/v1", llm_max_retries=0)

    result = summarizer.summarize(TITLE, CONTENT, URL)

    assert result == expected_summary
    assert len(created) == 1
    client = created[0]
    assert client.closed is True
    assert client.kwargs["api_key"] == API_KEY
    assert client.kwargs["base_url"] == "http://127.0.0.1:9/v1"
    assert client.kwargs["max_retries"] == 0
    assert client.kwargs["timeout"] == 5.0
