"""独立验收端到端测试（verifier 编写）。

与现有单元/集成测试互相独立，目标是按需求逐条验收真实流水线，而不是复刻实现细节：

1. 全部离线：页面、OpenAI 兼容接口、三个 HTTP 推送渠道均由本地 ``MockWebServer`` 提供；
   邮件渠道通过 monkeypatch ``smtplib.SMTP_SSL`` 捕获真实构造出的 MIME 邮件；
2. 全部隔离：数据库、``monitors.yaml``、日志与 ``.env`` 路径均指向 ``tmp_path``；
   本文件不访问真实外网、不修改项目 ``data/monitor.db`` / ``monitors.yaml`` / ``logs/``；
3. 走真实模块：招聘页与新闻页的完整链路使用真实 ``fetcher -> parser -> storage ->
   summarizer -> notifier -> scheduler``，不 mock 这些业务模块；仅把外部服务替换为
   本地等价实现；
4. 独立校验：内容哈希按需求描述用 ``hashlib.sha256(title + "\\n" + content)`` 独立重算，
   降级摘要按“标题 + 正文前 200 字 + 原文链接”独立重算，避免只信实现自己的结果。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import smtplib
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email import message_from_string
from email.header import decode_header, make_header
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler
from streamlit.testing.v1 import AppTest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config  # noqa: E402
import main as main_module  # noqa: E402
from config import ConfigError, MonitorTarget, Settings  # noqa: E402
from core import parser, scheduler, storage  # noqa: E402
from tests.mock_services import (  # noqa: E402
    MockResponse,
    MockWebServer,
    chat_completion,
    find_free_port,
    json_response,
    text_response,
)

# ---------------------------------------------------------------------------
# 常量与测试数据
# ---------------------------------------------------------------------------

APP_PATH = PROJECT_ROOT / "app.py"
APP_TITLE = "网页监控 + AI 摘要推送"

# 真实运行产生的交付物：本测试文件必须保证它们不被改动。
_PROJECT_DB = PROJECT_ROOT / "data" / "monitor.db"
_PROJECT_MONITORS = PROJECT_ROOT / "monitors.yaml"
_PROJECT_LOG = PROJECT_ROOT / "logs" / "monitor.log"

RECRUIT_TITLE = "2026 秋季校园招聘：Python 后端工程师"
RECRUIT_BULLETS: tuple[str, ...] = (
    "岗位职责：负责监控平台与数据抓取服务的开发与维护。",
    "任职要求：熟悉 Python、SQLite 与网络请求，具备良好的工程习惯。",
    "工作地点：上海；薪资范围：20k-35k。",
)
NEWS_TAG_TITLE = "今日要闻 - 城市新闻网"
NEWS_ARTICLES: tuple[tuple[str, str], ...] = (
    ("地铁新线路开通", "今日上午，城市地铁 7 号线正式开通运营，全长 28 公里。"),
    ("本地气温创新低", "受冷空气影响，明日最低气温将降至 2 摄氏度。"),
)
NEWS_EXTRA: tuple[str, str] = (
    "新增：夜间公交延长运营",
    "自本周五起，3 条夜间公交线路延长运营至 23:30。",
)

# 配置中使用的“假密钥”，用于验证日志、数据库、CLI 输出不会泄露它们。
LLM_KEY = "sk-verifier-llm-key"
SMTP_PASSWORD = "smtp-verifier-password"
SERVERCHAN_KEY = "SCTverifierkey"
PUSHPLUS_TOKEN = "pushplus-verifier-token"
WECHAT_KEY = "wechat-secret-key"
SECRETS: tuple[str, ...] = (
    LLM_KEY,
    SMTP_PASSWORD,
    SERVERCHAN_KEY,
    PUSHPLUS_TOKEN,
    WECHAT_KEY,
)

STATUS_UPDATED = scheduler.STATUS_UPDATED
STATUS_DUPLICATE = scheduler.STATUS_DUPLICATE
STATUS_SKIPPED = scheduler.STATUS_SKIPPED
STATUS_FAILED = scheduler.STATUS_FAILED


# ---------------------------------------------------------------------------
# 交付物保护：整个测试模块运行前后，项目真实 DB / YAML / 日志必须字节不变
# ---------------------------------------------------------------------------


def _fingerprint(path: Path) -> tuple[int, int, str] | None:
    """返回 (大小, mtime_ns, sha256)；文件不存在时返回 None。"""

    if not path.exists():
        return None
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())


@pytest.fixture(scope="module", autouse=True)
def _project_artifacts_untouched() -> Any:
    """验收测试自身不得污染交付数据：运行前后指纹必须一致。"""

    guarded = [_PROJECT_DB, _PROJECT_MONITORS, _PROJECT_LOG]
    before = {str(path): _fingerprint(path) for path in guarded}
    yield
    after = {str(path): _fingerprint(path) for path in guarded}
    changed = [name for name in before if before[name] != after[name]]
    assert not changed, (
        "独立验收测试不应修改项目交付数据，但以下文件发生了变化："
        f"{changed}。请检查测试是否遗漏了路径隔离。"
    )


# ---------------------------------------------------------------------------
# 夹具与通用辅助
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_server() -> Any:
    """每个测试独享一个本地 Mock HTTP 服务，随机空闲端口。"""

    with MockWebServer() as server:
        yield server


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把数据库、YAML、.env 与日志全部隔离到 tmp_path，并清空外部环境干扰。"""

    data_dir = tmp_path / "data"
    monkeypatch.setattr(config, "DB_PATH", data_dir / "monitor.db")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "MONITORS_FILE", tmp_path / "monitors.yaml")
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(config, "LOG_FILE", tmp_path / "logs" / "monitor.log")
    monkeypatch.setattr(config, "settings", Settings.from_env({}))
    return tmp_path


class FakeSMTP:
    """记录 SMTP 调用的假客户端；接口覆盖 notifier 实际用到的全部方法。"""

    instances: list["FakeSMTP"] = []

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        context: Any = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.login_args: tuple[str, str] | None = None
        self.sent: list[tuple[str, list[str], str]] = []
        self.quit_called = False
        self.closed = False
        FakeSMTP.instances.append(self)

    def login(self, user: str, password: str) -> None:
        self.login_args = (user, password)

    def sendmail(
        self, sender: str, recipients: list[str], message: str
    ) -> dict[str, Any]:
        self.sent.append((sender, list(recipients), message))
        return {}

    def quit(self) -> None:
        self.quit_called = True

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    """用假 SMTP_SSL 替换标准库实现，捕获邮件发送全过程。"""

    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    yield FakeSMTP
    FakeSMTP.instances.clear()


def make_settings(server: MockWebServer, **overrides: str) -> Settings:
    """构造验收配置：大模型与四个推送渠道全部指向本地 Mock/假实现。"""

    env: dict[str, str] = {
        "LLM_BASE_URL": server.url("/v1"),
        "LLM_API_KEY": LLM_KEY,
        "LLM_MODEL": "verifier-model",
        "LLM_TIMEOUT": "5",
        "LLM_MAX_RETRIES": "1",
        "LLM_RETRY_BASE_SECONDS": "0",
        "LLM_TEMPERATURE": "0.2",
        "LLM_MAX_TOKENS": "512",
        "LLM_MAX_CONTENT_CHARS": "4000",
        "HTTP_TIMEOUT": "5",
        "HTTP_MAX_RETRIES": "1",
        "HTTP_BACKOFF_SECONDS": "0",
        "HTTP_BACKOFF_MAX_SECONDS": "0",
        "SMTP_HOST": "smtp.example.test",
        "SMTP_PORT": "465",
        "SMTP_USER": "sender@example.test",
        "SMTP_PASSWORD": SMTP_PASSWORD,
        "EMAIL_TO": "a@example.test, b@example.test",
        "SMTP_USE_SSL": "true",
        "SMTP_USE_TLS": "false",
        "EMAIL_SUBJECT_PREFIX": "【网页监控】",
        "WECHAT_WORK_WEBHOOK": server.url(f"/wechat?key={WECHAT_KEY}"),
        "SERVERCHAN_KEY": SERVERCHAN_KEY,
        "SERVERCHAN_API_BASE": server.base_url,
        "PUSHPLUS_TOKEN": PUSHPLUS_TOKEN,
        "PUSHPLUS_API_URL": server.url("/pushplus"),
        "PUSHPLUS_TEMPLATE": "markdown",
        "TIMEZONE": "UTC",
        "LOG_FILE": "",
    }
    env.update(overrides)
    return Settings.from_env(env)


def recruit_page(bullets: tuple[str, ...] = RECRUIT_BULLETS) -> str:
    """招聘类页面：带导航/页脚噪声，标题与正文分别用 CSS 选择器定位。"""

    paragraphs = "".join(f"<p>{text}</p>" for text in bullets)
    return (
        "<html><head><meta charset='utf-8'>"
        "<title>2026 秋季校园招聘 - 星辰科技</title></head><body>"
        "<header><nav>首页 关于我们 加入我们</nav></header>"
        f"<main><h1 class='job-title'>{RECRUIT_TITLE}</h1>"
        f"<section class='job-detail'>{paragraphs}</section></main>"
        "<footer>版权所有 © 星辰科技</footer>"
        "</body></html>"
    )


def news_page(articles: tuple[tuple[str, str], ...] = NEWS_ARTICLES) -> str:
    """新闻类页面：标题取 <title>，正文取 .news-list 下的多篇文章。"""

    items = "".join(
        f"<article><h2>{headline}</h2><p>{body}</p></article>"
        for headline, body in articles
    )
    return (
        "<html><head><meta charset='utf-8'>"
        f"<title>{NEWS_TAG_TITLE}</title></head><body>"
        f"<div class='news-list'>{items}</div>"
        "</body></html>"
    )


def recruit_expected(
    bullets: tuple[str, ...] = RECRUIT_BULLETS,
) -> tuple[str, str]:
    """独立给出招聘页应按需求解析出的 (标题, 正文)。"""

    return RECRUIT_TITLE, "\n".join(bullets)


def news_expected(
    articles: tuple[tuple[str, str], ...] = NEWS_ARTICLES,
) -> tuple[str, str]:
    """独立给出新闻页应按需求解析出的 (标题, 正文)。"""

    content = "\n".join(f"{headline}\n{body}" for headline, body in articles)
    return NEWS_TAG_TITLE, content


def collapse(text: str) -> str:
    """把连续空白压缩为单个空格，用于独立推导降级摘要正文。"""

    return " ".join(text.split())


def sha256_of(title: str, content: str) -> str:
    """按约定独立计算 SHA-256 去重键。

    去重键由 ``(url, content_hash)`` 组成，URL 不参与哈希；哈希基于“标题 + 换行 +
    正文”。实现约定先分别把标题与正文中的连续空白（含换行、缩进、多余空格）折叠为
    单个空格再拼接，因此仅排版空白变化不会误判为内容更新——这里按该约定独立重算，
    不调用被测的 ``storage.compute_content_hash``。
    """

    normalized = f"{collapse(title)}\n{collapse(content)}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def expected_fallback(title: str, content: str, url: str) -> str:
    """独立推导降级摘要的完整文本（标题 + 正文前 200 字 + 原文链接）。"""

    excerpt = collapse(content)[:200] or "（正文为空）"
    return f"标题：{title}\n摘要（自动降级）：{excerpt}\n原文链接：{url}"


def recruit_summary(url: str, bullets: tuple[str, ...] = RECRUIT_BULLETS) -> str:
    """模拟大模型返回的招聘摘要（含标题与原文链接，故后处理不会再改动）。"""

    return (
        f"{RECRUIT_TITLE}\n"
        f"- 要点一：{bullets[0]}\n"
        f"- 要点二：{bullets[-1]}\n"
        f"原文链接：{url}"
    )


def news_summary(
    url: str, articles: tuple[tuple[str, str], ...] = NEWS_ARTICLES
) -> str:
    """模拟大模型返回的新闻摘要（取首篇与末篇标题，内容变化后摘要随之变化）。"""

    return (
        f"{NEWS_TAG_TITLE}\n"
        f"- 要点一：{articles[0][0]}\n"
        f"- 要点二：{articles[-1][0]}\n"
        f"原文链接：{url}"
    )


def build_llm_handler(
    server: MockWebServer,
    state: dict[str, Any],
    captured: list[dict[str, Any]] | None = None,
) -> Callable[[Any], MockResponse]:
    """构造 OpenAI 兼容的 /v1/chat/completions 处理器，并记录请求体。"""

    def handler(record: Any) -> MockResponse:
        payload = record.json()
        if captured is not None:
            captured.append(payload)
        prompt = payload["messages"][0]["content"]
        if server.url("/jobs") in prompt:
            return json_response(
                chat_completion(recruit_summary(server.url("/jobs"), state["recruit_bullets"]))
            )
        if server.url("/news") in prompt:
            return json_response(
                chat_completion(news_summary(server.url("/news"), state["news_articles"]))
            )
        return json_response(
            chat_completion("未匹配到目标的摘要\n原文链接：http://unknown.test/")
        )

    return handler


def install_success_routes(
    server: MockWebServer,
    state: dict[str, Any],
    *,
    captured: list[dict[str, Any]] | None = None,
    llm: Callable[[Any], MockResponse] | None = None,
    wechat: Callable[[Any], MockResponse] | None = None,
) -> None:
    """注册页面、大模型与三个 HTTP 推送渠道的本地路由（默认全部成功）。"""

    server.add_route(
        "/jobs", lambda record: text_response(recruit_page(state["recruit_bullets"]))
    )
    server.add_route(
        "/news", lambda record: text_response(news_page(state["news_articles"]))
    )
    server.add_route(
        "/v1/chat/completions", llm or build_llm_handler(server, state, captured)
    )
    server.add_route(
        "/wechat",
        wechat or (lambda record: json_response({"errcode": 0, "errmsg": "ok"})),
    )
    server.add_route(
        f"/{SERVERCHAN_KEY}.send",
        lambda record: json_response({"code": 0, "message": "ok"}),
    )
    server.add_route(
        "/pushplus",
        lambda record: json_response({"code": 200, "msg": "ok"}),
    )


def assert_prompt(payload: dict[str, Any], title: str, content: str, url: str) -> None:
    """校验送给大模型的请求体：模型、提示词模板、标题/正文/链接均正确。"""

    assert payload["model"] == "verifier-model"
    assert payload["messages"][0]["role"] == "user"
    prompt = payload["messages"][0]["content"]
    assert "你是一名信息摘要助手" in prompt
    assert "总字数控制在 150 字以内" in prompt
    assert "网页标题：" + title in prompt
    assert "网页内容：" in prompt
    assert content in prompt
    assert "原文链接：" + url in prompt


def assert_notification(
    text: str, target_name: str, title: str, summary: str, url: str
) -> None:
    """校验推送正文含目标、标题、摘要与唯一一次原文链接。"""

    assert f"监控目标：{target_name}" in text
    assert f"标题：{title}" in text
    assert summary in text
    assert f"原文链接：{url}" in text
    assert text.count(url) == 1, "原文链接不应重复出现"


def assert_wechat_payload(
    record: Any, target_name: str, title: str, summary: str, url: str
) -> None:
    """校验企业微信群机器人请求：markdown 类型、4096 字节上限与正文内容。"""

    payload = record.json()
    assert payload["msgtype"] == "markdown"
    content = payload["markdown"]["content"]
    assert len(content.encode("utf-8")) <= 4096
    assert_notification(content, target_name, title, summary, url)


def assert_email_message(
    smtp: FakeSMTP,
    target_name: str,
    title: str,
    summary: str,
    url: str,
) -> None:
    """校验假 SMTP 捕获到的真实 MIME 邮件：登录、信封、主题、纯文本与 HTML 正文。"""

    assert smtp.host == "smtp.example.test"
    assert smtp.port == 465
    assert smtp.context is not None, "SSL 直连应传入 ssl.SSLContext"
    assert smtp.login_args == ("sender@example.test", SMTP_PASSWORD)
    assert len(smtp.sent) == 1
    sender, recipients, raw = smtp.sent[0]
    assert sender == "sender@example.test"
    assert recipients == ["a@example.test", "b@example.test"]
    assert smtp.quit_called is True and smtp.closed is True

    message = message_from_string(raw)
    assert message.get_content_type() == "multipart/alternative"
    assert message["From"] == "sender@example.test"
    assert message["To"] == "a@example.test, b@example.test"
    subject = str(make_header(decode_header(str(message["Subject"]))))
    assert subject == "【网页监控】" + title

    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in message.walk():
        content_type = part.get_content_type()
        if content_type == "text/plain":
            plain_parts.append(part.get_payload(decode=True).decode("utf-8"))
        elif content_type == "text/html":
            html_parts.append(part.get_payload(decode=True).decode("utf-8"))
    assert len(plain_parts) == 1 and len(html_parts) == 1
    assert_notification(plain_parts[0], target_name, title, summary, url)
    assert html_lib.escape(target_name) in html_parts[0]
    assert html_lib.escape(title) in html_parts[0]
    assert url in html_parts[0]


# ---------------------------------------------------------------------------
# 一、招聘/新闻真实流水线：抓取 -> 解析 -> 去重 -> 摘要 -> 入库 -> 推送
# ---------------------------------------------------------------------------


def test_full_chain_recruit_and_news_pages_dedup_and_change(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    fake_smtp: type[FakeSMTP],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """真实模块全链路：首次两页面入库并四渠道推送；重复内容不摘要不推送；内容变化产生新记录。"""

    caplog.set_level(logging.INFO)
    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    captured: list[dict[str, Any]] = []
    install_success_routes(mock_server, state, captured=captured)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))

    recruit_url, news_url = mock_server.url("/jobs"), mock_server.url("/news")
    recruit_target = MonitorTarget(
        name="星辰科技招聘",
        url=recruit_url,
        title_selector="h1.job-title",
        content_selector=".job-detail",
        interval_minutes=15,
        enabled=True,
        notify=None,  # 跟随全局配置：四个渠道全部启用
    )
    news_target = MonitorTarget(
        name="城市新闻网",
        url=news_url,
        title_selector="title",
        content_selector=".news-list",
        interval_minutes=5,
        enabled=True,
        notify=["wechat_work", "pushplus"],  # 按目标选择渠道
    )

    # ---------- 第一轮：抓取 -> 解析 -> 摘要 -> 入库 -> 推送 ----------
    first_results = scheduler.run_all_once([recruit_target, news_target])
    assert [result.target_name for result in first_results] == [
        "星辰科技招聘",
        "城市新闻网",
    ]
    recruit_result, news_result = first_results
    recruit_title, recruit_content = recruit_expected()
    news_title, news_content = news_expected()
    recruit_hash = sha256_of(recruit_title, recruit_content)
    news_hash = sha256_of(news_title, news_content)

    assert recruit_result.status == STATUS_UPDATED
    assert news_result.status == STATUS_UPDATED
    assert recruit_result.ok is True and news_result.ok is True
    assert recruit_result.record_id == 1 and news_result.record_id == 2
    assert recruit_result.title == recruit_title
    assert news_result.title == news_title
    assert recruit_result.content_hash == recruit_hash
    assert news_result.content_hash == news_hash
    assert recruit_result.summary == recruit_summary(recruit_url)
    assert news_result.summary == news_summary(news_url)
    assert set(recruit_result.notify) == {
        "email",
        "wechat_work",
        "serverchan",
        "pushplus",
    }
    assert all(item.status == "sent" for item in recruit_result.notify.values())
    assert set(news_result.notify) == {"wechat_work", "pushplus"}
    assert all(item.status == "sent" for item in news_result.notify.values())
    assert recruit_result.duration_ms >= 0 and news_result.duration_ms >= 0

    # 数据库：两条记录，字段、独立哈希、带时区时间戳均正确。
    records = storage.list_records()
    assert len(records) == 2
    assert [record["id"] for record in records] == [2, 1]
    by_url = {record["url"]: record for record in records}
    assert set(by_url) == {recruit_url, news_url}
    assert by_url[recruit_url]["content_hash"] == recruit_hash
    assert by_url[recruit_url]["title"] == recruit_title
    assert by_url[recruit_url]["summary"] == recruit_result.summary
    assert by_url[recruit_url]["target_name"] == "星辰科技招聘"
    assert by_url[news_url]["content_hash"] == news_hash
    assert by_url[news_url]["summary"] == news_result.summary
    for record in records:
        created = datetime.fromisoformat(record["created_at"])
        assert created.tzinfo is not None, "created_at 应带本地时区偏移"
    assert storage.is_seen(recruit_url, recruit_hash) is True
    assert storage.is_seen(recruit_url, news_hash) is False

    # 页面与大模型请求：两个页面各抓一次；模型请求体含模板、标题、正文与链接。
    assert len(mock_server.requests_for("/jobs")) == 1
    assert len(mock_server.requests_for("/news")) == 1
    assert len(captured) == 2
    assert_prompt(captured[0], recruit_title, recruit_content, recruit_url)
    assert_prompt(captured[1], news_title, news_content, news_url)
    # 选择器之外的导航/页脚噪声不得进入提示词。
    recruit_prompt = captured[0]["messages"][0]["content"]
    assert "首页 关于我们 加入我们" not in recruit_prompt
    assert "版权所有" not in recruit_prompt

    # 邮件：仅招聘目标（notify=None）发送 1 封；检查真实 MIME 结构与内容。
    assert len(fake_smtp.instances) == 1
    assert_email_message(
        fake_smtp.instances[0],
        "星辰科技招聘",
        recruit_title,
        recruit_result.summary,
        recruit_url,
    )

    # 企业微信：两个目标各 1 次，payload 为 markdown 且内容正确。
    wechat_records = mock_server.requests_for("/wechat")
    assert len(wechat_records) == 2
    assert_wechat_payload(
        wechat_records[0],
        "星辰科技招聘",
        recruit_title,
        recruit_result.summary,
        recruit_url,
    )
    assert_wechat_payload(
        wechat_records[1],
        "城市新闻网",
        news_title,
        news_result.summary,
        news_url,
    )
    # webhook 中的 key 只应出现在请求 URL，不应出现在推送正文里。
    assert WECHAT_KEY not in wechat_records[0].json()["markdown"]["content"]

    # Server酱：仅招聘目标 1 次；表单 title/desp 正确（Server酱/PushPlus 的 title 直接取
    # 传入的 subject，即页面标题；只有邮件主题额外加 EMAIL_SUBJECT_PREFIX）。
    serverchan_records = mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")
    assert len(serverchan_records) == 1
    form = parse_qs(serverchan_records[0].text)
    assert form["title"] == [recruit_title]
    assert_notification(
        form["desp"][0],
        "星辰科技招聘",
        recruit_title,
        recruit_result.summary,
        recruit_url,
    )

    # PushPlus：两个目标各 1 次；token/title/content/template 正确，topic 为空时不传。
    pushplus_records = mock_server.requests_for("/pushplus")
    assert len(pushplus_records) == 2
    for record, target_name, title, summary, url in (
        (
            pushplus_records[0],
            "星辰科技招聘",
            recruit_title,
            recruit_result.summary,
            recruit_url,
        ),
        (
            pushplus_records[1],
            "城市新闻网",
            news_title,
            news_result.summary,
            news_url,
        ),
    ):
        payload = record.json()
        assert payload["token"] == PUSHPLUS_TOKEN
        assert payload["title"] == title[:100]
        assert payload["template"] == "markdown"
        assert "topic" not in payload
        assert_notification(payload["content"], target_name, title, summary, url)

    # ---------- 第二轮：重复内容只抓取解析、不摘要、不入库、不推送 ----------
    second_results = scheduler.run_all_once([recruit_target, news_target])
    assert [result.status for result in second_results] == [
        STATUS_DUPLICATE,
        STATUS_DUPLICATE,
    ]
    for result in second_results:
        assert result.record_id is None
        assert result.ok is True
        assert result.notify == {}
        assert "哈希" in result.detail and "未重复推送" in result.detail
    assert second_results[0].content_hash == recruit_hash
    assert second_results[1].content_hash == news_hash
    # 去重前仍会抓取页面用于计算哈希，因此页面请求 +1；模型与推送请求不变。
    assert len(mock_server.requests_for("/jobs")) == 2
    assert len(mock_server.requests_for("/news")) == 2
    assert len(mock_server.requests_for("/v1/chat/completions")) == 2
    assert len(mock_server.requests_for("/wechat")) == 2
    assert len(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 2
    assert len(fake_smtp.instances) == 1
    assert storage.count_records() == 2

    # ---------- 第三轮：新闻内容变化 -> 仅新闻产生新记录、新摘要与新推送 ----------
    state["news_articles"] = NEWS_ARTICLES + (NEWS_EXTRA,)
    third_results = scheduler.run_all_once([recruit_target, news_target])
    assert [result.status for result in third_results] == [
        STATUS_DUPLICATE,
        STATUS_UPDATED,
    ]
    changed_recruit, changed_news = third_results
    changed_title, changed_content = news_expected(state["news_articles"])
    changed_hash = sha256_of(changed_title, changed_content)
    assert changed_recruit.record_id is None
    assert changed_news.record_id == 3
    assert changed_news.content_hash == changed_hash
    assert changed_hash != news_hash
    assert changed_news.title == changed_title
    assert changed_news.summary == news_summary(news_url, state["news_articles"])
    assert NEWS_EXTRA[0] in changed_news.summary
    assert [item.status for item in changed_news.notify.values()] == ["sent", "sent"]
    assert len(captured) == 3
    assert_prompt(captured[2], changed_title, changed_content, news_url)
    assert NEWS_EXTRA[1] in captured[2]["messages"][0]["content"]

    # 新增一条新闻记录；旧哈希仍在库中，新哈希不同；其他渠道不再重复发送。
    assert storage.count_records() == 3
    news_records = [record for record in storage.list_records() if record["url"] == news_url]
    assert len(news_records) == 2
    assert {record["content_hash"] for record in news_records} == {
        news_hash,
        changed_hash,
    }
    assert len(mock_server.requests_for("/jobs")) == 3
    assert len(mock_server.requests_for("/news")) == 3
    assert len(mock_server.requests_for("/v1/chat/completions")) == 3
    assert len(mock_server.requests_for("/wechat")) == 3
    assert len(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 3
    assert len(fake_smtp.instances) == 1

    # 日志完整性：抓取、解析、摘要、入库、推送、去重各环节均有记录。
    log_text = caplog.text
    for fragment in (
        "开始抓取目标「星辰科技招聘」",
        "抓取成功，HTML 长度",
        "解析完成：标题=",
        "AI 摘要生成成功",
        "新记录已入库，id=",
        "推送完成：成功=",
        "内容未变化（hash=",
        "跳过摘要与推送",
    ):
        assert fragment in log_text, f"日志缺少环节记录：{fragment}"

    # 密钥脱敏：日志与数据库均不得出现任何假密钥。
    for secret in SECRETS:
        assert secret not in log_text, f"日志泄露了密钥：{secret}"
        for record in storage.list_records():
            assert secret not in "".join(str(value) for value in record.values())


# ---------------------------------------------------------------------------
# 二、四渠道与失败隔离
# ---------------------------------------------------------------------------


def test_channel_failure_is_isolated_and_secret_is_redacted(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    fake_smtp: type[FakeSMTP],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """四个渠道全通后，让企业微信/PushPlus 失败：其余渠道照常发送、记录保留、日志脱敏。"""

    caplog.set_level(logging.INFO)
    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    install_success_routes(mock_server, state)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = MonitorTarget(
        name="四渠道目标",
        url=mock_server.url("/jobs"),
        title_selector="h1.job-title",
        content_selector=".job-detail",
        interval_minutes=15,
        enabled=True,
        notify=None,
    )
    url = mock_server.url("/jobs")

    # 第一轮：四个渠道全部成功。
    first = scheduler.run_once(target)
    assert first.status == STATUS_UPDATED
    assert first.record_id == 1
    assert {name: item.status for name, item in first.notify.items()} == {
        "email": "sent",
        "wechat_work": "sent",
        "serverchan": "sent",
        "pushplus": "sent",
    }
    assert storage.count_records() == 1

    # 第二轮：内容变化；企业微信返回带 key 的错误、PushPlus 返回 HTTP 500。
    state["recruit_bullets"] = RECRUIT_BULLETS + (
        "新增岗位：数据平台运维工程师，欢迎投递。",
    )
    mock_server.add_route(
        "/wechat",
        lambda record: json_response(
            {"errcode": 93000, "errmsg": f"invalid webhook key {WECHAT_KEY}"}
        ),
    )
    mock_server.add_route(
        "/pushplus",
        lambda record: json_response(
            {"error": "upstream unavailable"}, status=500
        ),
    )
    second = scheduler.run_once(target)
    title, content = recruit_expected(state["recruit_bullets"])
    second_hash = sha256_of(title, content)

    # 记录仍然保存；失败渠道不影响邮件与 Server酱。
    assert second.status == STATUS_UPDATED
    assert second.record_id == 2
    assert second.content_hash == second_hash
    assert second.summary == recruit_summary(url, state["recruit_bullets"])
    assert storage.count_records() == 2
    assert storage.is_seen(url, second_hash) is True
    statuses = {name: item.status for name, item in second.notify.items()}
    assert statuses == {
        "email": "sent",
        "wechat_work": "failed",
        "serverchan": "sent",
        "pushplus": "failed",
    }
    assert "没有渠道推送成功" not in second.detail
    assert "新内容已入库" in second.detail

    # 失败说明应脱敏：企业微信错误里回显的 key 被替换为 ***。
    wechat_detail = second.notify["wechat_work"].detail
    assert "93000" in wechat_detail
    assert WECHAT_KEY not in wechat_detail
    assert "***" in wechat_detail
    assert "500" in second.notify["pushplus"].detail

    # 四个渠道在第二轮都被尝试了恰好一次（第一轮各 1 次，共 2 次）。
    assert len(mock_server.requests_for("/wechat")) == 2
    assert len(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")) == 2
    assert len(mock_server.requests_for("/pushplus")) == 2
    assert len(fake_smtp.instances) == 2
    assert len(mock_server.requests_for("/v1/chat/completions")) == 2
    # 第二轮请求体确实包含新增内容。
    second_prompt = mock_server.requests_for("/v1/chat/completions")[1].json()[
        "messages"
    ][0]["content"]
    assert "新增岗位：数据平台运维工程师" in second_prompt
    # 成功渠道的正文包含新摘要。
    assert_notification(
        parse_qs(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")[1].text)["desp"][0],
        "四渠道目标",
        title,
        second.summary,
        url,
    )

    # 日志、数据库不得泄露任何假密钥。
    for secret in SECRETS:
        assert secret not in caplog.text, f"日志泄露了密钥：{secret}"
        for record in storage.list_records():
            assert secret not in "".join(str(value) for value in record.values())


# ---------------------------------------------------------------------------
# 三、大模型故障：500 重试、连接失败、401 不重试
# ---------------------------------------------------------------------------


def _install_degraded_routes(
    server: MockWebServer,
    *,
    llm: Callable[[Any], MockResponse],
    state: dict[str, Any] | None = None,
) -> None:
    """页面与推送成功、大模型按指定方式失败的路由。"""

    current = state or {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    server.add_route(
        "/jobs", lambda record: text_response(recruit_page(current["recruit_bullets"]))
    )
    server.add_route("/v1/chat/completions", llm)
    server.add_route("/wechat", lambda record: json_response({"errcode": 0, "errmsg": "ok"}))
    server.add_route(
        "/pushplus", lambda record: json_response({"code": 200, "msg": "ok"})
    )


def _degraded_target(server: MockWebServer) -> MonitorTarget:
    return MonitorTarget(
        name="降级摘要目标",
        url=server.url("/jobs"),
        title_selector="h1.job-title",
        content_selector=".job-detail",
        interval_minutes=10,
        enabled=True,
        notify=["wechat_work", "pushplus"],
    )


def _assert_degraded_result(
    result: Any,
    server: MockWebServer,
    *,
    llm_requests: int,
) -> None:
    """断言降级摘要文本正确、入库与推送继续完成。"""

    title, content = recruit_expected()
    url = server.url("/jobs")
    expected = expected_fallback(title, content, url)
    assert result.status == STATUS_UPDATED
    assert result.title == title
    assert result.summary == expected
    assert "摘要（自动降级）" in result.summary
    assert "原文链接：" + url in result.summary
    # 降级摘要中的正文不超过 200 字。
    excerpt = result.summary.split("摘要（自动降级）：", 1)[1].split("\n", 1)[0]
    assert excerpt == collapse(content)[:200]
    assert len(excerpt) <= 200
    assert result.notify["wechat_work"].status == "sent"
    assert result.notify["pushplus"].status == "sent"
    records = storage.list_records()
    assert len(records) == 1
    assert records[0]["summary"] == expected
    assert records[0]["content_hash"] == sha256_of(title, content)
    assert len(server.requests_for("/wechat")) == 1
    assert len(server.requests_for("/pushplus")) == 1
    if llm_requests:
        assert len(server.requests_for("/v1/chat/completions")) == llm_requests


def test_llm_500_retries_then_degrades_and_still_pushes(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """大模型持续 500：按配置重试（1 次首次 + 2 次重试），随后降级摘要并继续推送。"""

    caplog.set_level(logging.INFO)
    _install_degraded_routes(
        mock_server,
        llm=lambda record: json_response(
            {"error": {"message": "mock upstream internal error"}}, status=500
        ),
    )
    monkeypatch.setattr(
        config,
        "settings",
        make_settings(
            mock_server,
            LLM_MAX_RETRIES="2",
            LLM_RETRY_BASE_SECONDS="0",
            LLM_MAX_CONTENT_CHARS="4000",
        ),
    )
    result = scheduler.run_once(_degraded_target(mock_server))
    _assert_degraded_result(result, mock_server, llm_requests=3)
    assert "大模型调用失败" in caplog.text
    assert "重试次数已用尽" in caplog.text
    # 重试过程应记录警告日志。
    assert "瞬时时" in caplog.text or "瞬时错误" in caplog.text


def test_llm_connection_failure_degrades_and_still_pushes(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """大模型地址不可达（本地未监听端口，连接超时/失败）：重试后降级，不阻断入库与推送。"""

    caplog.set_level(logging.INFO)
    closed_port = find_free_port()
    _install_degraded_routes(
        mock_server,
        llm=lambda record: json_response(
            {"error": {"message": "should not be reached"}}, status=500
        ),
    )
    monkeypatch.setattr(
        config,
        "settings",
        make_settings(
            mock_server,
            LLM_BASE_URL=f"http://127.0.0.1:{closed_port}/v1",
            LLM_TIMEOUT="1",
            LLM_MAX_RETRIES="1",
            LLM_RETRY_BASE_SECONDS="0",
        ),
    )
    result = scheduler.run_once(_degraded_target(mock_server))
    # 连接失败不存在于 Mock 服务端，请求数按 0 校验；摘要、入库、推送仍需完成。
    _assert_degraded_result(result, mock_server, llm_requests=0)
    assert "大模型调用失败" in caplog.text
    # 不同系统对未监听端口的反应不同：可能是连接超时（APITimeoutError）或连接失败
    # （APIConnectionError），两者都属于可重试的瞬时错误。
    assert any(
        token in caplog.text
        for token in ("APITimeoutError", "APIConnectionError", "Connection", "Timeout")
    )
    assert "重试" in caplog.text


def test_llm_401_is_not_retried_and_degrades(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """大模型 401：属于不可重试错误，只请求一次就降级，并继续推送。"""

    caplog.set_level(logging.INFO)
    _install_degraded_routes(
        mock_server,
        llm=lambda record: json_response(
            {"error": {"message": "invalid api key", "type": "invalid_request_error"}},
            status=401,
        ),
    )
    monkeypatch.setattr(
        config,
        "settings",
        make_settings(
            mock_server,
            LLM_MAX_RETRIES="3",
            LLM_RETRY_BASE_SECONDS="0",
        ),
    )
    result = scheduler.run_once(_degraded_target(mock_server))
    _assert_degraded_result(result, mock_server, llm_requests=1)
    assert "不可重试错误，立即停止" in caplog.text
    assert "HTTP 401" in caplog.text


# ---------------------------------------------------------------------------
# 四、容错：404、连接失败、选择器失效、空正文、非法 YAML
# ---------------------------------------------------------------------------


def test_404_fails_fast_without_summary_push_or_record(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """失效 URL 返回 404：不重试、不摘要、不推送、不入库，错误可定位且不崩溃。"""

    caplog.set_level(logging.INFO)
    install_success_routes(
        mock_server,
        {"recruit_bullets": RECRUIT_BULLETS, "news_articles": NEWS_ARTICLES},
    )
    monkeypatch.setattr(
        config,
        "settings",
        make_settings(
            mock_server,
            HTTP_MAX_RETRIES="3",
            HTTP_BACKOFF_SECONDS="0",
        ),
    )
    target = MonitorTarget(
        name="失效链接目标",
        url=mock_server.url("/no-such-page"),
        title_selector="h1",
        content_selector=".content",
        interval_minutes=5,
        enabled=True,
        notify=["wechat_work", "pushplus"],
    )
    result = scheduler.run_once(target)
    assert result.status == STATUS_FAILED
    assert result.ok is False
    assert "抓取失败" in result.error
    assert "404" in result.error
    assert result.record_id is None
    assert result.notify == {}
    # 404 属于不可重试的 4xx：即使 HTTP_MAX_RETRIES=3，也只请求一次。
    assert len(mock_server.requests_for("/no-such-page")) == 1
    assert "不可重试" in caplog.text
    # 未触发模型、推送与入库。
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert len(mock_server.requests_for("/wechat")) == 0
    assert len(mock_server.requests_for("/pushplus")) == 0
    assert storage.count_records() == 0


def test_unreachable_target_url_is_isolated(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """目标站点连接被拒绝：按配置重试后返回 failed，不抛异常、不写库。"""

    caplog.set_level(logging.INFO)
    closed_port = find_free_port()
    install_success_routes(
        mock_server,
        {"recruit_bullets": RECRUIT_BULLETS, "news_articles": NEWS_ARTICLES},
    )
    monkeypatch.setattr(
        config,
        "settings",
        make_settings(
            mock_server,
            HTTP_TIMEOUT="1",
            HTTP_MAX_RETRIES="1",
            HTTP_BACKOFF_SECONDS="0",
            HTTP_BACKOFF_MAX_SECONDS="0",
        ),
    )
    target = MonitorTarget(
        name="连接失败目标",
        url=f"http://127.0.0.1:{closed_port}/jobs",
        title_selector="h1",
        content_selector=".body",
        interval_minutes=5,
        enabled=True,
        notify=["wechat_work"],
    )
    result = scheduler.run_once(target)
    assert result.status == STATUS_FAILED
    assert result.ok is False
    assert "抓取失败" in result.error
    assert "连接失败" in result.error or "超时" in result.error
    assert "第 2/2 次尝试" in result.error
    assert "重试次数已用尽" in caplog.text
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert len(mock_server.requests_for("/wechat")) == 0
    assert storage.count_records() == 0


def test_selector_failure_falls_back_and_empty_content_is_skipped(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """选择器非法/失效时优雅回退；页面只有空正文时跳过摘要与推送；暂停目标不执行。"""

    fallback_page = (
        "<html><head><title>回退标题 - 验收</title></head><body>"
        "<nav>导航菜单：首页 新闻 招聘</nav>"
        '<script>window.__noise = "脚本噪声";</script>'
        "<main><p>第一段正文：本地页面回退成功。</p>"
        "<p>第二段正文：请保留完整内容。</p></main>"
        "<footer>页脚版权噪声</footer>"
        "</body></html>"
    )
    empty_page = (
        "<html><head><title>空正文页面</title></head><body>"
        "<nav>只有导航</nav><div class='content'>   </div>"
        "<script>var x = 1;</script></body></html>"
    )
    fallback_url, empty_url = mock_server.url("/fallback"), mock_server.url("/empty")
    prompts: list[str] = []

    def llm_handler(record: Any) -> MockResponse:
        prompts.append(record.json()["messages"][0]["content"])
        return json_response(
            chat_completion(
                "回退标题 - 验收\n- 要点：选择器失效时回退到页面正文\n"
                f"原文链接：{fallback_url}"
            )
        )

    mock_server.add_route("/fallback", lambda record: text_response(fallback_page))
    mock_server.add_route("/empty", lambda record: text_response(empty_page))
    mock_server.add_route("/v1/chat/completions", llm_handler)
    mock_server.add_route("/wechat", lambda record: json_response({"errcode": 0, "errmsg": "ok"}))
    monkeypatch.setattr(config, "settings", make_settings(mock_server))

    # 先脱离调度器直接验证 parser 的回退结果与噪声清理，确保不是“碰巧通过”。
    parsed = parser.parse(fallback_page, fallback_url, "h1[", ".not-exist")
    assert parsed == {
        "title": "回退标题 - 验收",
        "content": (
            "第一段正文：本地页面回退成功。\n第二段正文：请保留完整内容。"
        ),
        "url": fallback_url,
    }

    fallback_target = MonitorTarget(
        name="选择器失效目标",
        url=fallback_url,
        title_selector="h1[",  # 非法 CSS 选择器
        content_selector=".not-exist",  # 合法但匹配不到
        interval_minutes=5,
        enabled=True,
        notify=[],
    )
    empty_target = MonitorTarget(
        name="空正文目标",
        url=empty_url,
        title_selector="h1",
        content_selector=".content",
        interval_minutes=5,
        enabled=True,
        notify=["wechat_work"],
    )
    paused_target = MonitorTarget(
        name="暂停目标",
        url=fallback_url,
        interval_minutes=5,
        enabled=False,
        notify=["wechat_work"],
    )

    results = scheduler.run_all_once([fallback_target, empty_target, paused_target])
    assert [result.target_name for result in results] == [
        "选择器失效目标",
        "空正文目标",
    ]
    fallback_result, empty_result = results

    # 选择器失效：标题回退 <title>，正文回退 body（已剔除 nav/script/footer），链路照常完成。
    assert fallback_result.status == STATUS_UPDATED
    assert fallback_result.title == "回退标题 - 验收"
    assert fallback_result.summary.startswith("回退标题 - 验收")
    assert fallback_result.record_id == 1
    assert len(prompts) == 1
    assert "第一段正文：本地页面回退成功。" in prompts[0]
    assert "第二段正文：请保留完整内容。" in prompts[0]
    for noise in ("导航菜单", "脚本噪声", "页脚版权噪声"):
        assert noise not in prompts[0]

    # 空正文：跳过摘要与推送，不产生记录，并给出可读说明。
    assert empty_result.status == STATUS_SKIPPED
    assert empty_result.ok is True
    assert empty_result.title == "空正文页面"
    assert "未提取到有效正文" in empty_result.detail
    assert empty_result.record_id is None
    assert empty_result.notify == {}

    # 暂停目标不参与 run_all_once：不抓取、不摘要、不推送。
    assert len(mock_server.requests_for("/fallback")) == 1
    assert len(mock_server.requests_for("/empty")) == 1
    assert len(mock_server.requests_for("/v1/chat/completions")) == 1
    assert len(mock_server.requests_for("/wechat")) == 0
    assert storage.count_records() == 1
    only = storage.list_records()[0]
    assert only["target_name"] == "选择器失效目标"
    assert only["title"] == "回退标题 - 验收"
    assert only["content_hash"] == sha256_of(
        "回退标题 - 验收", "第一段正文：本地页面回退成功。\n第二段正文：请保留完整内容。"
    )


def test_invalid_yaml_reports_error_and_invalid_entries_are_skipped(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """非法 YAML 给出明确错误并返回 1；单条目标配置非法时只跳过该条，其余目标照常执行。"""

    caplog.set_level(logging.INFO)
    install_success_routes(
        mock_server,
        {"recruit_bullets": RECRUIT_BULLETS, "news_articles": NEWS_ARTICLES},
    )
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    monkeypatch.setattr(config, "setup_logging", lambda *args, **kwargs: None)

    # 1) YAML 语法错误：load_monitors 抛出 ConfigError；CLI 返回 1 且无 Traceback。
    broken_yaml = isolated / "broken.yaml"
    broken_yaml.write_text("targets: [\n  - name: 未闭合的列表\n", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        config.load_monitors(broken_yaml)
    assert "YAML" in str(excinfo.value)

    monkeypatch.setattr(config, "MONITORS_FILE", broken_yaml)
    code = main_module.main(["--once"])
    captured = capsys.readouterr()
    assert code == 1
    assert "monitors.yaml" in captured.out
    assert "YAML" in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert storage.count_records() == 0
    assert len(mock_server.requests_for("/jobs")) == 0

    # 2) 逐条校验：非法 URL、重名、非正间隔被跳过；唯一合法目标照常执行。
    targets_yaml = isolated / "monitors.yaml"
    targets_yaml.write_text(
        "targets:\n"
        "  - name: 非法URL目标\n"
        "    url: 'ftp://example.test/file'\n"
        "    interval_minutes: 5\n"
        "  - name: 合法目标\n"
        f"    url: '{mock_server.url('/jobs')}'\n"
        "    title_selector: 'h1.job-title'\n"
        "    content_selector: '.job-detail'\n"
        "    interval_minutes: 15\n"
        "    enabled: true\n"
        "    notify: ['wechat_work']\n"
        "  - name: 合法目标\n"
        f"    url: '{mock_server.url('/news')}'\n"
        "    interval_minutes: 5\n"
        "  - name: 非正间隔目标\n"
        f"    url: '{mock_server.url('/jobs')}'\n"
        "    interval_minutes: -1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "MONITORS_FILE", targets_yaml)
    loaded = config.load_monitors()
    assert [target.name for target in loaded] == ["合法目标"]
    assert "已跳过" in caplog.text
    assert "名称重复" in caplog.text

    code = main_module.main(["--once"])
    captured = capsys.readouterr()
    assert code == 0
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert "已更新 1 个" in captured.out
    assert "合法目标" in captured.out
    records = storage.list_records()
    assert len(records) == 1
    assert records[0]["target_name"] == "合法目标"
    assert len(mock_server.requests_for("/jobs")) == 1
    assert len(mock_server.requests_for("/news")) == 0
    assert len(mock_server.requests_for("/v1/chat/completions")) == 1
    assert len(mock_server.requests_for("/wechat")) == 1


# ---------------------------------------------------------------------------
# 五、配置校验与 YAML 原子写
# ---------------------------------------------------------------------------


def test_config_validation_and_atomic_yaml_write(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MonitorTarget 输入校验、YAML 原子写/回读与目标增删改；写入失败时原文件保持不变。"""

    caplog.set_level(logging.WARNING)
    yaml_path = isolated / "monitors.yaml"

    # ---- 输入校验：非法名称/URL/间隔/渠道/开关/请求头均被拒绝 ----
    invalid_cases: list[dict[str, Any]] = [
        {"name": "", "url": "https://example.test/jobs"},
        {"name": "缺少地址", "url": ""},
        {"name": "非法协议", "url": "ftp://example.test/file"},
        {"name": "带空格地址", "url": "https://example.test/a b"},
        {"name": "零间隔", "url": "https://example.test/jobs", "interval_minutes": 0},
        {"name": "负间隔", "url": "https://example.test/jobs", "interval_minutes": -5},
        {"name": "非数字间隔", "url": "https://example.test/jobs", "interval_minutes": "abc"},
        {"name": "非布尔开关", "url": "https://example.test/jobs", "enabled": "yes"},
        {"name": "未知渠道", "url": "https://example.test/jobs", "notify": ["telegram"]},
        {"name": "空渠道", "url": "https://example.test/jobs", "notify": ["  "]},
        {"name": "非映射请求头", "url": "https://example.test/jobs", "headers": ["X-A"]},
        {"name": "非字符串请求头值", "url": "https://example.test/jobs", "headers": {"X-A": 123}},
        {"name": "缺少 url 字段"},
    ]
    for payload in invalid_cases:
        with pytest.raises(ConfigError):
            if "name" in payload and "url" in payload:
                MonitorTarget(**payload)
            else:
                MonitorTarget.from_dict(payload)
    with pytest.raises(ConfigError):
        MonitorTarget.from_dict("不是映射")  # type: ignore[arg-type]

    # 未知字段：忽略并记录警告，不影响目标创建。
    tolerant = MonitorTarget.from_dict(
        {
            "name": "未知字段目标",
            "url": "https://example.test/unknown-field",
            "unknown_option": True,
        }
    )
    assert tolerant.name == "未知字段目标"
    assert "未知字段" in caplog.text

    # ---- 保存 / 回读：中文注释头、字段完整、支持整数与小数间隔 ----
    targets = [
        MonitorTarget(
            name="招聘目标",
            url="https://example.test/jobs",
            title_selector="h1",
            content_selector=".job",
            interval_minutes=15,
            enabled=True,
            notify=["email", "wechat_work"],
        ),
        MonitorTarget(
            name="新闻目标",
            url="https://example.test/news",
            interval_minutes=0.5,
            enabled=False,
            notify=[],
            headers={"X-Token": "demo-header"},
        ),
    ]
    config.save_monitors(targets, yaml_path)
    text = yaml_path.read_text(encoding="utf-8")
    assert "监控目标配置" in text and "字段说明" in text, "YAML 应带中文注释头"
    assert "enable" not in text.replace("enabled", "")
    loaded = config.load_monitors(yaml_path)
    assert [target.name for target in loaded] == ["招聘目标", "新闻目标"]
    assert loaded[0].notify == ["email", "wechat_work"]
    assert loaded[0].title_selector == "h1" and loaded[0].content_selector == ".job"
    assert loaded[1].notify == []
    assert loaded[1].enabled is False
    assert loaded[1].interval_minutes == 0.5
    assert loaded[1].headers == {"X-Token": "demo-header"}
    # 原子写不应遗留临时文件。
    assert not list(isolated.glob(".monitors-*.tmp"))

    # ---- 增 / 暂停 / 删除 ----
    config.add_monitor(
        MonitorTarget(name="商品目标", url="https://example.test/goods"),
        yaml_path,
    )
    assert [target.name for target in config.load_monitors(yaml_path)] == [
        "招聘目标",
        "新闻目标",
        "商品目标",
    ]
    with pytest.raises(ConfigError, match="同名"):
        config.add_monitor(
            MonitorTarget(name="招聘目标", url="https://example.test/dup"),
            yaml_path,
        )
    updated = config.set_monitor_enabled("新闻目标", True, yaml_path)
    assert updated.enabled is True
    assert config.load_monitors(yaml_path)[1].enabled is True
    removed = config.remove_monitor("商品目标", yaml_path)
    assert removed.name == "商品目标"
    assert [target.name for target in config.load_monitors(yaml_path)] == [
        "招聘目标",
        "新闻目标",
    ]
    with pytest.raises(ConfigError, match="未找到"):
        config.remove_monitor("不存在的目标", yaml_path)

    # ---- 原子写失败：原 YAML 保持不变，临时文件被清理 ----
    before_bytes = yaml_path.read_bytes()
    original_replace = config.os.replace

    def broken_replace(src: Any, dst: Any) -> None:
        raise OSError("模拟磁盘写入失败")

    monkeypatch.setattr(config.os, "replace", broken_replace)
    with pytest.raises(ConfigError, match="写入监控配置文件失败"):
        config.save_monitors(
            [MonitorTarget(name="新目标", url="https://example.test/new")],
            yaml_path,
        )
    monkeypatch.setattr(config.os, "replace", original_replace)
    assert yaml_path.read_bytes() == before_bytes, "写入失败后原配置必须保持不变"
    assert not list(isolated.glob(".monitors-*.tmp")), "失败后临时文件应被清理"
    assert [target.name for target in config.load_monitors(yaml_path)] == [
        "招聘目标",
        "新闻目标",
    ]


def test_settings_check_and_describe_never_expose_secrets(
    mock_server: MockWebServer,
) -> None:
    """配置自检与摘要：完整配置无缺失、密钥只显示“已配置”，不输出明文。"""

    settings = make_settings(mock_server)
    assert settings.check() == []
    assert set(settings.configured_channels()) == {
        "email",
        "wechat_work",
        "serverchan",
        "pushplus",
    }
    assert settings.email_recipients == ["a@example.test", "b@example.test"]
    described = repr(settings.describe())
    for secret in SECRETS:
        assert secret not in described, f"配置摘要不应包含明文密钥：{secret}"
    assert "已配置" in described

    empty = Settings.from_env({})
    assert empty.configured_channels() == []
    missing = empty.check()
    for item in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        assert item in missing
    assert any("至少一个推送渠道" in item for item in missing)

    partial_smtp = Settings.from_env(
        {"SMTP_HOST": "smtp.example.test", "SMTP_USER": "a@example.test"}
    )
    assert partial_smtp.email_configured is False
    assert partial_smtp.smtp_partially_configured is True
    assert any("SMTP 配置不完整" in item for item in partial_smtp.check())


# ---------------------------------------------------------------------------
# 六、并发：同内容只成功保存一条；并发 run_once 仅一次推送
# ---------------------------------------------------------------------------


def test_concurrent_save_same_content_only_one_record(isolated: Path) -> None:
    """全新数据库上 8 线程同时首次写入同一内容：无 database is locked 报错，仅 1 条成功。

    直接并发 ``storage.save_record``（不预先 init_db），多轮重复以覆盖线程调度差异：
    - 唯一约束 ``(url, content_hash)`` 只放行一条，其余返回 ``None``；
    - 全新数据库首次初始化不会因多线程同时切换 WAL 而抛 ``OperationalError``；
    - 数据库最终处于 WAL 模式且只有一条记录。
    """

    url = "https://example.test/jobs"
    title = "并发保存标题"
    content = "并发保存正文：同一个页面内容只应入库一次。"
    content_hash = sha256_of(title, content)
    workers = 8
    rounds = 6
    for round_index in range(rounds):
        db_path = isolated / f"concurrent-save-{round_index}.db"
        barrier = threading.Barrier(workers)
        errors: list[BaseException] = []
        outcomes: list[int | None] = []
        outcome_lock = threading.Lock()

        def save() -> None:
            try:
                barrier.wait(timeout=15)
                record_id = storage.save_record(
                    "并发目标", url, content_hash, title, "并发摘要", db_path=db_path
                )
            except BaseException as exc:  # 记录后统一断言，避免线程异常被吞
                with outcome_lock:
                    errors.append(exc)
                return
            with outcome_lock:
                outcomes.append(record_id)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda _: save(), range(workers)))

        assert errors == [], f"第 {round_index} 轮并发保存出现异常：{errors!r}"
        assert len(outcomes) == workers
        succeeded = [item for item in outcomes if item is not None]
        assert len(succeeded) == 1, (
            f"第 {round_index} 轮唯一约束应只允许 1 条成功，实际：{outcomes}"
        )
        assert outcomes.count(None) == workers - 1
        assert storage.count_records(db_path=db_path) == 1
        record = storage.list_records(db_path=db_path)[0]
        assert record["id"] == succeeded[0]
        assert record["content_hash"] == content_hash
        assert record["title"] == title
        with sqlite3.connect(str(db_path)) as conn:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal", f"第 {round_index} 轮数据库应处于 WAL 模式，实际：{mode}"
        # 再次保存仍被唯一约束拦截。
        assert storage.save_record(
            "并发目标", url, content_hash, title, "并发摘要", db_path=db_path
        ) is None
        assert storage.count_records(db_path=db_path) == 1


def test_concurrent_run_once_pushes_once_and_saves_once(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """6 线程同时 run_once 同一目标：仅 1 条记录、仅 1 次推送，其余线程返回内容未变化。"""

    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    install_success_routes(mock_server, state)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = MonitorTarget(
        name="并发流水线目标",
        url=mock_server.url("/jobs"),
        title_selector="h1.job-title",
        content_selector=".job-detail",
        interval_minutes=10,
        enabled=True,
        notify=["wechat_work"],
    )
    # 与正式运行一致：main.main 启动调度器前已执行 storage.init_db()。
    storage.init_db()
    workers = 6
    barrier = threading.Barrier(workers)

    def run(_: int) -> Any:
        barrier.wait(timeout=15)
        return scheduler.run_once(target)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, range(workers)))

    statuses = [result.status for result in results]
    assert statuses.count(STATUS_UPDATED) == 1, f"应只有 1 个线程成功入库：{statuses}"
    assert statuses.count(STATUS_DUPLICATE) == workers - 1
    assert storage.count_records() == 1
    title, content = recruit_expected()
    record = storage.list_records()[0]
    assert record["content_hash"] == sha256_of(title, content)
    # 只有成功入库的那个线程会推送；其余线程在保存/去重阶段被拦截。
    assert len(mock_server.requests_for("/wechat")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 0
    # 每个线程都会先抓取并解析；大模型可能被多个并发线程各调用一次（1..workers），
    # 但只有一条记录、一次推送——这是“同内容只成功保存一条”的关键。
    assert len(mock_server.requests_for("/jobs")) == workers
    llm_calls = len(mock_server.requests_for("/v1/chat/completions"))
    assert 1 <= llm_calls <= workers


# ---------------------------------------------------------------------------
# 七、调度器：注册、启动即执行、跳过启动执行、无启用目标
# ---------------------------------------------------------------------------


def test_scheduler_registers_only_enabled_targets_and_sets_immediate_run(
    isolated: Path, mock_server: MockWebServer
) -> None:
    """仅启用目标注册 IntervalTrigger；run_on_startup=True 时 next_run_time 立即到期。"""

    aps = BlockingScheduler(timezone="UTC")
    targets = [
        MonitorTarget(
            name="招聘监控",
            url=mock_server.url("/jobs"),
            interval_minutes=7,
            enabled=True,
            notify=[],
        ),
        MonitorTarget(
            name="新闻监控",
            url=mock_server.url("/news"),
            interval_minutes=3,
            enabled=True,
            notify=[],
        ),
        MonitorTarget(
            name="暂停监控",
            url=mock_server.url("/paused"),
            interval_minutes=10,
            enabled=False,
            notify=[],
        ),
    ]
    monitor_scheduler = scheduler.MonitorScheduler(
        targets, run_on_startup=True, scheduler=aps
    )
    monitor_scheduler.register_jobs()
    jobs = aps.get_jobs()
    assert {job.id for job in jobs} == {"monitor:招聘监控", "monitor:新闻监控"}
    assert "monitor:暂停监控" not in {job.id for job in jobs}
    by_id = {job.id: job for job in jobs}
    assert by_id["monitor:招聘监控"].trigger.interval == timedelta(minutes=7)
    assert by_id["monitor:新闻监控"].trigger.interval == timedelta(minutes=3)
    assert by_id["monitor:招聘监控"].max_instances == 1
    assert by_id["monitor:招聘监控"].coalesce is True
    now = datetime.now(timezone.utc)
    for job in jobs:
        assert job.next_run_time is not None, "启动即执行时 next_run_time 应已设置"
        assert abs((job.next_run_time - now).total_seconds()) < 10, (
            "启动即执行时首次运行时间应接近当前时刻"
        )
    assert aps.running is False
    # 重复注册的幂等性：不会产生重复任务。
    monitor_scheduler.register_jobs()
    assert len(aps.get_jobs()) == 2

    # run_on_startup=False：不覆盖首次触发时间，间隔到期后才运行。
    aps_later = BlockingScheduler(timezone="UTC")
    later = scheduler.MonitorScheduler(
        [
            MonitorTarget(
                name="延迟目标",
                url=mock_server.url("/jobs"),
                interval_minutes=10,
                enabled=True,
                notify=[],
            )
        ],
        run_on_startup=False,
        scheduler=aps_later,
    )
    later.register_jobs()
    later_job = aps_later.get_jobs()[0]
    next_fire = later_job.trigger.get_next_fire_time(
        None, datetime.now(timezone.utc)
    )
    assert next_fire is not None
    assert next_fire > datetime.now(timezone.utc) + timedelta(minutes=8)
    assert next_fire <= datetime.now(timezone.utc) + timedelta(minutes=12)


def test_scheduler_start_runs_immediately_when_run_on_startup(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """真实启动常驻调度线程：run_on_startup=True 时在 30 分钟间隔到来前立即执行一轮。"""

    caplog.set_level(logging.INFO)
    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    install_success_routes(mock_server, state)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = MonitorTarget(
        name="启动立即执行",
        url=mock_server.url("/jobs"),
        title_selector="h1.job-title",
        content_selector=".job-detail",
        interval_minutes=30,
        enabled=True,
        notify=["wechat_work"],
    )
    monitor_scheduler = scheduler.MonitorScheduler([target], run_on_startup=True)
    # 与 main.main 的启动顺序一致：先初始化数据库，再启动调度器。
    storage.init_db()
    thread = threading.Thread(
        target=monitor_scheduler.start, name="verifier-scheduler", daemon=True
    )
    started = time.monotonic()
    thread.start()
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if (
                storage.count_records() >= 1
                and len(mock_server.requests_for("/wechat")) >= 1
            ):
                break
            time.sleep(0.05)
        elapsed = time.monotonic() - started
        title, content = recruit_expected()
        assert storage.count_records() == 1, "启动后应立即执行一轮并入库"
        record = storage.list_records()[0]
        assert record["title"] == title
        assert record["content_hash"] == sha256_of(title, content)
        assert record["summary"] == recruit_summary(mock_server.url("/jobs"))
        assert len(mock_server.requests_for("/jobs")) == 1
        assert len(mock_server.requests_for("/v1/chat/completions")) == 1
        assert len(mock_server.requests_for("/wechat")) == 1
        assert elapsed < 10, "启动即执行应在远小于 30 分钟间隔的时间内发生"
        assert thread.is_alive(), "BlockingScheduler 应保持常驻运行"
        assert "已注册目标「启动立即执行」" in caplog.text
        assert "定时任务「启动立即执行」完成" in caplog.text
    finally:
        monitor_scheduler.shutdown()
        thread.join(timeout=10)
    assert not thread.is_alive(), "关闭后调度线程应退出，不应留下后台进程"


def test_scheduler_skip_startup_waits_for_interval(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实启动常驻调度线程：run_on_startup=False 时启动后不立即抓取，等待间隔到期。"""

    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    install_success_routes(mock_server, state)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = MonitorTarget(
        name="启动不立即执行",
        url=mock_server.url("/jobs"),
        title_selector="h1.job-title",
        content_selector=".job-detail",
        interval_minutes=30,
        enabled=True,
        notify=[],
    )
    monitor_scheduler = scheduler.MonitorScheduler([target], run_on_startup=False)
    thread = threading.Thread(
        target=monitor_scheduler.start, name="verifier-scheduler-skip", daemon=True
    )
    thread.start()
    try:
        time.sleep(1.5)
        assert thread.is_alive(), "调度器应常驻运行"
        assert storage.count_records() == 0, "run_on_startup=False 时不应立即抓取"
        assert len(mock_server.requests_for("/jobs")) == 0
    finally:
        monitor_scheduler.shutdown()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_scheduler_without_enabled_targets_raises_config_error(
    isolated: Path, mock_server: MockWebServer
) -> None:
    """没有启用目标时：不注册任务，start() 抛出清晰的 ConfigError。"""

    aps = BlockingScheduler(timezone="UTC")
    monitor_scheduler = scheduler.MonitorScheduler(
        [
            MonitorTarget(
                name="暂停目标",
                url=mock_server.url("/jobs"),
                enabled=False,
                notify=[],
            )
        ],
        scheduler=aps,
    )
    monitor_scheduler.register_jobs()
    assert aps.get_jobs() == []
    with pytest.raises(ConfigError, match="没有启用"):
        monitor_scheduler.start()


# ---------------------------------------------------------------------------
# 八、CLI 验收：--check 与 --once（临时 DB/YAML、去重、变化、隔离）
# ---------------------------------------------------------------------------


def test_main_cli_check_once_dedup_change_with_temp_db_and_yaml(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
    fake_smtp: type[FakeSMTP],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """main.py --check/--once 验收：临时 DB/YAML、四渠道、404 隔离、重复不推送、变化新增。"""

    caplog.set_level(logging.INFO)
    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    install_success_routes(mock_server, state)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    monkeypatch.setattr(config, "setup_logging", lambda *args, **kwargs: None)
    recruit_url, news_url = mock_server.url("/jobs"), mock_server.url("/news")
    missing_url = mock_server.url("/missing")

    config.save_monitors(
        [
            MonitorTarget(
                name="星辰科技招聘",
                url=recruit_url,
                title_selector="h1.job-title",
                content_selector=".job-detail",
                interval_minutes=15,
                enabled=True,
                notify=["email", "wechat_work", "serverchan", "pushplus"],
            ),
            MonitorTarget(
                name="城市新闻网",
                url=news_url,
                title_selector="title",
                content_selector=".news-list",
                interval_minutes=5,
                enabled=True,
                notify=["wechat_work"],
            ),
            MonitorTarget(
                name="失效链接目标",
                url=missing_url,
                title_selector="h1",
                content_selector=".content",
                interval_minutes=5,
                enabled=True,
                notify=["wechat_work"],
            ),
        ]
    )
    temp_db = isolated / "data" / "monitor.db"

    # ---- --check：只自检，不抓取、不调用模型、不推送、不写记录 ----
    code = main_module.main(["--check"])
    captured = capsys.readouterr()
    assert code == 0
    assert "基础检查" in captured.out
    assert "配置检查：通过" in captured.out
    assert "Key 已配置" in captured.out
    assert "星辰科技招聘" in captured.out and "失效链接目标" in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert temp_db.exists(), "临时数据库应在 --check 阶段初始化"
    assert storage.count_records() == 0
    assert len(mock_server.requests_for("/jobs")) == 0
    assert len(mock_server.requests_for("/news")) == 0
    assert len(mock_server.requests_for("/missing")) == 0
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert len(mock_server.requests_for("/wechat")) == 0
    assert len(fake_smtp.instances) == 0
    for secret in SECRETS:
        assert secret not in captured.out, f"--check 输出泄露了密钥：{secret}"

    # ---- 第一次 --once：2 个成功入库并推送，1 个 404 失败但进程仍正常退出 ----
    code = main_module.main(["--once"])
    captured = capsys.readouterr()
    assert code == 0
    assert "已更新 2 个" in captured.out
    assert "失败 1 个" in captured.out
    assert "404" in captured.out
    assert "星辰科技招聘" in captured.out and "城市新闻网" in captured.out
    assert "失效链接目标" in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert temp_db.exists()

    recruit_title, recruit_content = recruit_expected()
    news_title, news_content = news_expected()
    records = storage.list_records()
    assert len(records) == 2
    by_url = {record["url"]: record for record in records}
    assert by_url[recruit_url]["content_hash"] == sha256_of(recruit_title, recruit_content)
    assert by_url[news_url]["content_hash"] == sha256_of(news_title, news_content)
    assert by_url[recruit_url]["summary"] == recruit_summary(recruit_url)
    assert by_url[news_url]["summary"] == news_summary(news_url)

    assert len(mock_server.requests_for("/jobs")) == 1
    assert len(mock_server.requests_for("/news")) == 1
    assert len(mock_server.requests_for("/missing")) == 1  # 404 不重试
    assert len(mock_server.requests_for("/v1/chat/completions")) == 2
    assert len(mock_server.requests_for("/wechat")) == 2  # 两个成功目标各 1 次
    assert len(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 1
    assert len(fake_smtp.instances) == 1
    for secret in SECRETS:
        assert secret not in captured.out, f"--once 输出泄露了密钥：{secret}"
        assert secret not in captured.err
    assert "本轮完成" in captured.out

    # ---- 第二次 --once：内容未变化，不重复摘要/推送/入库 ----
    code = main_module.main(["--once"])
    captured = capsys.readouterr()
    assert code == 0
    assert "内容未变化 2 个" in captured.out
    assert "失败 1 个" in captured.out
    assert "Traceback" not in captured.out
    assert storage.count_records() == 2
    assert len(mock_server.requests_for("/jobs")) == 2
    assert len(mock_server.requests_for("/news")) == 2
    assert len(mock_server.requests_for("/missing")) == 2
    assert len(mock_server.requests_for("/v1/chat/completions")) == 2
    assert len(mock_server.requests_for("/wechat")) == 2
    assert len(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 1
    assert len(fake_smtp.instances) == 1

    # ---- 第三次 --once：仅新闻内容变化，新增 1 条记录并补发对应推送 ----
    state["news_articles"] = NEWS_ARTICLES + (NEWS_EXTRA,)
    code = main_module.main(["--once"])
    captured = capsys.readouterr()
    assert code == 0
    assert "已更新 1 个" in captured.out
    assert "内容未变化 1 个" in captured.out
    assert "失败 1 个" in captured.out
    assert "Traceback" not in captured.out
    assert storage.count_records() == 3
    changed_title, changed_content = news_expected(state["news_articles"])
    changed_hash = sha256_of(changed_title, changed_content)
    news_records = [
        record for record in storage.list_records() if record["url"] == news_url
    ]
    assert len(news_records) == 2
    assert {record["content_hash"] for record in news_records} == {
        sha256_of(news_title, news_content),
        changed_hash,
    }
    assert len(mock_server.requests_for("/jobs")) == 3
    assert len(mock_server.requests_for("/news")) == 3
    assert len(mock_server.requests_for("/v1/chat/completions")) == 3
    assert len(mock_server.requests_for("/wechat")) == 3
    assert len(fake_smtp.instances) == 1  # 邮件目标内容未变，不再发送
    assert len(mock_server.requests_for(f"/{SERVERCHAN_KEY}.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 1
    for secret in SECRETS:
        assert secret not in captured.out
        assert secret not in caplog.text, f"日志泄露了密钥：{secret}"


# ---------------------------------------------------------------------------
# 九、Streamlit 页面验收（可选但纳入独立验收）
# ---------------------------------------------------------------------------


def test_streamlit_page_renders_targets_history_and_keeps_untrusted_text_plain(
    isolated: Path,
) -> None:
    """AppTest 渲染真实 app.py：目标/历史表格、指标、侧边栏状态正常；抓取内容按纯文本展示。"""

    config.save_monitors(
        [
            MonitorTarget(
                name="招聘目标",
                url="https://example.test/jobs",
                interval_minutes=15,
                enabled=True,
                notify=[],
            ),
            MonitorTarget(
                name="新闻目标",
                url="https://example.test/news",
                interval_minutes=30,
                enabled=False,
                notify=["wechat_work"],
            ),
        ]
    )
    storage.init_db()
    safe_id = storage.save_record(
        "招聘目标",
        "https://example.test/jobs",
        "a" * 64,
        "Python 后端工程师招聘",
        "摘要：岗位职责与任职要求。",
        created_at="2026-12-16T09:30:00+08:00",
    )
    xss_title = "<img src=x onerror=alert(1)>"
    xss_summary = "<script>alert(2)</script>"
    xss_id = storage.save_record(
        "招聘目标",
        "https://example.test/jobs",
        "b" * 64,
        xss_title,
        xss_summary,
        created_at="2026-12-16T09:31:00+08:00",
    )
    assert safe_id is not None and xss_id is not None

    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    assert not at.exception, [str(item.value) for item in at.exception]

    assert any(APP_TITLE in str(title.value) for title in at.title)
    metrics = {metric.label: str(metric.value) for metric in at.metric}
    assert metrics == {
        "监控目标数": "2",
        "启用中": "1",
        "历史记录数": "2",
        "已配置推送渠道": "0",
    }

    assert len(at.dataframe) == 2
    targets_df = at.dataframe[0].value
    history_df = at.dataframe[1].value
    assert list(targets_df["名称"]) == ["招聘目标", "新闻目标"]
    assert list(targets_df["启用状态"]) == ["启用", "暂停"]
    assert list(targets_df["推送渠道"]) == [
        "不推送（仅入库）",
        "企业微信群机器人（未配置）",
    ]
    assert list(targets_df["记录数"]) == [2, 0]
    assert len(history_df) == 2
    assert xss_title in list(history_df["标题"]), "抓取到的原始标题应完整保留在表格数据中"
    assert xss_summary in list(history_df["摘要"])

    # 动态抓取内容不得进入 Markdown/HTML 渲染（页面唯一 unsafe_allow_html 是静态 CSS）。
    rendered_markdown = [str(element.value) for element in at.markdown]
    for value in rendered_markdown:
        assert "onerror" not in value
        assert "<script>alert(2)</script>" not in value
        assert "<img" not in value
    # 侧边栏应提示 .env 缺失与关键配置缺失（降级模式）。
    sidebar_warnings = [str(warning.value) for warning in at.sidebar.warning]
    assert any("未找到 .env" in warning for warning in sidebar_warnings)
    assert any("关键配置缺失" in warning for warning in sidebar_warnings)
    # 目标管理三个页签存在（添加 / 暂停启用 / 删除）。
    assert [tab.label for tab in at.tabs] == ["添加目标", "暂停 / 启用", "删除目标"]


def test_streamlit_manual_run_triggers_real_pipeline(
    isolated: Path,
    mock_server: MockWebServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AppTest 点击「开始抓取」：真实走抓取→解析→摘要→入库→推送，页面结果与历史即时刷新。"""

    state: dict[str, Any] = {
        "recruit_bullets": RECRUIT_BULLETS,
        "news_articles": NEWS_ARTICLES,
    }
    install_success_routes(mock_server, state)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    recruit_url = mock_server.url("/jobs")
    config.save_monitors(
        [
            MonitorTarget(
                name="招聘目标",
                url=recruit_url,
                title_selector="h1.job-title",
                content_selector=".job-detail",
                interval_minutes=15,
                enabled=True,
                notify=["wechat_work"],
            )
        ]
    )

    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    assert not at.exception, [str(item.value) for item in at.exception]
    assert storage.count_records() == 0
    assert len(mock_server.requests_for("/jobs")) == 0

    # 点击「开始抓取」按钮；app 内部会执行真实 scheduler.run_once 并 st.rerun。
    at.button(key="run_now").click().run()
    assert not at.exception, [str(item.value) for item in at.exception]

    title, content = recruit_expected()
    expected_summary = recruit_summary(recruit_url)
    assert storage.count_records() == 1
    record = storage.list_records()[0]
    assert record["target_name"] == "招聘目标"
    assert record["title"] == title
    assert record["content_hash"] == sha256_of(title, content)
    assert record["summary"] == expected_summary

    assert len(mock_server.requests_for("/jobs")) == 1
    assert len(mock_server.requests_for("/v1/chat/completions")) == 1
    assert len(mock_server.requests_for("/wechat")) == 1
    assert_wechat_payload(
        mock_server.requests_for("/wechat")[0],
        "招聘目标",
        title,
        expected_summary,
        recruit_url,
    )

    # 结果面板：状态、目标、标题、推送结果均即时展示。
    success_texts = [str(element.value) for element in at.success]
    assert any("已更新" in text for text in success_texts)
    stream_texts = [str(element.value) for element in at.text]
    assert any("目标：招聘目标" in text for text in stream_texts)
    assert any(f"标题：{title}" in text for text in stream_texts)
    assert any("推送：" in text and "已发送" in text for text in stream_texts)
    # 指标与历史表格同步刷新。
    metrics = {metric.label: str(metric.value) for metric in at.metric}
    assert metrics["历史记录数"] == "1"
    assert len(at.dataframe) == 2
    history_df = at.dataframe[1].value
    assert len(history_df) == 1
    assert title in list(history_df["标题"])


def test_streamlit_empty_state_is_friendly_and_error_free(isolated: Path) -> None:
    """无目标、无历史时页面给出友好空状态提示，不抛异常、不出现 traceback。"""

    config.save_monitors([])
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    assert not at.exception, [str(item.value) for item in at.exception]
    metrics = {metric.label: str(metric.value) for metric in at.metric}
    assert metrics == {
        "监控目标数": "0",
        "启用中": "0",
        "历史记录数": "0",
        "已配置推送渠道": "0",
    }
    assert len(at.dataframe) == 0
    info_texts = [str(element.value) for element in at.info]
    assert any("还没有" in text for text in info_texts)
    assert any("暂无抓取历史" in text for text in info_texts)


def test_streamlit_target_management_add_pause_delete(isolated: Path) -> None:
    """AppTest 通过页面完成新增、暂停、删除目标：monitors.yaml 实时更新、提示正确、无异常。"""

    config.save_monitors([])
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    assert not at.exception, [str(item.value) for item in at.exception]
    assert config.load_monitors() == []

    # ---- 添加目标：填写表单并提交 ----
    at.text_input(key="add_name").set_value("验收新增目标")
    at.text_input(key="add_url").set_value("https://example.test/acceptance")
    at.text_input(key="add_title_selector").set_value("h1")
    at.text_input(key="add_content_selector").set_value(".body")
    at.button(key="add_submit").click().run()
    assert not at.exception, [str(item.value) for item in at.exception]
    added = config.load_monitors()
    assert [target.name for target in added] == ["验收新增目标"]
    target = added[0]
    assert target.url == "https://example.test/acceptance"
    assert target.title_selector == "h1"
    assert target.content_selector == ".body"
    assert target.enabled is True
    assert target.notify == []
    assert any(
        "已添加监控目标「验收新增目标」" in str(element.value)
        for element in at.success
    )
    assert [str(element.value) for element in at.error] == []
    assert len(at.dataframe) == 1
    assert "验收新增目标" in list(at.dataframe[0].value["名称"])

    # ---- 暂停目标：选中后点击「暂停该目标」 ----
    at.selectbox(key="toggle_target").select("验收新增目标").run()
    at.button(key="toggle_submit").click().run()
    assert not at.exception, [str(item.value) for item in at.exception]
    assert config.load_monitors()[0].enabled is False
    assert any(
        "已暂停监控目标「验收新增目标」" in str(element.value)
        for element in at.success
    )
    assert list(at.dataframe[0].value["启用状态"]) == ["暂停"]

    # ---- 删除目标：选中目标 + 勾选二次确认 + 点击删除 ----
    at.selectbox(key="delete_target").select("验收新增目标").run()
    at.checkbox(key="delete_confirm").check().run()
    at.button(key="delete_submit").click().run()
    assert not at.exception, [str(item.value) for item in at.exception]
    assert config.load_monitors() == []
    assert any(
        "已删除监控目标「验收新增目标」" in str(element.value)
        for element in at.success
    )
    assert [str(element.value) for element in at.error] == []
    # 目标已删除且无历史记录：两个表格均不再渲染。
    assert len(at.dataframe) == 0
