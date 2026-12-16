"""main.py 的命令行集成测试：--once 与配置错误处理。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import pytest

import config
import main as main_module
from config import MonitorTarget, Settings
from core import storage
from tests.mock_services import (
    MockResponse,
    MockWebServer,
    chat_completion,
    json_response,
    text_response,
)


def build_page(title: str = "命令行测试", paragraphs: tuple[str, ...] = ("第一段：测试正文。", "第二段：更多内容。")) -> str:
    """构造测试页面。"""

    body = "".join(f"<p>{text}</p>" for text in paragraphs)
    return (
        "<html><head><title>页面标题</title></head><body>"
        f"<h1>{title}</h1><div class='content'>{body}</div>"
        "</body></html>"
    )


def build_settings(server: MockWebServer, **overrides: str) -> Settings:
    """构造指向本地 Mock 服务的配置；默认启用大模型与企业微信。"""

    env = {
        "LLM_BASE_URL": server.url("/v1"),
        "LLM_API_KEY": "test-key",
        "LLM_MODEL": "mock-model",
        "LLM_TIMEOUT": "5",
        "LLM_MAX_RETRIES": "1",
        "LLM_RETRY_BASE_SECONDS": "0",
        "HTTP_TIMEOUT": "5",
        "HTTP_MAX_RETRIES": "1",
        "HTTP_BACKOFF_SECONDS": "0",
        "WECHAT_WORK_WEBHOOK": server.url("/wechat"),
        "LOG_FILE": "",
    }
    env.update(overrides)
    return Settings.from_env(env)


def install_routes(
    server: MockWebServer,
    *,
    llm: Callable[[Any], MockResponse] | None = None,
    page: Callable[[], str] | None = None,
) -> None:
    """注册命令行测试所需的本地服务路由。"""

    server.add_route("/page", lambda record: text_response((page or build_page)()))
    server.add_route(
        "/v1/chat/completions",
        llm
        or (
            lambda record: json_response(
                chat_completion(
                    f"命令行测试\n- 第一要点\n- 第二要点\n原文链接：{server.url('/page')}"
                )
            )
        ),
    )
    server.add_route(
        "/wechat", lambda record: json_response({"errcode": 0, "errmsg": "ok"})
    )


@pytest.fixture
def cli_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Path:
    """隔离数据库、监控配置与日志初始化，返回 monitors.yaml 路径。"""

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "monitor.db")
    monitors_path = tmp_path / "monitors.yaml"
    monkeypatch.setattr(config, "MONITORS_FILE", monitors_path)
    # 测试只关心 CLI 行为，不安装真实日志文件处理器；捕获输出即可。
    monkeypatch.setattr(config, "setup_logging", lambda *args, **kwargs: None)
    return monitors_path


@pytest.fixture
def mock_server() -> Any:
    """启动本地 Mock 服务，测试结束后关闭。"""

    with MockWebServer() as server:
        yield server


def save_cli_targets(monitors_path: Path, targets: list[MonitorTarget]) -> None:
    """把目标写入临时 monitors.yaml。"""

    config.save_monitors(targets, monitors_path)


def make_cli_target(server: MockWebServer, **overrides: Any) -> MonitorTarget:
    """构造命令行测试目标。"""

    values: dict[str, Any] = {
        "name": "命令行目标",
        "url": server.url("/page"),
        "title_selector": "h1",
        "content_selector": ".content",
        "interval_minutes": 5,
        "enabled": True,
        "notify": ["wechat_work"],
    }
    values.update(overrides)
    return MonitorTarget(**values)


def test_main_once_end_to_end_and_dedup(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """python main.py --once：完成抓取、摘要、入库、推送；再次执行不重复推送。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    save_cli_targets(cli_env, [make_cli_target(mock_server)])

    code = main_module.main(["--once"])
    output = capsys.readouterr()
    assert code == 0
    assert "本轮完成" in output.out
    assert "已更新" in output.out
    assert "命令行目标" in output.out
    assert "推送：wechat_work=sent" in output.out
    assert len(storage.list_records()) == 1
    assert len(mock_server.requests_for("/v1/chat/completions")) == 1
    assert len(mock_server.requests_for("/wechat")) == 1
    assert "Traceback" not in output.err

    # 第二次执行：哈希去重生效，不应再次调用模型或推送。
    code_again = main_module.main(["--once"])
    output_again = capsys.readouterr()
    assert code_again == 0
    assert "内容未变化" in output_again.out
    assert "本轮完成" in output_again.out
    assert len(storage.list_records()) == 1
    assert len(mock_server.requests_for("/v1/chat/completions")) == 1
    assert len(mock_server.requests_for("/wechat")) == 1
    assert "Traceback" not in output_again.err


def test_main_once_invalid_url_does_not_crash(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """失效 URL 时命令正常结束（返回 0），输出失败摘要并记录日志，不出现 Traceback。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    save_cli_targets(
        cli_env,
        [make_cli_target(mock_server, url=mock_server.url("/missing"))],
    )

    code = main_module.main(["--once"])
    output = capsys.readouterr()
    assert code == 0
    assert "失败" in output.out
    assert "抓取失败" in output.out
    assert "404" in output.out
    assert "本轮完成" in output.out
    assert "Traceback" not in output.err
    assert "Traceback" not in output.out
    assert storage.count_records() == 0
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert len(mock_server.requests_for("/wechat")) == 0


def test_main_once_with_llm_down_uses_fallback(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """大模型接口故障时--once仍成功入库与推送，摘要为正文摘录。"""

    install_routes(
        mock_server,
        llm=lambda record: json_response(
            {"error": {"message": "service unavailable"}}, status=503
        ),
    )
    monkeypatch.setattr(config, "settings", build_settings(mock_server, LLM_MAX_RETRIES="1"))
    save_cli_targets(cli_env, [make_cli_target(mock_server)])

    code = main_module.main(["--once"])
    output = capsys.readouterr()
    assert code == 0
    assert "已更新" in output.out
    assert "推送：wechat_work=sent" in output.out
    records = storage.list_records()
    assert len(records) == 1
    assert "摘要（自动降级）" in records[0]["summary"]
    assert "第一段：测试正文。" in records[0]["summary"]
    assert len(mock_server.requests_for("/v1/chat/completions")) == 2
    assert len(mock_server.requests_for("/wechat")) == 1


def test_main_check_does_not_fetch(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--check 只做自检，不访问目标页面。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    save_cli_targets(cli_env, [make_cli_target(mock_server)])

    code = main_module.main(["--check"])
    output = capsys.readouterr()
    assert code == 0
    assert "基础检查" in output.out
    assert "网页监控" in output.out
    assert len(mock_server.requests_for("/page")) == 0
    assert len(mock_server.requests_for("/v1/chat/completions")) == 0
    assert storage.count_records() == 0


def test_main_invalid_yaml_returns_one_with_clear_message(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """monitors.yaml 语法错误时给出明确提示并返回 1，不输出堆栈。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    cli_env.write_text("targets: [\n  - broken\n", encoding="utf-8")

    code = main_module.main(["--once"])
    output = capsys.readouterr()
    assert code == 1
    assert "monitors.yaml" in output.out
    assert "YAML" in output.out
    assert "Traceback" not in output.out
    assert "Traceback" not in output.err


def test_main_no_enabled_targets_returns_one(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """没有启用目标时--once给出错误提示并返回 1。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    save_cli_targets(cli_env, [make_cli_target(mock_server, enabled=False)])

    code = main_module.main(["--once"])
    output = capsys.readouterr()
    assert code == 1
    assert "没有启用" in output.out
    assert storage.count_records() == 0


def test_main_once_target_flag_runs_paused_target(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """显式 --target 时允许手动执行暂停目标，方便排查选择器或配置。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    save_cli_targets(
        cli_env,
        [
            make_cli_target(mock_server, name="暂停目标", enabled=False),
            make_cli_target(mock_server, name="启用目标"),
        ],
    )

    code = main_module.main(["--once", "--target", "暂停目标"])
    output = capsys.readouterr()
    assert code == 0
    assert "已更新" in output.out
    records = storage.list_records()
    assert len(records) == 1
    assert records[0]["target_name"] == "暂停目标"


def test_main_once_unknown_target_returns_one(
    mock_server: MockWebServer,
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--target 指定不存在的目标时给出可用列表。"""

    install_routes(mock_server)
    monkeypatch.setattr(config, "settings", build_settings(mock_server))
    save_cli_targets(cli_env, [make_cli_target(mock_server)])

    code = main_module.main(["--once", "--target", "不存在"])
    output = capsys.readouterr()
    assert code == 1
    assert "未找到监控目标" in output.out
    assert "命令行目标" in output.out
