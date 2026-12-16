"""core/notifier.py 的单元测试。

- HTTP 渠道（企业微信 / Server酱 / PushPlus）使用本机回环地址上的临时 HTTP 服务，
  不访问真实网络；
- 邮件渠道用 monkeypatch 替换 ``smtplib.SMTP_SSL`` / ``smtplib.SMTP``，不连接真实
  SMTP 服务器；
- 所有测试均为离线、快速、确定性测试。
"""

from __future__ import annotations

import json
import logging
import smtplib
import socket
import ssl
import threading
from email import message_from_string, policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs

import pytest

import config
from core import notifier

TARGET = "测试目标"
TITLE = "示例标题"
SUMMARY = "- 要点一\n- 要点二"
URL = "https://example.com/a"
MESSAGE = notifier.format_notification(TARGET, TITLE, SUMMARY, URL)

WECHAT_KEY = "wechat-secret-key-123"
SERVERCHAN_KEY = "SCT-secret-key-456"
PUSHPLUS_TOKEN = "pushplus-secret-token-789"
EMAIL_PASSWORD = "smtp-secret-password"
SMTP_HOST = "smtp.example.com"
SMTP_USER = "bot@example.com"


# ---------------------------------------------------------------------------
# 本地假 HTTP 服务
# ---------------------------------------------------------------------------


def _default_responder(record: dict[str, Any]) -> tuple[int, Any]:
    """按请求路径返回各渠道的成功响应。"""

    path = record["path"]
    if path.startswith("/cgi-bin/webhook/send"):
        return 200, {"errcode": 0, "errmsg": "ok"}
    if path.startswith("/sc/") and path.endswith(".send"):
        return 200, {"code": 0, "message": "ok"}
    if path.startswith("/pushplus"):
        return 200, {"code": 200, "msg": "请求成功"}
    return 404, {"error": "unknown path"}


class _FakeHTTPHandler(BaseHTTPRequestHandler):
    """记录 POST 请求并按 ``server.responder`` 返回响应。"""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length)
        try:
            parsed_json = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed_json = None
        record: dict[str, Any] = {
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": raw_body,
            "json": parsed_json,
        }
        server = self.server
        server.requests.append(record)  # type: ignore[attr-defined]

        responder: Callable[[dict[str, Any]], tuple[int, Any]] = (
            getattr(server, "responder", None) or _default_responder
        )
        status, body = responder(record)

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
        """静默处理，避免访问日志淹没测试输出。"""


@pytest.fixture()
def http_server():
    """启动本地假推送服务，测试结束后关闭。"""

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHTTPHandler)
    server.daemon_threads = True
    server.requests = []  # type: ignore[attr-defined]
    server.responder = _default_responder  # type: ignore[attr-defined]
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
    host, port = server.server_address[:2]
    return f"http://{host}:{port}"


def _local_settings(server: ThreadingHTTPServer, **overrides: Any) -> config.Settings:
    """构造全部 HTTP 渠道都指向本地假服务的配置。"""

    base = _base_url(server)
    values: dict[str, Any] = {
        "wechat_work_webhook": f"{base}/cgi-bin/webhook/send?key={WECHAT_KEY}",
        "serverchan_key": SERVERCHAN_KEY,
        "serverchan_api_base": f"{base}/sc",
        "pushplus_token": PUSHPLUS_TOKEN,
        "pushplus_api_url": f"{base}/pushplus",
        "http_timeout": 5.0,
    }
    values.update(overrides)
    return config.Settings(**values)


def _email_settings(**overrides: Any) -> config.Settings:
    """构造一份邮件渠道配置完整的测试配置。"""

    values: dict[str, Any] = {
        "smtp_host": SMTP_HOST,
        "smtp_port": 465,
        "smtp_user": SMTP_USER,
        "smtp_password": EMAIL_PASSWORD,
        "smtp_from": "",
        "email_to": "ops@example.com; dev@example.com, ops@example.com",
        "smtp_use_ssl": True,
        "smtp_use_tls": False,
        "smtp_timeout": 15.0,
        "email_subject_prefix": "【网页监控】",
    }
    values.update(overrides)
    return config.Settings(**values)


def _use_settings(monkeypatch: pytest.MonkeyPatch, settings: Any) -> None:
    monkeypatch.setattr(config, "settings", settings)


def _form(record: dict[str, Any]) -> dict[str, str]:
    """解析 x-www-form-urlencoded 请求体，返回 {字段: 第一个值}。"""

    parsed = parse_qs(record["body"].decode("utf-8"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _closed_port() -> int:
    """拿一个当前空闲的本机端口，用于模拟连接失败。"""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# 通知正文格式化
# ---------------------------------------------------------------------------


def test_format_notification_sections_and_single_link() -> None:
    """正文包含目标名、标题、摘要，链接只出现一次，各部分用空行分隔。"""

    raw = notifier.format_notification(
        "我的目标", "文章标题", "摘要第一行\n摘要第二行", "https://example.com/news"
    )

    assert raw == (
        "监控目标：我的目标\n"
        "标题：文章标题\n"
        "\n"
        "摘要第一行\n摘要第二行\n"
        "\n"
        "原文链接：https://example.com/news"
    )
    assert raw.count("https://example.com/news") == 1
    assert "摘要第一行\n摘要第二行" in raw


def test_format_notification_does_not_duplicate_existing_link() -> None:
    """摘要中已经包含链接时不再追加“原文链接”行。"""

    link = "https://example.com/news"
    summary_with_link = f"摘要内容\n原文链接：{link}"
    raw = notifier.format_notification("目标", "标题", summary_with_link, link)

    assert raw.count(link) == 1
    assert raw.endswith(summary_with_link)
    assert "监控目标：目标" in raw
    assert "标题：标题" in raw

    # 链接出现在摘要句子中间时同样不重复追加。
    inline_summary = f"详情见 {link} 的说明。"
    inline = notifier.format_notification("目标", "标题", inline_summary, link)
    assert inline.count(link) == 1
    assert not inline.endswith(f"原文链接：{link}")


def test_format_notification_handles_empty_parts() -> None:
    """空目标/标题/摘要/链接均能优雅处理，不出现多余空行或 None。"""

    assert notifier.format_notification("", "", "只有摘要", "") == "只有摘要"
    assert notifier.format_notification("目标", "", "", "") == "监控目标：目标"
    assert notifier.format_notification("", "", "", "https://example.com/x") == (
        "原文链接：https://example.com/x"
    )
    assert notifier.format_notification("", "", "", "") == ""

    cleaned = notifier.format_notification("  多行\n目标  ", " 标题\t文本 ", " 摘要 ", "")
    assert cleaned == "监控目标：多行 目标\n标题：标题 文本\n\n摘要"
    assert "None" not in cleaned


# ---------------------------------------------------------------------------
# 企业微信群机器人
# ---------------------------------------------------------------------------


def test_wechat_work_success(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """企业微信：POST JSON markdown，HTTP 200 且 errcode==0 视为成功。"""

    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.INFO, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["wechat_work"], subject=TITLE)

    result = results["wechat_work"]
    assert result.ok is True
    assert result.status == "sent"
    assert result.channel == "wechat_work"

    assert len(http_server.requests) == 1  # type: ignore[attr-defined]
    record = http_server.requests[0]  # type: ignore[attr-defined]
    assert record["path"] == f"/cgi-bin/webhook/send?key={WECHAT_KEY}"
    assert record["headers"]["content-type"].startswith("application/json")
    assert record["json"] == {
        "msgtype": "markdown",
        "markdown": {"content": MESSAGE},
    }
    assert "wechat_work" in caplog.text
    assert "成功" in caplog.text
    assert WECHAT_KEY not in caplog.text


def test_wechat_work_business_error_redacts_key(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HTTP 200 但 errcode!=0 视为失败；detail 与日志不得泄露 webhook key。"""

    def responder(record: dict[str, Any]) -> tuple[int, Any]:
        return 200, {
            "errcode": 93000,
            "errmsg": f"invalid webhook key={WECHAT_KEY}",
        }

    http_server.responder = responder  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["wechat_work"], subject=TITLE)

    result = results["wechat_work"]
    assert result.ok is False
    assert result.status == "failed"
    assert "93000" in result.detail
    assert "invalid webhook" in result.detail
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS
    assert WECHAT_KEY not in result.detail
    assert "***" in result.detail
    assert WECHAT_KEY not in caplog.text
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_wechat_work_http_error_is_failed(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HTTP 500 属于 HTTP 层失败，返回 failed 且不影响进程。"""

    http_server.responder = lambda record: (  # type: ignore[attr-defined]
        500,
        {"errcode": -1, "errmsg": "server error"},
    )
    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["wechat_work"], subject=TITLE)

    result = results["wechat_work"]
    assert result.status == "failed"
    assert "500" in result.detail
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS
    assert WECHAT_KEY not in caplog.text
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_wechat_work_invalid_json_response_is_failed(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """响应不是合法 JSON 时捕获解析异常，返回 failed。"""

    http_server.responder = lambda record: (200, "<html>not json</html>")  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _local_settings(http_server))

    results = notifier.send(MESSAGE, ["wechat_work"], subject=TITLE)

    result = results["wechat_work"]
    assert result.status == "failed"
    assert "JSON" in result.detail
    assert "not json" in result.detail
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS


def test_wechat_work_connection_error_is_failed_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """连接失败时捕获 requests 异常；异常文本里的完整 webhook 必须脱敏。"""

    port = _closed_port()
    webhook = f"http://127.0.0.1:{port}/cgi-bin/webhook/send?key={WECHAT_KEY}"
    settings = config.Settings(wechat_work_webhook=webhook, http_timeout=2.0)
    _use_settings(monkeypatch, settings)

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["wechat_work"], subject=TITLE)

    result = results["wechat_work"]
    assert result.status == "failed"
    assert result.detail
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS
    assert WECHAT_KEY not in result.detail
    assert webhook not in result.detail
    assert WECHAT_KEY not in caplog.text
    assert webhook not in caplog.text


def test_wechat_work_truncates_content_to_4096_bytes_without_breaking_chinese(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内容超过 4096 字节时按 UTF-8 安全截断，中文完整且不超限。"""

    _use_settings(monkeypatch, _local_settings(http_server))
    # "a" 占 1 字节，“汉”占 3 字节；超长时截断到 <=4096 字节。
    long_message = "a" + "汉" * 1500

    results = notifier.send(long_message, ["wechat_work"], subject=TITLE)

    assert results["wechat_work"].ok is True
    record = http_server.requests[0]  # type: ignore[attr-defined]
    content = record["json"]["markdown"]["content"]

    encoded = content.encode("utf-8")
    assert len(encoded) <= 4096
    # 截断后仍能正常解码，且不存在替换字符（说明没有截断半个汉字）。
    assert encoded.decode("utf-8") == content
    assert "\ufffd" not in content
    # 4096 字节刚好容纳 1 个 'a' 与 1365 个“汉”，不会多截也不会截出半个字符。
    assert content == "a" + "汉" * 1365
    assert len(encoded) == 4096

    # 纯中文长文本同样安全：结果仍是合法 UTF-8 且不超限。
    http_server.requests.clear()  # type: ignore[attr-defined]
    chinese_only = "中文" * 1000
    notifier.send(chinese_only, ["wechat_work"], subject=TITLE)
    chinese_content = http_server.requests[0]["json"]["markdown"]["content"]  # type: ignore[attr-defined]
    assert len(chinese_content.encode("utf-8")) <= 4096
    assert "\ufffd" not in chinese_content
    assert chinese_content.encode("utf-8").decode("utf-8") == chinese_content


# ---------------------------------------------------------------------------
# Server酱
# ---------------------------------------------------------------------------


def test_serverchan_success_posts_form_to_send_endpoint(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server酱：POST 到 {api_base}/{key}.send，表单含 title 与 desp，code==0 成功。"""

    _use_settings(monkeypatch, _local_settings(http_server))

    results = notifier.send(MESSAGE, ["serverchan"], subject=TITLE)

    assert results["serverchan"].ok is True
    record = http_server.requests[0]  # type: ignore[attr-defined]
    assert record["path"] == f"/sc/{SERVERCHAN_KEY}.send"
    assert "application/x-www-form-urlencoded" in record["headers"]["content-type"]
    assert _form(record) == {"title": TITLE, "desp": MESSAGE}


def test_serverchan_title_limit_and_subject_inference(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """subject 为空时取 message 第一行；Server酱 title 截断到 32 字符以内。"""

    _use_settings(monkeypatch, _local_settings(http_server))

    # 第一行含多余空白与制表符：主题应清理为单行。
    message = "  第一行标题\t带   空白 \n第二行正文"
    notifier.send(message, ["serverchan"])
    record = http_server.requests[0]  # type: ignore[attr-defined]
    assert _form(record)["title"] == "第一行标题 带 空白"
    assert _form(record)["desp"] == message

    # 超长主题：Server酱 title 最多 32 个字符。
    http_server.requests.clear()  # type: ignore[attr-defined]
    long_subject = "标" * 60
    notifier.send(MESSAGE, ["serverchan"], subject=long_subject)
    title = _form(http_server.requests[0])["title"]  # type: ignore[attr-defined]
    assert len(title) <= 32
    assert title == "标" * 32


def test_serverchan_business_error_redacts_sendkey(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """code!=0 视为失败；响应回显 SendKey 时 detail 与日志必须脱敏。"""

    http_server.responder = lambda record: (  # type: ignore[attr-defined]
        200,
        {"code": 40001, "message": f"invalid sendkey: {SERVERCHAN_KEY}"},
    )
    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["serverchan"], subject=TITLE)

    result = results["serverchan"]
    assert result.status == "failed"
    assert "40001" in result.detail
    assert "invalid sendkey" in result.detail
    assert SERVERCHAN_KEY not in result.detail
    assert "***" in result.detail
    assert SERVERCHAN_KEY not in caplog.text
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS


def test_serverchan_http_error_is_failed(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 非 200 视为失败。"""

    http_server.responder = lambda record: (502, "bad gateway")  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _local_settings(http_server))

    results = notifier.send(MESSAGE, ["serverchan"], subject=TITLE)

    result = results["serverchan"]
    assert result.status == "failed"
    assert "502" in result.detail
    assert SERVERCHAN_KEY not in result.detail


# ---------------------------------------------------------------------------
# PushPlus
# ---------------------------------------------------------------------------


def test_pushplus_success_with_defaults(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PushPlus：POST JSON，code==200 成功；默认模板 markdown，空 topic 不传。"""

    _use_settings(monkeypatch, _local_settings(http_server))

    results = notifier.send(MESSAGE, ["pushplus"], subject=TITLE)

    assert results["pushplus"].ok is True
    record = http_server.requests[0]  # type: ignore[attr-defined]
    assert record["path"] == "/pushplus"
    assert record["headers"]["content-type"].startswith("application/json")
    payload = record["json"]
    assert payload["token"] == PUSHPLUS_TOKEN
    assert payload["title"] == TITLE
    assert payload["content"] == MESSAGE
    assert payload["template"] == "markdown"
    assert "topic" not in payload


def test_pushplus_custom_template_and_topic(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PushPlus：template 取自配置；topic 非空时携带；标题不超过 100 字符。"""

    settings = _local_settings(
        http_server, pushplus_template="html", pushplus_topic="值班群"
    )
    _use_settings(monkeypatch, settings)

    results = notifier.send(MESSAGE, ["pushplus"], subject="题" * 150)

    assert results["pushplus"].ok is True
    payload = http_server.requests[0]["json"]  # type: ignore[attr-defined]
    assert payload["template"] == "html"
    assert payload["topic"] == "值班群"
    assert payload["content"] == MESSAGE
    assert len(payload["title"]) <= 100
    assert payload["title"].startswith("题")


def test_pushplus_business_error_redacts_token(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """code!=200 视为失败；响应回显 token 时 detail 与日志必须脱敏。"""

    http_server.responder = lambda record: (  # type: ignore[attr-defined]
        200,
        {"code": 999, "msg": f"invalid token: {PUSHPLUS_TOKEN}"},
    )
    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["pushplus"], subject=TITLE)

    result = results["pushplus"]
    assert result.status == "failed"
    assert "999" in result.detail
    assert "invalid token" in result.detail
    assert PUSHPLUS_TOKEN not in result.detail
    assert "***" in result.detail
    assert PUSHPLUS_TOKEN not in caplog.text
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS


def test_pushplus_invalid_json_response_is_failed(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """响应不是合法 JSON 时返回 failed 而不是抛异常。"""

    http_server.responder = lambda record: (200, "OK")  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _local_settings(http_server))

    results = notifier.send(MESSAGE, ["pushplus"], subject=TITLE)

    result = results["pushplus"]
    assert result.status == "failed"
    assert "JSON" in result.detail


# ---------------------------------------------------------------------------
# 分发行为：未配置、未知渠道、隔离、去重、默认渠道、超时
# ---------------------------------------------------------------------------


def test_unconfigured_channels_are_skipped(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """四个渠道都未配置时全部 skipped，detail 说明缺什么，且不发起任何请求。"""

    _use_settings(monkeypatch, config.Settings())

    with caplog.at_level(logging.INFO, logger="core.notifier"):
        results = notifier.send(
            MESSAGE, ["email", "wechat_work", "serverchan", "pushplus"], subject=TITLE
        )

    assert list(results) == ["email", "wechat_work", "serverchan", "pushplus"]
    for channel, result in results.items():
        assert result.channel == channel
        assert result.status == "skipped"
        assert result.ok is False
        assert result.detail

    assert "SMTP_HOST" in results["email"].detail
    assert "EMAIL_TO" in results["email"].detail
    assert "WECHAT_WORK_WEBHOOK" in results["wechat_work"].detail
    assert "SERVERCHAN_KEY" in results["serverchan"].detail
    assert "PUSHPLUS_TOKEN" in results["pushplus"].detail
    assert len(http_server.requests) == 0  # type: ignore[attr-defined]
    assert caplog.text.count("已跳过") == 4


def test_email_partially_configured_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """邮件配置不完整（缺收件人）时 skipped，不创建 SMTP 连接。"""

    created: list[Any] = []

    def _unexpected(*args: Any, **kwargs: Any) -> Any:
        created.append((args, kwargs))
        raise AssertionError("配置不完整时不应创建 SMTP 连接")

    monkeypatch.setattr(smtplib, "SMTP_SSL", _unexpected)
    monkeypatch.setattr(smtplib, "SMTP", _unexpected)
    settings = _email_settings(email_to="")
    _use_settings(monkeypatch, settings)

    results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    result = results["email"]
    assert result.status == "skipped"
    assert "EMAIL_TO" in result.detail
    assert created == []


def test_unknown_channel_fails_but_other_channels_continue(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """未知渠道返回 failed 并记录 warning；同批次其他渠道照常发送。"""

    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(
            MESSAGE, ["sms", "wechat_work"], subject=TITLE
        )

    assert list(results) == ["sms", "wechat_work"]
    assert results["sms"].status == "failed"
    assert results["sms"].ok is False
    assert "sms" in results["sms"].detail
    assert "不支持" in results["sms"].detail
    assert "wechat_work" in results["sms"].detail  # 可选值提示
    assert results["wechat_work"].ok is True

    assert len(http_server.requests) == 1  # type: ignore[attr-defined]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert any("sms" in record.getMessage() for record in warnings)


def test_channels_accepts_single_string_and_deduplicates(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """channels 传单个字符串时按一个渠道处理；重复渠道只发送一次。"""

    _use_settings(monkeypatch, _local_settings(http_server))

    single = notifier.send(MESSAGE, "wechat_work", subject=TITLE)
    assert list(single) == ["wechat_work"]
    assert single["wechat_work"].ok is True
    assert len(http_server.requests) == 1  # type: ignore[attr-defined]

    http_server.requests.clear()  # type: ignore[attr-defined]
    deduped = notifier.send(
        MESSAGE, ["wechat_work", "wechat_work", "pushplus", "pushplus"], subject=TITLE
    )
    assert list(deduped) == ["wechat_work", "pushplus"]
    assert len(http_server.requests) == 2  # type: ignore[attr-defined]
    assert all(result.ok for result in deduped.values())


def test_channels_none_uses_configured_channels(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """channels=None 时只向 config.settings.configured_channels() 中的渠道发送。"""

    # 仅配置企业微信与 PushPlus；邮箱与 Server酱未配置，不应出现在结果中。
    settings = _local_settings(
        http_server,
        serverchan_key="",
        email_to="",
        smtp_host="",
        smtp_user="",
        smtp_password="",
    )
    _use_settings(monkeypatch, settings)

    results = notifier.send(MESSAGE, subject=TITLE)

    assert list(results) == ["wechat_work", "pushplus"]
    assert all(result.ok for result in results.values())
    assert len(http_server.requests) == 2  # type: ignore[attr-defined]


def test_channels_empty_list_or_no_configured_channels_sends_nothing(
    http_server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式空列表表示不推送；未配置任何渠道且 channels=None 时同样不发送。"""

    _use_settings(monkeypatch, _local_settings(http_server))
    assert notifier.send(MESSAGE, [], subject=TITLE) == {}
    assert len(http_server.requests) == 0  # type: ignore[attr-defined]

    _use_settings(monkeypatch, config.Settings())
    assert notifier.send(MESSAGE, subject=TITLE) == {}
    assert len(http_server.requests) == 0  # type: ignore[attr-defined]


def test_one_channel_failure_does_not_affect_others(
    http_server: ThreadingHTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """一个渠道失败时，其余渠道仍成功发送，结果按渠道各自记录。"""

    def responder(record: dict[str, Any]) -> tuple[int, Any]:
        if record["path"].startswith("/cgi-bin/webhook/send"):
            return 500, {"errcode": -1, "errmsg": "wechat down"}
        return _default_responder(record)

    http_server.responder = responder  # type: ignore[attr-defined]
    _use_settings(monkeypatch, _local_settings(http_server))

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(
            MESSAGE,
            ["wechat_work", "serverchan", "pushplus"],
            subject=TITLE,
        )

    assert list(results) == ["wechat_work", "serverchan", "pushplus"]
    assert results["wechat_work"].status == "failed"
    assert results["serverchan"].ok is True
    assert results["pushplus"].ok is True
    assert len(http_server.requests) == 3  # type: ignore[attr-defined]
    assert WECHAT_KEY not in caplog.text


def test_http_channels_use_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三个 HTTP 渠道都使用 settings.http_timeout 作为 requests 超时时间。"""

    calls: list[dict[str, Any]] = []

    class _FakeResponse:
        status_code = 200
        text = '{"ok": true}'

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    def fake_post(url: str, timeout: float | None = None, **kwargs: Any) -> Any:
        calls.append({"url": url, "timeout": timeout, "kwargs": kwargs})
        if "json" in kwargs:
            if "token" in kwargs["json"]:
                return _FakeResponse({"code": 200, "msg": "ok"})
            return _FakeResponse({"errcode": 0, "errmsg": "ok"})
        return _FakeResponse({"code": 0, "message": "ok"})

    monkeypatch.setattr(notifier.requests, "post", fake_post)

    settings = config.Settings(
        wechat_work_webhook=f"https://example.invalid/webhook?key={WECHAT_KEY}",
        serverchan_key=SERVERCHAN_KEY,
        serverchan_api_base="https://example.invalid/sc",
        pushplus_token=PUSHPLUS_TOKEN,
        pushplus_api_url="https://example.invalid/send",
        http_timeout=3.5,
    )
    _use_settings(monkeypatch, settings)

    results = notifier.send(
        MESSAGE, ["wechat_work", "serverchan", "pushplus"], subject=TITLE
    )

    assert all(result.ok for result in results.values())
    assert len(calls) == 3
    assert [call["timeout"] for call in calls] == [3.5, 3.5, 3.5]
    assert all(isinstance(call["timeout"], float) for call in calls)
    # 各渠道请求体结构正确。
    wechat_call, serverchan_call, pushplus_call = calls
    assert wechat_call["kwargs"]["json"] == {
        "msgtype": "markdown",
        "markdown": {"content": MESSAGE},
    }
    assert serverchan_call["kwargs"]["data"]["title"] == TITLE
    assert serverchan_call["kwargs"]["data"]["desp"] == MESSAGE
    assert pushplus_call["kwargs"]["json"]["token"] == PUSHPLUS_TOKEN
    assert pushplus_call["kwargs"]["json"]["template"] == "markdown"


def test_send_never_raises_with_incomplete_settings_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使 config.settings 缺少属性或方法，send 也只返回结果、不抛异常。"""

    monkeypatch.setattr(config, "settings", object())

    results = notifier.send(MESSAGE, ["email", "wechat_work"], subject=TITLE)
    assert results["email"].status == "skipped"
    assert results["wechat_work"].status == "skipped"

    # channels=None 且配置对象没有 configured_channels()：返回空结果而不抛异常。
    assert notifier.send(MESSAGE, subject=TITLE) == {}


# ---------------------------------------------------------------------------
# 邮件渠道（假 SMTP）
# ---------------------------------------------------------------------------


class _FakeSMTP:
    """模拟 smtplib.SMTP / SMTP_SSL 的最小替身，记录关键调用。"""

    # 测试可通过 monkeypatch 修改这些类属性来注入故障。
    init_error: Exception | None = None
    login_error: Exception | None = None
    sendmail_error: Exception | None = None
    sendmail_refused: dict[str, tuple[int, bytes]] = {}

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        context: Any = None,
        kind: str = "plain",
    ) -> None:
        if type(self).init_error is not None:
            raise type(self).init_error
        self.kind = kind
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.starttls_calls: list[Any] = []
        self.login_calls: list[tuple[str, str]] = []
        self.sendmail_calls: list[tuple[str, list[str], str]] = []
        self.quit_calls = 0
        self.close_calls = 0

    def starttls(self, context: Any = None) -> None:
        self.starttls_calls.append(context)

    def login(self, user: str, password: str) -> None:
        self.login_calls.append((user, password))
        if type(self).login_error is not None:
            raise type(self).login_error

    def sendmail(
        self, from_addr: str, to_addrs: list[str], msg: str
    ) -> dict[str, tuple[int, bytes]]:
        self.sendmail_calls.append((from_addr, list(to_addrs), msg))
        if type(self).sendmail_error is not None:
            raise type(self).sendmail_error
        return dict(type(self).sendmail_refused)

    def quit(self) -> None:
        self.quit_calls += 1

    def close(self) -> None:
        self.close_calls += 1


def _install_fake_smtp(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[_FakeSMTP], list[_FakeSMTP]]:
    """替换 smtplib.SMTP_SSL 与 smtplib.SMTP，返回 (SSL 实例列表, 普通实例列表)。"""

    ssl_created: list[_FakeSMTP] = []
    plain_created: list[_FakeSMTP] = []

    def make_ssl(
        host: str, port: int, timeout: float | None = None, context: Any = None
    ) -> _FakeSMTP:
        smtp = _FakeSMTP(host, port, timeout=timeout, context=context, kind="ssl")
        ssl_created.append(smtp)
        return smtp

    def make_plain(
        host: str, port: int, timeout: float | None = None, context: Any = None
    ) -> _FakeSMTP:
        smtp = _FakeSMTP(host, port, timeout=timeout, context=context, kind="plain")
        plain_created.append(smtp)
        return smtp

    monkeypatch.setattr(smtplib, "SMTP_SSL", make_ssl)
    monkeypatch.setattr(smtplib, "SMTP", make_plain)
    return ssl_created, plain_created


def _parse_mail(raw: str) -> Any:
    """把 sendmail 的原始报文解析成 EmailMessage，便于断言 MIME 与解码后的头。"""

    return message_from_string(raw, policy=policy.default)


def test_email_ssl_success_builds_mime_and_sends(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """SSL 分支：SMTP_SSL + 登录 + sendmail，MIME 结构、主题编码、收件人均正确。"""

    ssl_created, plain_created = _install_fake_smtp(monkeypatch)
    _use_settings(monkeypatch, _email_settings())

    body = "第一行内容\n第二行 <b>加粗</b> & 特殊字符"
    with caplog.at_level(logging.INFO, logger="core.notifier"):
        results = notifier.send(body, ["email"], subject=TITLE)

    result = results["email"]
    assert result.ok is True
    assert result.status == "sent"

    # SSL 分支：只创建 SMTP_SSL，不创建普通 SMTP，也不调用 starttls。
    assert len(plain_created) == 0
    assert len(ssl_created) == 1
    smtp = ssl_created[0]
    assert smtp.kind == "ssl"
    assert smtp.host == SMTP_HOST
    assert smtp.port == 465
    assert smtp.timeout == 15.0
    assert isinstance(smtp.context, ssl.SSLContext)
    assert smtp.starttls_calls == []

    # 登录使用 SMTP_USER / SMTP_PASSWORD；发件人取 email_from（回退到 smtp_user）。
    assert smtp.login_calls == [(SMTP_USER, EMAIL_PASSWORD)]
    assert len(smtp.sendmail_calls) == 1
    from_addr, to_addrs, raw = smtp.sendmail_calls[0]
    assert from_addr == SMTP_USER
    # 收件人去重（ops 重复出现一次），支持分号与逗号分隔。
    assert to_addrs == ["ops@example.com", "dev@example.com"]
    # 无论成功失败都要退出并关闭连接。
    assert smtp.quit_calls == 1
    assert smtp.close_calls == 1

    # 主题经 Header 编码为 RFC 2047 encoded-word，原始报文只含 ASCII 头。
    assert "=?" in raw and "?utf-8?" in raw
    parsed = _parse_mail(raw)
    assert parsed["Subject"] == f"【网页监控】{TITLE}"
    assert parsed["From"] == SMTP_USER
    assert parsed["To"] == "ops@example.com, dev@example.com"
    assert parsed["Date"]

    # multipart/alternative：纯文本 + HTML 两个 UTF-8 子部分。
    assert parsed.get_content_type() == "multipart/alternative"
    parts = parsed.get_payload()
    assert len(parts) == 2
    plain_part, html_part = parts
    assert plain_part.get_content_type() == "text/plain"
    assert html_part.get_content_type() == "text/html"
    assert plain_part.get_content_charset() == "utf-8"
    assert html_part.get_content_charset() == "utf-8"
    assert plain_part.get_payload(decode=True).decode("utf-8") == body

    html_body = html_part.get_payload(decode=True).decode("utf-8")
    assert "&lt;b&gt;加粗&lt;/b&gt;" in html_body
    assert "&amp;" in html_body
    assert "<b>加粗</b>" not in html_body
    assert "<br>" in html_body

    # 日志不包含密码/授权码。
    assert "email" in caplog.text
    assert EMAIL_PASSWORD not in caplog.text


def test_email_starttls_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 SSL + SMTP_USE_TLS=true：使用 SMTP 并调用 starttls（带默认 SSL 上下文）。"""

    ssl_created, plain_created = _install_fake_smtp(monkeypatch)
    settings = _email_settings(smtp_port=587, smtp_use_ssl=False, smtp_use_tls=True)
    _use_settings(monkeypatch, settings)

    results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    assert results["email"].ok is True
    assert ssl_created == []
    assert len(plain_created) == 1
    smtp = plain_created[0]
    assert smtp.kind == "plain"
    assert smtp.port == 587
    assert smtp.timeout == 15.0
    assert len(smtp.starttls_calls) == 1
    assert isinstance(smtp.starttls_calls[0], ssl.SSLContext)
    assert smtp.login_calls == [(SMTP_USER, EMAIL_PASSWORD)]
    assert len(smtp.sendmail_calls) == 1
    assert smtp.quit_calls == 1
    assert smtp.close_calls == 1


def test_email_plain_without_tls_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 SSL 且 SMTP_USE_TLS=false：使用普通 SMTP，不调用 starttls。"""

    ssl_created, plain_created = _install_fake_smtp(monkeypatch)
    settings = _email_settings(smtp_port=25, smtp_use_ssl=False, smtp_use_tls=False)
    _use_settings(monkeypatch, settings)

    results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    assert results["email"].ok is True
    assert ssl_created == []
    assert len(plain_created) == 1
    smtp = plain_created[0]
    assert smtp.port == 25
    assert smtp.starttls_calls == []
    assert len(smtp.sendmail_calls) == 1


def test_email_display_names_are_encoded_in_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带中文显示名的发件人/收件人：邮件头用 Header 编码，SMTP 信封使用纯地址。"""

    ssl_created, _ = _install_fake_smtp(monkeypatch)
    settings = _email_settings(
        smtp_from="监控助手 <bot@example.com>",
        email_to="张三 <ops@example.com>",
    )
    _use_settings(monkeypatch, settings)

    results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    assert results["email"].ok is True
    smtp = ssl_created[0]
    from_addr, to_addrs, raw = smtp.sendmail_calls[0]
    # SMTP 信封只放纯地址。
    assert from_addr == "bot@example.com"
    assert to_addrs == ["ops@example.com"]

    parsed = _parse_mail(raw)
    assert "监控助手" in parsed["From"]
    assert "bot@example.com" in parsed["From"]
    assert "张三" in parsed["To"]
    assert "ops@example.com" in parsed["To"]
    # 原始报文中中文显示名以 encoded-word 形式出现，而不是裸 UTF-8。
    assert "?utf-8?" in raw


def test_email_subject_inferred_and_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    """subject 为空时取 message 第一行（清理换行并截断到合理长度）。"""

    ssl_created, _ = _install_fake_smtp(monkeypatch)
    _use_settings(monkeypatch, _email_settings())

    long_first_line = "长" * 150
    notifier.send(f"{long_first_line}\n正文内容", ["email"])

    # 主题 = 前缀 + 截断后的首行（80 字符）；总长度可控。
    raw = ssl_created[0].sendmail_calls[0][2]
    subject = _parse_mail(raw)["Subject"]
    assert subject == "【网页监控】" + "长" * 80
    assert len(subject) <= len("【网页监控】") + notifier.MAX_SUBJECT_CHARS


def test_email_sendmail_failure_returns_failed_without_leaking_password(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """sendmail 抛 SMTPException 时返回 failed；quit/close 仍执行，日志不含密码。"""

    ssl_created, _ = _install_fake_smtp(monkeypatch)
    # 故意让异常文本包含密码，验证脱敏逻辑确实生效。
    monkeypatch.setattr(
        _FakeSMTP,
        "sendmail_error",
        smtplib.SMTPException(f"550 mailbox unavailable (auth {EMAIL_PASSWORD})"),
    )
    _use_settings(monkeypatch, _email_settings())

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    result = results["email"]
    assert result.status == "failed"
    assert result.ok is False
    assert "SMTP" in result.detail
    assert "550" in result.detail
    assert EMAIL_PASSWORD not in result.detail
    assert "***" in result.detail
    assert EMAIL_PASSWORD not in caplog.text
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS

    smtp = ssl_created[0]
    assert smtp.quit_calls == 1
    assert smtp.close_calls == 1
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_email_login_failure_returns_failed_without_leaking_password(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """登录认证失败：返回 failed，仍执行 quit/close，detail 与日志均不含密码。"""

    ssl_created, _ = _install_fake_smtp(monkeypatch)
    monkeypatch.setattr(
        _FakeSMTP,
        "login_error",
        smtplib.SMTPAuthenticationError(
            535, f"5.7.8 authentication failed: {EMAIL_PASSWORD}".encode("utf-8")
        ),
    )
    _use_settings(monkeypatch, _email_settings())

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    result = results["email"]
    assert result.status == "failed"
    assert "SMTPAuthenticationError" in result.detail
    assert EMAIL_PASSWORD not in result.detail
    assert EMAIL_PASSWORD not in caplog.text
    assert "***" in result.detail

    smtp = ssl_created[0]
    assert smtp.sendmail_calls == []
    assert smtp.quit_calls == 1
    assert smtp.close_calls == 1


def test_email_connection_failure_returns_failed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """SMTP 连接失败（OSError）时返回 failed，不抛异常也不泄露密码。"""

    _install_fake_smtp(monkeypatch)
    monkeypatch.setattr(_FakeSMTP, "init_error", OSError("connection refused"))
    _use_settings(monkeypatch, _email_settings())

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    result = results["email"]
    assert result.status == "failed"
    assert "OSError" in result.detail
    assert "connection refused" in result.detail
    assert EMAIL_PASSWORD not in result.detail
    assert EMAIL_PASSWORD not in caplog.text
    assert len(result.detail) <= notifier.MAX_DETAIL_CHARS


def test_email_partial_refused_recipients_is_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sendmail 返回部分被拒收件人时视为失败，并说明被拒地址。"""

    ssl_created, _ = _install_fake_smtp(monkeypatch)
    monkeypatch.setattr(
        _FakeSMTP,
        "sendmail_refused",
        {"dev@example.com": (550, b"no such user")},
    )
    _use_settings(monkeypatch, _email_settings())

    results = notifier.send(MESSAGE, ["email"], subject=TITLE)

    result = results["email"]
    assert result.status == "failed"
    assert "dev@example.com" in result.detail
    assert "拒绝" in result.detail
    smtp = ssl_created[0]
    assert smtp.quit_calls == 1
    assert smtp.close_calls == 1
