"""抓取流水线与调度器的集成测试（全部使用本地 Mock 服务，不访问外网）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

import config
from config import ConfigError, MonitorTarget, Settings
from core import scheduler, storage
from tests.mock_services import (
    MockResponse,
    MockWebServer,
    chat_completion,
    json_response,
    text_response,
)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def page_html(
    title: str = "测试标题",
    paragraphs: tuple[str, ...] = ("第一段：Python 3.13 发布。", "第二段：监控项目上线。"),
) -> str:
    """构造带标题选择器与正文选择器的测试页面。"""

    body = "".join(f"<p>{text}</p>" for text in paragraphs)
    return (
        "<html><head><title>页面标题不该被使用</title></head><body>"
        "<header><nav>导航噪声</nav></header>"
        f"<h1>{title}</h1>"
        f'<div class="content">{body}</div>'
        "<footer>页脚噪声</footer>"
        "</body></html>"
    )


def make_settings(server: MockWebServer, **overrides: str) -> Settings:
    """构造指向本地 Mock 服务、无重试等待的测试配置。"""

    env: dict[str, str] = {
        "LLM_BASE_URL": server.url("/v1"),
        "LLM_API_KEY": "test-key",
        "LLM_MODEL": "mock-model",
        "LLM_TIMEOUT": "5",
        "LLM_MAX_RETRIES": "1",
        "LLM_RETRY_BASE_SECONDS": "0",
        "LLM_MAX_CONTENT_CHARS": "4000",
        "HTTP_TIMEOUT": "5",
        "HTTP_MAX_RETRIES": "2",
        "HTTP_BACKOFF_SECONDS": "0",
        "WECHAT_WORK_WEBHOOK": server.url("/wechat"),
        "SERVERCHAN_KEY": "SCTtestkey",
        "SERVERCHAN_API_BASE": server.base_url,
        "PUSHPLUS_TOKEN": "pushplus-token",
        "PUSHPLUS_API_URL": server.url("/pushplus"),
    }
    env.update(overrides)
    return Settings.from_env(env)


def make_target(server: MockWebServer, **overrides: Any) -> MonitorTarget:
    """构造指向本地页面的测试目标。"""

    values: dict[str, Any] = {
        "name": "测试目标",
        "url": server.url("/page"),
        "title_selector": "h1",
        "content_selector": ".content",
        "interval_minutes": 5,
        "enabled": True,
        "notify": ["wechat_work"],
    }
    values.update(overrides)
    return MonitorTarget(**values)


def install_common_routes(
    server: MockWebServer,
    *,
    page: Callable[[], str] | None = None,
    llm: Callable[[Any], MockResponse] | None = None,
    wechat: Callable[[Any], MockResponse] | None = None,
    serverchan: Callable[[Any], MockResponse] | None = None,
    pushplus: Callable[[Any], MockResponse] | None = None,
) -> None:
    """注册常用路由；未指定的路由使用成功响应。"""

    page_handler = page or page_html
    llm_handler = llm or (
        lambda record: json_response(
            chat_completion(
                f"测试标题\n- 第一要点\n- 第二要点\n原文链接：{server.url('/page')}"
            )
        )
    )
    server.add_route("/page", lambda record: text_response(page_handler()))
    server.add_route("/v1/chat/completions", llm_handler)
    server.add_route(
        "/wechat",
        wechat or (lambda record: json_response({"errcode": 0, "errmsg": "ok"})),
    )
    server.add_route(
        "/SCTtestkey.send",
        serverchan or (lambda record: json_response({"code": 0, "message": "ok"})),
    )
    server.add_route(
        "/pushplus",
        pushplus or (lambda record: json_response({"code": 200, "msg": "ok"})),
    )


@pytest.fixture
def mock_server() -> Any:
    """启动本地 Mock 服务，测试结束后关闭。"""

    with MockWebServer() as server:
        yield server


@pytest.fixture
def isolated_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """把数据库与监控配置路径隔离到临时目录，避免污染项目数据。"""

    db_path = tmp_path / "monitor.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "MONITORS_FILE", tmp_path / "monitors.yaml")
    return db_path


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------


def test_full_pipeline_and_hash_dedup(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次抓取应摘要、入库、推送；再次运行相同内容只去重，不重复调用与推送。"""

    state = {"page": page_html()}
    llm_calls: list[Any] = []

    def llm_handler(record: Any) -> MockResponse:
        llm_calls.append(record)
        payload = record.json()
        assert payload["model"] == "mock-model"
        assert "网页标题：测试标题" in payload["messages"][0]["content"]
        assert "第一段：Python 3.13 发布。" in payload["messages"][0]["content"]
        return json_response(
            chat_completion(
                f"测试标题\n- Python 3.13 发布\n- 监控项目上线\n原文链接：{mock_server.url('/page')}"
            )
        )

    install_common_routes(mock_server, page=lambda: state["page"], llm=llm_handler)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server)

    first = scheduler.run_once(target)
    assert first.status == scheduler.STATUS_UPDATED
    assert first.ok is True
    assert first.record_id == 1
    assert first.title == "测试标题"
    assert "Python 3.13 发布" in first.summary
    assert "原文链接：" in first.summary
    assert first.notify["wechat_work"].status == "sent"
    assert first.duration_ms >= 0
    assert len(llm_calls) == 1
    assert len(mock_server.requests_for("/wechat")) == 1

    # SQLite 中应只有一条记录，且摘要、标题、链接完整。
    records = storage.list_records()
    assert len(records) == 1
    assert records[0]["target_name"] == "测试目标"
    assert records[0]["url"] == mock_server.url("/page")
    assert records[0]["summary"] == first.summary
    assert records[0]["created_at"].endswith("+08:00") or "+" in records[0]["created_at"]

    # 推送正文应包含目标、标题、摘要与原文链接。
    wechat_payload = mock_server.requests_for("/wechat")[0].json()
    assert wechat_payload["msgtype"] == "markdown"
    content = wechat_payload["markdown"]["content"]
    assert "监控目标：测试目标" in content
    assert "测试标题" in content
    assert "Python 3.13 发布" in content
    assert mock_server.url("/page") in content

    # 第二次运行：内容哈希已存在，不应再调用模型或推送。
    second = scheduler.run_once(target)
    assert second.status == scheduler.STATUS_DUPLICATE
    assert second.ok is True
    assert second.record_id is None
    assert "内容" in second.detail
    assert len(llm_calls) == 1
    assert len(mock_server.requests_for("/wechat")) == 1
    assert len(storage.list_records()) == 1

    # 页面正文变化：应生成新摘要、新记录并再次推送。
    state["page"] = page_html(paragraphs=("第一段：Python 3.13 发布。", "第二段：新增了价格信息 19.45 元。"))
    third = scheduler.run_once(target)
    assert third.status == scheduler.STATUS_UPDATED
    assert third.record_id == 2
    assert len(llm_calls) == 2
    assert len(mock_server.requests_for("/wechat")) == 2
    assert len(storage.list_records()) == 2
    assert third.content_hash != first.content_hash


def test_llm_failure_falls_back_and_still_pushes(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """大模型 500 时应重试，最终降级为正文摘录，并继续入库与推送。"""

    install_common_routes(
        mock_server,
        llm=lambda record: json_response(
            {"error": {"message": "mock internal error"}}, status=500
        ),
    )
    monkeypatch.setattr(config, "settings", make_settings(mock_server, LLM_MAX_RETRIES="2"))
    target = make_target(mock_server)

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert "摘要（自动降级）" in result.summary
    assert result.summary.count("摘要（自动降级）") == 1
    assert "第一段：Python 3.13 发布。" in result.summary
    assert mock_server.url("/page") in result.summary
    assert result.notify["wechat_work"].status == "sent"
    # 首次 + 2 次重试 = 3 次请求。
    assert len(mock_server.requests_for("/v1/chat/completions")) == 3
    records = storage.list_records()
    assert len(records) == 1
    assert records[0]["summary"] == result.summary
    assert len(mock_server.requests_for("/wechat")) == 1


def test_llm_authentication_error_does_not_retry(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """401 属于不可重试错误，应立即降级而不是浪费时间重试。"""

    install_common_routes(
        mock_server,
        llm=lambda record: json_response(
            {"error": {"message": "invalid api key"}}, status=401
        ),
    )
    monkeypatch.setattr(config, "settings", make_settings(mock_server, LLM_MAX_RETRIES="3"))
    target = make_target(mock_server)

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert "摘要（自动降级）" in result.summary
    assert len(mock_server.requests_for("/v1/chat/completions")) == 1
    assert len(mock_server.requests_for("/wechat")) == 1


def test_invalid_url_is_isolated_and_it_does_not_record_or_push(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失效 URL（404）不能抛异常；结果应为 failed，且不调用模型、不推送、不入库。"""

    install_common_routes(mock_server)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server, url=mock_server.url("/missing"))

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_FAILED
    assert result.ok is False
    assert "抓取失败" in result.error
    assert "404" in result.error
    assert result.record_id is None
    assert result.notify == {}
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert len(mock_server.requests_for("/wechat")) == 0
    assert storage.count_records() == 0


def test_unreachable_url_is_isolated(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连接被拒绝时返回 failed 结果，而不是让调用方崩溃。"""

    # 通过先占用再释放端口，得到一个高概率无人监听的本地端口。
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings.from_env(
        {
            "HTTP_TIMEOUT": "1",
            "HTTP_MAX_RETRIES": "0",
            "HTTP_BACKOFF_SECONDS": "0",
        }
    )
    monkeypatch.setattr(config, "settings", settings)
    target = MonitorTarget(
        name="连接失败目标",
        url=f"http://127.0.0.1:{port}/page",
        interval_minutes=5,
        notify=[],
    )

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_FAILED
    assert "抓取失败" in result.error
    assert "连接失败" in result.error or "超时" in result.error
    assert storage.count_records() == 0


def test_empty_content_is_skipped(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """选择器与 body 都没有文本时跳过摘要和推送，并给出说明。"""

    empty_page = "<html><head><title>空页面</title></head><body><div class='content'></div></body></html>"
    install_common_routes(mock_server, page=lambda: empty_page)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server)

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_SKIPPED
    assert result.ok is True
    assert result.title == "空页面"
    assert "未提取到有效正文" in result.detail
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert len(mock_server.requests_for("/wechat")) == 0
    assert storage.count_records() == 0


def test_notify_empty_list_stores_without_pushing(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """notify: [] 表示只入库不推送。"""

    install_common_routes(mock_server)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server, notify=[])

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert result.notify == {}
    assert len(mock_server.requests_for("/wechat")) == 0
    assert len(mock_server.requests_for("/SCTtestkey.send")) == 0
    assert len(mock_server.requests_for("/pushplus")) == 0
    assert storage.count_records() == 1


def test_notify_none_uses_all_configured_channels(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """notify 省略（None）时跟随全局已配置渠道；未配置渠道不会被尝试。"""

    install_common_routes(mock_server)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server, notify=None)

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert set(result.notify) == {"wechat_work", "serverchan", "pushplus"}
    assert all(item.status == "sent" for item in result.notify.values())
    assert "email" not in result.notify
    assert len(mock_server.requests_for("/wechat")) == 1
    assert len(mock_server.requests_for("/SCTtestkey.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 1


def test_unconfigured_channels_are_skipped_and_record_is_kept(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式指定了未配置的渠道时应记为 skipped，不影响其他渠道和入库。"""

    install_common_routes(mock_server)
    settings = make_settings(mock_server, WECHAT_WORK_WEBHOOK="", PUSHPLUS_TOKEN="")
    monkeypatch.setattr(config, "settings", settings)
    target = make_target(mock_server, notify=["email", "wechat_work", "pushplus"])

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert result.notify["email"].status == "skipped"
    assert result.notify["wechat_work"].status == "skipped"
    assert result.notify["pushplus"].status == "skipped"
    assert storage.count_records() == 1


def test_channel_failure_isolated_and_record_still_saved(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一个渠道业务失败、另一个渠道成功时：记录必须保留，成功渠道不受影响。"""

    install_common_routes(
        mock_server,
        wechat=lambda record: json_response({"errcode": 93000, "errmsg": "invalid webhook"}),
        pushplus=lambda record: json_response({"code": 500, "msg": "pushplus error"}),
    )
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(
        mock_server,
        notify=["wechat_work", "serverchan", "pushplus"],
    )

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert result.record_id is not None
    assert result.notify["wechat_work"].status == "failed"
    assert result.notify["serverchan"].status == "sent"
    assert result.notify["pushplus"].status == "failed"
    assert len(mock_server.requests_for("/wechat")) == 1
    assert len(mock_server.requests_for("/SCTtestkey.send")) == 1
    assert len(mock_server.requests_for("/pushplus")) == 1
    assert storage.count_records() == 1

    # 内容已入库：再次执行不会因为推送失败而重复摘要/推送。
    again = scheduler.run_once(target)
    assert again.status == scheduler.STATUS_DUPLICATE
    assert len(mock_server.requests_for("/wechat")) == 1
    assert len(mock_server.requests_for("/SCTtestkey.send")) == 1


def test_missing_selectors_fall_back_to_page_body_and_title(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """选择器失效时 parser 优雅回退，流水线仍应正常工作。"""

    fallback_page = (
        "<html><head><title>回退标题</title></head><body>"
        "<nav>导航噪声</nav><p>正文第一段</p><p>正文第二段</p>"
        "</body></html>"
    )
    captured_prompts: list[str] = []

    def llm_handler(record: Any) -> MockResponse:
        captured_prompts.append(record.json()["messages"][0]["content"])
        return json_response(
            chat_completion(
                f"回退标题\n- 正文第一段\n- 正文第二段\n原文链接：{mock_server.url('/page')}"
            )
        )

    install_common_routes(
        mock_server, page=lambda: fallback_page, llm=llm_handler
    )
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(
        mock_server,
        title_selector=".missing-title",
        content_selector=".missing-content",
    )

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert result.title == "回退标题"
    assert captured_prompts
    assert "正文第一段" in captured_prompts[0]
    assert "正文第二段" in captured_prompts[0]
    assert "导航噪声" not in captured_prompts[0]
    assert storage.count_records() == 1


def test_missing_title_falls_back_to_target_name(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """页面完全没有 title/h1 时用目标名兜底，保证标题字段不为空。"""

    no_title_page = "<html><body><div class='content'><p>只有正文内容</p></div></body></html>"
    install_common_routes(mock_server, page=lambda: no_title_page)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server, name="兜底目标", title_selector=".no-title", content_selector=".content")

    result = scheduler.run_once(target)
    assert result.status == scheduler.STATUS_UPDATED
    assert result.title == "兜底目标"
    records = storage.list_records()
    assert records[0]["title"] == "兜底目标"


def test_run_all_once_isolates_failure_and_skips_disabled(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_all_once 应跳过暂停目标；一个目标失败后继续执行其他目标。"""

    install_common_routes(mock_server)
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    good = make_target(mock_server, name="正常目标")
    bad = make_target(mock_server, name="失败目标", url=mock_server.url("/missing"))
    paused = make_target(mock_server, name="暂停目标", enabled=False)

    results = scheduler.run_all_once([bad, good, paused])
    assert [item.target_name for item in results] == ["失败目标", "正常目标"]
    assert results[0].status == scheduler.STATUS_FAILED
    assert results[1].status == scheduler.STATUS_UPDATED
    assert len(storage.list_records()) == 1
    assert storage.list_records()[0]["target_name"] == "正常目标"


def test_run_once_accepts_target_name_and_mapping(
    mock_server: MockWebServer,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_once 支持目标对象、目标名称与字典三种调用方式。"""

    install_common_routes(mock_server)
    mock_server.add_route(
        "/page2",
        lambda record: text_response(page_html(title="第二页")),
    )
    monkeypatch.setattr(config, "settings", make_settings(mock_server))
    target = make_target(mock_server, name="按名称查找")
    config.save_monitors([target])

    by_name = scheduler.run_once("按名称查找")
    assert by_name.status == scheduler.STATUS_UPDATED
    by_mapping = scheduler.run_once(
        {
            "name": "按字典传入",
            "url": mock_server.url("/page2"),
            "title_selector": "h1",
            "content_selector": ".content",
            "interval_minutes": 5,
            "notify": ["wechat_work"],
        }
    )
    assert by_mapping.status == scheduler.STATUS_UPDATED
    assert len(storage.list_records()) == 2

    missing = scheduler.run_once("不存在的目标")
    assert missing.status == scheduler.STATUS_FAILED
    assert "配置无效" in missing.error or "未找到" in missing.error


# ---------------------------------------------------------------------------
# 调度器注册
# ---------------------------------------------------------------------------


def test_register_jobs_only_for_enabled_targets(mock_server: MockWebServer) -> None:
    """只有一个启用目标时只注册一个 IntervalTrigger，且启动即执行。"""

    aps = BlockingScheduler(timezone="UTC")
    targets = [
        make_target(mock_server, name="启用目标", interval_minutes=5),
        make_target(mock_server, name="暂停目标", enabled=False, interval_minutes=10),
    ]
    monitor_scheduler = scheduler.MonitorScheduler(
        targets, run_on_startup=True, scheduler=aps
    )
    monitor_scheduler.register_jobs()

    jobs = aps.get_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == "monitor:启用目标"
    assert job.trigger.interval == timedelta(minutes=5)
    assert job.next_run_time is not None
    assert job.next_run_time <= datetime.now(timezone.utc) + timedelta(seconds=3)
    # 重复注册不应产生重复任务。
    monitor_scheduler.register_jobs()
    assert len(aps.get_jobs()) == 1


def test_skip_startup_run_waits_for_interval(mock_server: MockWebServer) -> None:
    """run_on_startup=False 时首次触发时间应在间隔之后。"""

    aps = BlockingScheduler(timezone="UTC")
    monitor_scheduler = scheduler.MonitorScheduler(
        [make_target(mock_server, name="延迟目标", interval_minutes=10)],
        run_on_startup=False,
        scheduler=aps,
    )
    monitor_scheduler.register_jobs()
    job = aps.get_jobs()[0]
    now = datetime.now(timezone.utc)
    assert job.trigger.interval == timedelta(minutes=10)
    next_fire = job.trigger.get_next_fire_time(None, now)
    assert next_fire > now + timedelta(minutes=8)
    assert next_fire <= now + timedelta(minutes=12)


def test_start_without_enabled_targets_raises_config_error(
    mock_server: MockWebServer,
) -> None:
    """没有启用目标时 start() 应给出清晰错误，而不是空转或崩溃。"""

    aps = BlockingScheduler(timezone="UTC")
    monitor_scheduler = scheduler.MonitorScheduler(
        [make_target(mock_server, name="暂停目标", enabled=False)],
        scheduler=aps,
    )
    with pytest.raises(ConfigError, match="没有启用"):
        monitor_scheduler.start()


def test_scheduler_rejects_duplicate_target_names(mock_server: MockWebServer) -> None:
    """手工构造的重名目标应在创建调度器时被拒绝。"""

    targets = [
        make_target(mock_server, name="重复"),
        make_target(mock_server, name="重复", url=mock_server.url("/page2")),
    ]
    with pytest.raises(ConfigError, match="重复"):
        scheduler.MonitorScheduler(targets, scheduler=BlockingScheduler(timezone="UTC"))
