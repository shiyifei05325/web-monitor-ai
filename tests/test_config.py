"""config.py 的单元测试：环境变量解析、校验与 YAML 读写。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import config
from config import ConfigError, MonitorTarget, Settings


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_settings_from_env_parses_values_and_defaults() -> None:
    """环境变量应被正确解析，未填写的项回退到默认值。"""

    env = {
        "LLM_BASE_URL": "https://api.deepseek.com/v1/",
        "LLM_API_KEY": "sk-test-key",
        "LLM_MODEL": "deepseek-chat",
        "LLM_TIMEOUT": "45",
        "LLM_MAX_RETRIES": "4",
        "LLM_TEMPERATURE": "0.1",
        "LLM_MAX_TOKENS": "256",
        "LLM_MAX_CONTENT_CHARS": "3000",
        "HTTP_TIMEOUT": "12.5",
        "HTTP_MAX_RETRIES": "2",
        "HTTP_BACKOFF_SECONDS": "0.2",
        "HTTP_BACKOFF_MAX_SECONDS": "3",
        "HTTP_MAX_BYTES": "2048",
        "SMTP_HOST": "smtp.qq.com",
        "SMTP_PORT": "587",
        "SMTP_USER": "sender@qq.com",
        "SMTP_PASSWORD": "auth-code",
        "EMAIL_TO": "a@example.com,b@example.com;c@example.com",
        "SMTP_USE_SSL": "false",
        "SMTP_USE_TLS": "true",
        "WECHAT_WORK_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
        "SERVERCHAN_KEY": "SCTtest",
        "PUSHPLUS_TOKEN": "push-token",
        "PUSHPLUS_TOPIC": "group-1",
        "RUN_ON_STARTUP": "false",
        "TIMEZONE": "Asia/Shanghai",
        "LOG_LEVEL": "debug",
        "USER_AGENT": "TestAgent/1.0",
    }
    settings = Settings.from_env(env)

    assert settings.llm_base_url == "https://api.deepseek.com/v1"
    assert settings.llm_api_key == "sk-test-key"
    assert settings.llm_model == "deepseek-chat"
    assert settings.llm_timeout == 45
    assert settings.llm_max_retries == 4
    assert settings.llm_temperature == 0.1
    assert settings.llm_max_tokens == 256
    assert settings.llm_max_content_chars == 3000
    assert settings.http_timeout == 12.5
    assert settings.http_max_retries == 2
    assert settings.http_backoff_seconds == 0.2
    assert settings.http_backoff_max_seconds == 3
    assert settings.http_max_bytes == 2048
    assert settings.smtp_host == "smtp.qq.com"
    assert settings.smtp_port == 587
    assert settings.smtp_from == "sender@qq.com"
    assert settings.smtp_use_ssl is False
    assert settings.smtp_use_tls is True
    assert settings.email_recipients == [
        "a@example.com",
        "b@example.com",
        "c@example.com",
    ]
    assert settings.wechat_work_webhook.endswith("key=test")
    assert settings.serverchan_key == "SCTtest"
    assert settings.pushplus_token == "push-token"
    assert settings.pushplus_topic == "group-1"
    assert settings.run_on_startup is False
    assert settings.timezone == "Asia/Shanghai"
    assert settings.log_level == "DEBUG"
    assert settings.user_agent == "TestAgent/1.0"


def test_settings_invalid_numbers_fall_back_to_defaults() -> None:
    """非法数字、负数、布尔字符串不应该让导入阶段崩溃。"""

    env = {
        "LLM_TIMEOUT": "abc",
        "LLM_MAX_RETRIES": "-1",
        "LLM_TEMPERATURE": "nan",
        "HTTP_MAX_RETRIES": "many",
        "HTTP_MAX_BYTES": "10",
        "SMTP_PORT": "not-a-port",
        "RUN_ON_STARTUP": "maybe",
    }
    settings = Settings.from_env(env)

    assert settings.llm_timeout == 60.0
    assert settings.llm_max_retries == 2
    assert settings.llm_temperature == 0.2
    assert settings.http_max_retries == 3
    assert settings.http_max_bytes == 5 * 1024 * 1024
    assert settings.smtp_port == 465
    assert settings.run_on_startup is True


def test_email_from_falls_back_to_smtp_user() -> None:
    settings = Settings.from_env(
        {"SMTP_USER": "sender@qq.com", "SMTP_PASSWORD": "code", "EMAIL_TO": "a@b.com"}
    )
    assert settings.smtp_from == "sender@qq.com"
    assert settings.email_from == "sender@qq.com"

    explicit = Settings.from_env({"SMTP_USER": "sender@qq.com", "SMTP_FROM": "robot@qq.com"})
    assert explicit.email_from == "robot@qq.com"


def test_configured_channels_and_check() -> None:
    """check() 应根据已配置情况返回缺失项，而不是抛出异常。"""

    empty = Settings.from_env({})
    assert empty.configured_channels() == []
    missing = empty.check()
    assert "LLM_BASE_URL" in missing
    assert "LLM_API_KEY" in missing
    assert "LLM_MODEL" in missing
    assert any("推送渠道" in item for item in missing)

    llm_only = Settings.from_env(
        {
            "LLM_BASE_URL": "https://example.com/v1",
            "LLM_API_KEY": "key",
            "LLM_MODEL": "model",
        }
    )
    assert llm_only.llm_configured is True
    assert llm_only.check() == [
        "至少一个推送渠道（email / wechat_work / serverchan / pushplus）"
    ]

    partial_smtp = Settings.from_env({"SMTP_HOST": "smtp.qq.com"})
    assert any("SMTP 配置不完整" in item for item in partial_smtp.check())

    full = Settings.from_env(
        {
            "LLM_BASE_URL": "https://example.com/v1",
            "LLM_API_KEY": "key",
            "LLM_MODEL": "model",
            "SMTP_HOST": "smtp.qq.com",
            "SMTP_USER": "sender@qq.com",
            "SMTP_PASSWORD": "code",
            "EMAIL_TO": "a@b.com",
            "WECHAT_WORK_WEBHOOK": "https://example.com/hook",
        }
    )
    assert full.configured_channels() == ["email", "wechat_work"]
    assert full.check() == []


def test_describe_never_exposes_secrets() -> None:
    settings = Settings.from_env(
        {
            "LLM_BASE_URL": "https://example.com/v1",
            "LLM_API_KEY": "super-secret-key",
            "LLM_MODEL": "model",
            "SMTP_HOST": "smtp.qq.com",
            "SMTP_USER": "sender@qq.com",
            "SMTP_PASSWORD": "super-secret-password",
            "EMAIL_TO": "a@b.com",
            "WECHAT_WORK_WEBHOOK": "https://example.com/hook?key=super-secret",
            "SERVERCHAN_KEY": "SCTsuper-secret",
            "PUSHPLUS_TOKEN": "push-super-secret",
        }
    )
    text = str(settings.describe())
    for secret in (
        "super-secret-key",
        "super-secret-password",
        "SCTsuper-secret",
        "push-super-secret",
        "key=super-secret",
    ):
        assert secret not in text
    assert settings.describe()["大模型"]["api_key"] == "已配置"


def test_log_path_resolves_relative_to_project() -> None:
    assert Settings.from_env({}).log_path == config.LOG_FILE
    relative = Settings.from_env({"LOG_FILE": "logs/custom.log"})
    assert relative.log_path == config.BASE_DIR / "logs" / "custom.log"
    absolute = Settings.from_env({"LOG_FILE": str(config.BASE_DIR / "x.log")})
    assert absolute.log_path == config.BASE_DIR / "x.log"


# ---------------------------------------------------------------------------
# MonitorTarget
# ---------------------------------------------------------------------------


def test_target_normalizes_fields() -> None:
    target = MonitorTarget(
        name="  测试目标  ",
        url=" https://example.com/page ",
        title_selector="  h1 ",
        content_selector=" .body ",
        interval_minutes="15",
        notify=["email", "EMAIL", " wechat_work "],
        headers={"X-Test": " 1 ", "User-Agent": "custom"},
    )
    assert target.name == "测试目标"
    assert target.url == "https://example.com/page"
    assert target.title_selector == "h1"
    assert target.content_selector == ".body"
    assert target.interval_minutes == 15
    assert target.notify == ["email", "wechat_work"]
    assert target.headers == {"X-Test": " 1 ", "User-Agent": "custom"}


def test_target_notify_semantics_and_to_dict() -> None:
    follow_global = MonitorTarget(name="a", url="https://example.com")
    assert follow_global.notify is None
    payload = follow_global.to_dict()
    assert "notify" not in payload
    assert payload["interval_minutes"] == 30

    no_push = MonitorTarget(name="b", url="https://example.com", notify=[])
    assert no_push.notify == []
    assert no_push.to_dict()["notify"] == []

    explicit = MonitorTarget(
        name="c",
        url="https://example.com",
        interval_minutes=1.5,
        notify="email,pushplus",
        headers={"Referer": "https://example.com"},
    )
    data = explicit.to_dict()
    assert data["notify"] == ["email", "pushplus"]
    assert data["interval_minutes"] == 1.5
    assert data["headers"] == {"Referer": "https://example.com"}


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": "", "url": "https://example.com"}, "name"),
        ({"name": "a", "url": ""}, "url"),
        ({"name": "a", "url": "ftp://example.com"}, "url"),
        ({"name": "a", "url": "https://exa mple.com"}, "url"),
        ({"name": "a", "url": "https://example.com", "interval_minutes": 0}, "interval_minutes"),
        ({"name": "a", "url": "https://example.com", "interval_minutes": True}, "interval_minutes"),
        ({"name": "a", "url": "https://example.com", "enabled": "yes"}, "enabled"),
        ({"name": "a", "url": "https://example.com", "notify": ["sms"]}, "推送渠道"),
        ({"name": "a", "url": "https://example.com", "headers": {"X": 1}}, "请求头"),
    ],
)
def test_target_rejects_invalid_configuration(kwargs: dict, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        MonitorTarget(**kwargs)


def test_target_from_dict_ignores_unknown_fields() -> None:
    target = MonitorTarget.from_dict(
        {
            "name": "from-dict",
            "url": "https://example.com",
            "title_selector": None,
            "unknown": "ignored",
        }
    )
    assert target.title_selector == ""
    assert target.enabled is True


# ---------------------------------------------------------------------------
# YAML 读写
# ---------------------------------------------------------------------------


def _write_yaml(path: Path, payload: object) -> None:
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")


def test_load_monitors_valid_file(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    _write_yaml(
        path,
        {
            "targets": [
                {
                    "name": "新闻",
                    "url": "https://example.com/news",
                    "title_selector": "h1",
                    "content_selector": ".content",
                    "interval_minutes": 15,
                    "enabled": True,
                    "notify": ["email"],
                },
                {
                    "name": "暂停的目标",
                    "url": "https://example.com/other",
                    "interval_minutes": 60,
                    "enabled": False,
                },
            ]
        },
    )

    targets = config.load_monitors(path)
    assert [target.name for target in targets] == ["新闻", "暂停的目标"]
    assert targets[0].notify == ["email"]
    assert targets[0].interval_minutes == 15
    assert targets[1].enabled is False
    assert targets[1].notify is None


def test_load_monitors_accepts_top_level_list(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    _write_yaml(
        path,
        [{"name": "列表格式", "url": "https://example.com", "interval_minutes": 5}],
    )
    targets = config.load_monitors(path)
    assert len(targets) == 1
    assert targets[0].interval_minutes == 5


def test_load_monitors_skips_invalid_and_duplicate_targets(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    _write_yaml(
        path,
        {
            "targets": [
                {"name": "有效", "url": "https://example.com", "interval_minutes": 5},
                {"name": "无 URL"},
                {"name": "有效", "url": "https://example.com/dup", "interval_minutes": 5},
                {"name": "坏间隔", "url": "https://example.com", "interval_minutes": -1},
            ]
        },
    )
    targets = config.load_monitors(path)
    assert [target.name for target in targets] == ["有效"]


def test_load_monitors_rejects_broken_yaml(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    path.write_text("targets: [\n  - name: broken\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML"):
        config.load_monitors(path)


def test_load_monitors_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="未找到"):
        config.load_monitors(tmp_path / "missing.yaml")


def test_load_monitors_rejects_non_list_targets(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    _write_yaml(path, {"targets": "not-a-list"})
    with pytest.raises(ConfigError, match="列表"):
        config.load_monitors(path)


def test_save_add_toggle_and_remove_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    first = MonitorTarget(
        name="第一",
        url="https://example.com/1",
        title_selector="h1",
        content_selector="main",
        interval_minutes=10,
        notify=["email", "serverchan"],
    )
    second = MonitorTarget(
        name="第二",
        url="https://example.com/2",
        interval_minutes=0.5,
        enabled=False,
        notify=[],
        headers={"X-Token": "abc"},
    )
    config.save_monitors([first, second], path)

    # 文件应是可读的 YAML，且包含说明性注释。
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# 监控目标配置")
    loaded = config.load_monitors(path)
    assert [target.name for target in loaded] == ["第一", "第二"]
    assert loaded[1].notify == []
    assert loaded[1].headers == {"X-Token": "abc"}
    assert loaded[1].interval_minutes == 0.5

    third = MonitorTarget(name="第三", url="https://example.com/3", notify=None)
    config.add_monitor(third, path)
    assert [target.name for target in config.load_monitors(path)] == ["第一", "第二", "第三"]

    with pytest.raises(ConfigError, match="同名"):
        config.add_monitor(MonitorTarget(name="第三", url="https://example.com/x"), path)

    updated = config.set_monitor_enabled("第二", True, path)
    assert updated.enabled is True
    assert config.load_monitors(path)[1].enabled is True

    removed = config.remove_monitor("第一", path)
    assert removed.name == "第一"
    assert [target.name for target in config.load_monitors(path)] == ["第二", "第三"]

    with pytest.raises(ConfigError, match="未找到"):
        config.set_monitor_enabled("不存在", True, path)
    with pytest.raises(ConfigError, match="未找到"):
        config.remove_monitor("不存在", path)


def test_save_monitors_rejects_duplicate_names(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    duplicates = [
        MonitorTarget(name="同名", url="https://example.com/1"),
        MonitorTarget(name="同名", url="https://example.com/2"),
    ]
    with pytest.raises(ConfigError, match="重复"):
        config.save_monitors(duplicates, path)
    assert not path.exists()


def test_save_monitors_leaves_no_temporary_file(tmp_path: Path) -> None:
    path = tmp_path / "monitors.yaml"
    config.save_monitors(
        [MonitorTarget(name="原子写入", url="https://example.com")],
        path,
    )
    leftovers = list(tmp_path.glob(".monitors-*.tmp"))
    assert leftovers == []
    assert path.exists()


def test_load_real_project_monitors() -> None:
    """仓库自带的示例配置必须始终可解析且包含至少 3 个可用目标。"""

    targets = config.load_monitors()
    assert len(targets) >= 3
    for target in targets:
        assert target.url.startswith(("http://", "https://"))
        assert target.interval_minutes > 0
        assert target.title_selector
        assert target.content_selector
