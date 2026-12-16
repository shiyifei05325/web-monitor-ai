"""配置加载与监控目标管理模块。

职责：
1. 读取项目根目录下的 ``.env``，把环境变量转换成强类型的 :class:`Settings`；
2. 读取、校验、保存 ``monitors.yaml`` 中的监控目标；
3. 提供日志初始化函数，供 ``main.py`` 与 ``app.py`` 共用；
4. 暴露项目路径常量，保证无论从哪个工作目录启动，数据都写在项目内部。
"""

from __future__ import annotations

import logging
import logging.handlers
import math
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

import yaml
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "monitor.db"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "monitor.log"
MONITORS_FILE = BASE_DIR / "monitors.yaml"
ENV_FILE = BASE_DIR / ".env"

# 导入配置即确保数据与日志目录存在，避免首次运行时因目录缺失而失败。
# 使用 exist_ok=True 保证重复导入、并发启动都是幂等的。
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 允许出现在 notify 列表中的渠道名称（与 notifier.py 保持一致）。
SUPPORTED_CHANNELS: tuple[str, ...] = (
    "email",
    "wechat_work",
    "serverchan",
    "pushplus",
)

CHANNEL_LABELS: dict[str, str] = {
    "email": "邮件（SMTP）",
    "wechat_work": "企业微信群机器人",
    "serverchan": "Server酱",
    "pushplus": "PushPlus",
}

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

logger = logging.getLogger(__name__)

# 项目根目录下的 .env 只作为默认值来源；进程环境变量优先级更高。
load_dotenv(ENV_FILE, override=False)


class ConfigError(Exception):
    """配置缺失、格式错误或写入失败时抛出的统一异常。"""


# ---------------------------------------------------------------------------
# 环境变量解析辅助函数
# ---------------------------------------------------------------------------


def _get(env: Mapping[str, str], name: str, default: str = "") -> str:
    """读取字符串环境变量，并去掉首尾空白。"""

    value = env.get(name)
    if value is None:
        return default
    return value.strip()


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    """解析布尔环境变量；无法识别时记录警告并回退到默认值。"""

    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "no", "n", "off"}:
        return False
    logger.warning("环境变量 %s=%r 不是合法布尔值，使用默认值 %s", name, raw, default)
    return default


def _env_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int | None = None,
) -> int:
    """解析整数环境变量；非法值记录警告并回退到默认值。"""

    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("环境变量 %s=%r 不是合法整数，使用默认值 %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning(
            "环境变量 %s=%r 小于最小值 %s，使用默认值 %s", name, raw, minimum, default
        )
        return default
    return value


def _env_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: float | None = None,
) -> float:
    """解析浮点数环境变量；非法值记录警告并回退到默认值。"""

    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning("环境变量 %s=%r 不是合法数字，使用默认值 %s", name, raw, default)
        return default
    if not math.isfinite(value):
        logger.warning("环境变量 %s=%r 不是有限数字，使用默认值 %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning(
            "环境变量 %s=%r 小于最小值 %s，使用默认值 %s", name, raw, minimum, default
        )
        return default
    return value


def _env_url(env: Mapping[str, str], name: str, default: str = "") -> str:
    """读取 URL 类环境变量，去掉末尾多余的斜杠。"""

    return _get(env, name, default).rstrip("/")


# ---------------------------------------------------------------------------
# 运行配置
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    """项目运行配置。

    所有字段都可以通过同名大写环境变量覆盖，默认值保证项目在仅填写部分
    配置时仍能以“降级模式”启动：没有大模型时使用正文摘录，没有推送渠道
    时只入库不推送。
    """

    # 大模型（OpenAI 兼容接口）
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout: float = 60.0
    llm_max_retries: int = 2
    llm_temperature: float = 0.2
    llm_max_tokens: int = 512
    llm_max_content_chars: int = 6000
    llm_retry_base_seconds: float = 1.0

    # 邮件（SMTP）
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    email_to: str = ""
    smtp_use_ssl: bool = True
    smtp_use_tls: bool = False
    smtp_timeout: float = 20.0
    email_subject_prefix: str = "【网页监控】"

    # 微信 / 免费推送渠道
    wechat_work_webhook: str = ""
    serverchan_key: str = ""
    serverchan_api_base: str = "https://sctapi.ftqq.com"
    pushplus_token: str = ""
    pushplus_api_url: str = "https://www.pushplus.plus/send"
    pushplus_template: str = "markdown"
    pushplus_topic: str = ""

    # 网页抓取
    http_timeout: float = 20.0
    http_max_retries: int = 3
    http_backoff_seconds: float = 0.8
    http_backoff_max_seconds: float = 12.0
    http_max_bytes: int = 5 * 1024 * 1024
    user_agent: str = DEFAULT_USER_AGENT

    # 运行与日志
    log_level: str = "INFO"
    log_file: str = ""
    timezone: str = ""
    run_on_startup: bool = True

    # ---- 从环境变量构造 -------------------------------------------------

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        """从映射（默认 ``os.environ``）创建配置对象。

        显式传入 ``environ`` 可以避免测试受到本机 ``.env`` 的干扰。
        """

        env = os.environ if environ is None else environ
        smtp_user = _get(env, "SMTP_USER")
        smtp_from = _get(env, "SMTP_FROM") or smtp_user
        return cls(
            llm_base_url=_env_url(env, "LLM_BASE_URL"),
            llm_api_key=_get(env, "LLM_API_KEY"),
            llm_model=_get(env, "LLM_MODEL"),
            llm_timeout=_env_float(env, "LLM_TIMEOUT", 60.0, minimum=1.0),
            llm_max_retries=_env_int(env, "LLM_MAX_RETRIES", 2, minimum=0),
            llm_temperature=_env_float(env, "LLM_TEMPERATURE", 0.2, minimum=0.0),
            llm_max_tokens=_env_int(env, "LLM_MAX_TOKENS", 512, minimum=16),
            llm_max_content_chars=_env_int(
                env, "LLM_MAX_CONTENT_CHARS", 6000, minimum=200
            ),
            llm_retry_base_seconds=_env_float(
                env, "LLM_RETRY_BASE_SECONDS", 1.0, minimum=0.0
            ),
            smtp_host=_get(env, "SMTP_HOST"),
            smtp_port=_env_int(env, "SMTP_PORT", 465, minimum=1),
            smtp_user=smtp_user,
            smtp_password=_get(env, "SMTP_PASSWORD"),
            smtp_from=smtp_from,
            email_to=_get(env, "EMAIL_TO"),
            smtp_use_ssl=_env_bool(env, "SMTP_USE_SSL", True),
            smtp_use_tls=_env_bool(env, "SMTP_USE_TLS", False),
            smtp_timeout=_env_float(env, "SMTP_TIMEOUT", 20.0, minimum=1.0),
            email_subject_prefix=_get(env, "EMAIL_SUBJECT_PREFIX", "【网页监控】"),
            wechat_work_webhook=_get(env, "WECHAT_WORK_WEBHOOK"),
            serverchan_key=_get(env, "SERVERCHAN_KEY"),
            serverchan_api_base=_env_url(
                env, "SERVERCHAN_API_BASE", "https://sctapi.ftqq.com"
            ),
            pushplus_token=_get(env, "PUSHPLUS_TOKEN"),
            pushplus_api_url=_env_url(
                env, "PUSHPLUS_API_URL", "https://www.pushplus.plus/send"
            ),
            pushplus_template=_get(env, "PUSHPLUS_TEMPLATE", "markdown") or "markdown",
            pushplus_topic=_get(env, "PUSHPLUS_TOPIC"),
            http_timeout=_env_float(env, "HTTP_TIMEOUT", 20.0, minimum=1.0),
            http_max_retries=_env_int(env, "HTTP_MAX_RETRIES", 3, minimum=0),
            http_backoff_seconds=_env_float(
                env, "HTTP_BACKOFF_SECONDS", 0.8, minimum=0.0
            ),
            http_backoff_max_seconds=_env_float(
                env, "HTTP_BACKOFF_MAX_SECONDS", 12.0, minimum=0.0
            ),
            http_max_bytes=_env_int(env, "HTTP_MAX_BYTES", 5 * 1024 * 1024, minimum=1024),
            user_agent=_get(env, "USER_AGENT", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
            log_level=_get(env, "LOG_LEVEL", "INFO").upper() or "INFO",
            log_file=_get(env, "LOG_FILE"),
            timezone=_get(env, "TIMEZONE"),
            run_on_startup=_env_bool(env, "RUN_ON_STARTUP", True),
        )

    # ---- 配置状态 -------------------------------------------------------

    @property
    def llm_configured(self) -> bool:
        """大模型的三个关键参数是否齐全。"""

        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)

    @property
    def email_recipients(self) -> list[str]:
        """把 EMAIL_TO 拆成去重后的收件人列表，支持逗号、分号与换行。"""

        normalized = self.email_to.replace(";", ",").replace("\n", ",")
        recipients: list[str] = []
        for item in normalized.split(","):
            address = item.strip()
            if address and address not in recipients:
                recipients.append(address)
        return recipients

    @property
    def email_from(self) -> str:
        """发件人地址；未单独配置 SMTP_FROM 时使用 SMTP_USER。"""

        return self.smtp_from or self.smtp_user

    @property
    def email_configured(self) -> bool:
        """邮件渠道是否具备发送所需的最小配置集合。"""

        return bool(
            self.smtp_host
            and self.email_from
            and self.smtp_user
            and self.smtp_password
            and self.email_recipients
        )

    @property
    def smtp_partially_configured(self) -> bool:
        """SMTP 是否处于“填了一半”的状态，用于给出更准确的提示。"""

        any_smtp_value = any(
            [
                self.smtp_host,
                self.smtp_user,
                self.smtp_password,
                self.smtp_from,
                self.email_to,
            ]
        )
        return bool(any_smtp_value and not self.email_configured)

    def configured_channels(self) -> list[str]:
        """返回当前已完整配置、可以使用的推送渠道。"""

        channels: list[str] = []
        if self.email_configured:
            channels.append("email")
        if self.wechat_work_webhook:
            channels.append("wechat_work")
        if self.serverchan_key:
            channels.append("serverchan")
        if self.pushplus_token:
            channels.append("pushplus")
        return channels

    def check(self) -> list[str]:
        """返回缺失的关键配置项名称，供启动时提示与页面展示。

        这里的“缺失”不会阻止程序启动：缺少大模型时自动降级为正文摘录，
        缺少推送渠道时只写数据库。
        """

        missing: list[str] = []
        if not self.llm_base_url:
            missing.append("LLM_BASE_URL")
        if not self.llm_api_key:
            missing.append("LLM_API_KEY")
        if not self.llm_model:
            missing.append("LLM_MODEL")
        if not self.configured_channels():
            missing.append(
                "至少一个推送渠道（email / wechat_work / serverchan / pushplus）"
            )
        if self.smtp_partially_configured:
            missing.append(
                "SMTP 配置不完整（需要 SMTP_HOST、SMTP_USER、SMTP_PASSWORD、EMAIL_TO）"
            )
        return missing

    def describe(self) -> dict[str, Any]:
        """返回不含任何明文密钥的配置摘要，供日志与界面展示。"""

        return {
            "大模型": {
                "base_url": self.llm_base_url or "未配置",
                "model": self.llm_model or "未配置",
                "api_key": "已配置" if self.llm_api_key else "未配置",
                "max_retries": self.llm_max_retries,
                "timeout": self.llm_timeout,
            },
            "推送渠道": {
                label: ("已配置" if key in self.configured_channels() else "未配置")
                for key, label in CHANNEL_LABELS.items()
            },
            "网页抓取": {
                "timeout": self.http_timeout,
                "max_retries": self.http_max_retries,
                "max_bytes": self.http_max_bytes,
            },
            "运行": {
                "db_path": str(DB_PATH),
                "log_path": str(self.log_path),
                "timezone": self.timezone or "系统本地时区",
                "run_on_startup": self.run_on_startup,
            },
        }

    @property
    def log_path(self) -> Path:
        """日志文件绝对路径；相对路径按项目根目录解析。"""

        raw = self.log_file.strip() if self.log_file else ""
        path = Path(raw) if raw else LOG_FILE
        if not path.is_absolute():
            path = BASE_DIR / path
        return path


# 进程级默认配置。测试中可以通过替换 ``config.settings`` 注入临时配置。
settings = Settings.from_env()


# ---------------------------------------------------------------------------
# 监控目标
# ---------------------------------------------------------------------------


@dataclass
class MonitorTarget:
    """单个监控目标的配置。

    ``notify=None`` 表示跟随 ``.env`` 中所有已配置的渠道；空列表 ``[]``
    表示只入库不推送；显式列表表示只推送到列表内的渠道。
    """

    name: str
    url: str
    title_selector: str = ""
    content_selector: str = ""
    interval_minutes: float = 30
    enabled: bool = True
    notify: list[str] | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 名称：去空白、不能为空，避免生成无意义的日志与数据库记录。
        if not isinstance(self.name, str) or not self.name.strip():
            raise ConfigError("监控目标缺少 name（名称不能为空）")
        self.name = self.name.strip()
        if "\n" in self.name or "\r" in self.name:
            raise ConfigError(f"监控目标名称不能包含换行：{self.name!r}")

        # URL：只允许 http/https，且必须包含主机名。
        if not isinstance(self.url, str) or not self.url.strip():
            raise ConfigError(f"监控目标「{self.name}」缺少 url")
        self.url = self.url.strip()
        if any(char.isspace() for char in self.url):
            raise ConfigError(f"监控目标「{self.name}」的 url 不能包含空白字符")
        parsed = urlparse(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigError(
                f"监控目标「{self.name}」的 url 必须是 http/https 地址：{self.url}"
            )

        # CSS 选择器：允许为空字符串，表示自动提取。
        for attr in ("title_selector", "content_selector"):
            value = getattr(self, attr)
            if value is None:
                setattr(self, attr, "")
            elif not isinstance(value, str):
                raise ConfigError(
                    f"监控目标「{self.name}」的 {attr} 必须是字符串"
                )
            else:
                setattr(self, attr, value.strip())

        # 抓取间隔：必须是有限正数。允许小数，方便测试时把间隔调短。
        raw_interval = self.interval_minutes
        if isinstance(raw_interval, bool):
            raise ConfigError(f"监控目标「{self.name}」的 interval_minutes 必须是数字")
        try:
            interval = float(raw_interval)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"监控目标「{self.name}」的 interval_minutes 必须是数字"
            ) from exc
        if not math.isfinite(interval) or interval <= 0:
            raise ConfigError(
                f"监控目标「{self.name}」的 interval_minutes 必须大于 0"
            )
        # 整数值在 YAML 中保持为整数，阅读更自然。
        self.interval_minutes = int(interval) if interval.is_integer() else interval

        if not isinstance(self.enabled, bool):
            raise ConfigError(f"监控目标「{self.name}」的 enabled 必须是 true/false")

        # 推送渠道：None 表示跟随全局配置；列表去重并校验渠道名。
        if self.notify is None:
            pass
        elif isinstance(self.notify, str):
            self.notify = [
                item.strip().lower()
                for item in self.notify.replace(";", ",").split(",")
                if item.strip()
            ]
        elif isinstance(self.notify, Sequence):
            self.notify = list(self.notify)
        else:
            raise ConfigError(
                f"监控目标「{self.name}」的 notify 必须是渠道列表或留空"
            )
        if self.notify is not None:
            cleaned: list[str] = []
            for channel in self.notify:
                if not isinstance(channel, str) or not channel.strip():
                    raise ConfigError(
                        f"监控目标「{self.name}」的 notify 中含有非法渠道：{channel!r}"
                    )
                name = channel.strip().lower()
                if name not in SUPPORTED_CHANNELS:
                    raise ConfigError(
                        f"监控目标「{self.name}」使用了不支持的推送渠道 {name!r}，"
                        f"可选值：{', '.join(SUPPORTED_CHANNELS)}"
                    )
                if name not in cleaned:
                    cleaned.append(name)
            self.notify = cleaned

        # 自定义请求头：可选，键值都必须是字符串。
        if self.headers is None:
            self.headers = {}
        elif isinstance(self.headers, Mapping):
            cleaned_headers: dict[str, str] = {}
            for header_name, header_value in self.headers.items():
                if not isinstance(header_name, str) or not header_name.strip():
                    raise ConfigError(
                        f"监控目标「{self.name}」的 headers 中含有非法请求头名称"
                    )
                if not isinstance(header_value, str):
                    raise ConfigError(
                        f"监控目标「{self.name}」的请求头 {header_name!r} 的值必须是字符串"
                    )
                cleaned_headers[header_name.strip()] = header_value
            self.headers = cleaned_headers
        else:
            raise ConfigError(f"监控目标「{self.name}」的 headers 必须是键值映射")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MonitorTarget":
        """从 YAML 字典创建目标，忽略未知字段但给出警告。"""

        if not isinstance(data, Mapping):
            raise ConfigError("监控目标必须是键值映射")
        allowed = {
            "name",
            "url",
            "title_selector",
            "content_selector",
            "interval_minutes",
            "enabled",
            "notify",
            "headers",
        }
        unknown = sorted(set(data) - allowed)
        if unknown:
            logger.warning("监控目标存在未知字段，已忽略：%s", ", ".join(unknown))
        return cls(
            name=data.get("name"),  # type: ignore[arg-type]
            url=data.get("url"),  # type: ignore[arg-type]
            title_selector=data.get("title_selector", ""),
            content_selector=data.get("content_selector", ""),
            interval_minutes=data.get("interval_minutes", 30),
            enabled=data.get("enabled", True),
            notify=data.get("notify"),
            headers=data.get("headers") or {},
        )

    def to_dict(self) -> dict[str, Any]:
        """转换成适合写入 YAML 的字典（省略默认空值，保持文件整洁）。"""

        interval: int | float = self.interval_minutes
        if isinstance(interval, float) and interval.is_integer():
            interval = int(interval)
        payload: dict[str, Any] = {
            "name": self.name,
            "url": self.url,
            "title_selector": self.title_selector,
            "content_selector": self.content_selector,
            "interval_minutes": interval,
            "enabled": self.enabled,
        }
        if self.notify is not None:
            payload["notify"] = list(self.notify)
        if self.headers:
            payload["headers"] = dict(self.headers)
        return payload


# ---------------------------------------------------------------------------
# monitors.yaml 读写
# ---------------------------------------------------------------------------

_YAML_HEADER = """# 监控目标配置
# 字段说明：
#   name              目标名称，必须唯一
#   url               要监控的网页地址（http/https）
#   title_selector    标题区域的 CSS 选择器，留空时使用 <title> 标签
#   content_selector  正文区域的 CSS 选择器，留空时提取 <body> 文本
#   interval_minutes  抓取间隔（分钟），支持小数
#   enabled           是否参与常驻定时调度
#   notify            推送渠道列表；省略表示所有已配置渠道，[] 表示只入库不推送
#   headers           可选，自定义请求头（键值对）
#
# 提示：通过 Streamlit 页面添加、暂停、删除目标时，本文件会被重新写入，
# 原有注释与手工排版会被上述内容替换；修改后常驻进程需重启才会生效。
"""


def _resolve_monitor_path(path: str | Path | None) -> Path:
    """解析监控配置文件路径，默认使用项目根目录下的 monitors.yaml。"""

    return Path(path) if path is not None else MONITORS_FILE


def load_monitors(path: str | Path | None = None) -> list[MonitorTarget]:
    """读取并校验监控目标。

    - 文件不存在或 YAML 语法错误：抛出 :class:`ConfigError`；
    - 单个目标字段非法：记录警告并跳过，不影响其他目标；
    - 目标重名：保留先出现的那个，后面的跳过并警告。
    """

    config_path = _resolve_monitor_path(path)
    if not config_path.exists():
        raise ConfigError(
            f"未找到监控配置文件：{config_path}。"
            "请确认 monitors.yaml 位于项目根目录，或检查启动目录是否正确。"
        )
    try:
        raw_text = config_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"读取监控配置文件失败：{config_path}（{exc}）") from exc
    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"monitors.yaml 不是合法的 YAML：{exc}") from exc

    if data is None:
        return []
    if isinstance(data, list):
        raw_targets: Any = data
    elif isinstance(data, Mapping):
        raw_targets = data.get("targets", [])
        unknown_top = sorted(set(data) - {"targets"})
        if unknown_top:
            logger.warning("monitors.yaml 存在未知顶层字段，已忽略：%s", ", ".join(unknown_top))
    else:
        raise ConfigError("monitors.yaml 顶层应为 targets 列表")

    if raw_targets is None:
        return []
    if not isinstance(raw_targets, list):
        raise ConfigError("monitors.yaml 中的 targets 必须是列表")

    targets: list[MonitorTarget] = []
    seen_names: set[str] = set()
    for index, item in enumerate(raw_targets, start=1):
        try:
            target = MonitorTarget.from_dict(item)
        except ConfigError as exc:
            logger.warning("第 %s 个监控目标配置无效，已跳过：%s", index, exc)
            continue
        if target.name in seen_names:
            logger.warning("监控目标名称重复，已跳过后者：%s", target.name)
            continue
        seen_names.add(target.name)
        targets.append(target)

    if raw_targets and not targets:
        logger.warning("monitors.yaml 中的所有监控目标配置均无效，请检查文件格式")
    return targets


def save_monitors(
    targets: Sequence[MonitorTarget], path: str | Path | None = None
) -> None:
    """原子写入监控目标配置。

    先写入同目录临时文件，再通过 ``os.replace`` 原子替换，避免程序在写入
    过程中被中断导致 YAML 文件损坏。
    """

    config_path = _resolve_monitor_path(path)
    target_list = list(targets)
    names: set[str] = set()
    for target in target_list:
        if not isinstance(target, MonitorTarget):
            raise ConfigError("save_monitors 只接受 MonitorTarget 对象")
        if target.name in names:
            raise ConfigError(f"监控目标名称重复：{target.name}")
        names.add(target.name)

    payload = {"targets": [target.to_dict() for target in target_list]}
    try:
        body = yaml.safe_dump(
            payload,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            indent=2,
        )
    except yaml.YAMLError as exc:
        raise ConfigError(f"序列化监控配置失败：{exc}") from exc

    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=config_path.parent,
            prefix=".monitors-",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(_YAML_HEADER)
            tmp_file.write("\n")
            tmp_file.write(body)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, config_path)
    except OSError as exc:
        raise ConfigError(f"写入监控配置文件失败：{config_path}（{exc}）") from exc
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                # 临时文件清理失败不影响已经成功写入的配置。
                logger.warning("清理临时配置文件失败：%s", tmp_path)


def add_monitor(target: MonitorTarget, path: str | Path | None = None) -> None:
    """新增监控目标；名称重复时抛出 :class:`ConfigError`。"""

    targets = load_monitors(path)
    if any(existing.name == target.name for existing in targets):
        raise ConfigError(f"已存在同名监控目标：{target.name}")
    targets.append(target)
    save_monitors(targets, path)


def set_monitor_enabled(
    name: str, enabled: bool, path: str | Path | None = None
) -> MonitorTarget:
    """启用或暂停指定监控目标，返回更新后的目标。"""

    targets = load_monitors(path)
    for target in targets:
        if target.name == name:
            target.enabled = bool(enabled)
            save_monitors(targets, path)
            return target
    raise ConfigError(f"未找到监控目标：{name}")


def remove_monitor(name: str, path: str | Path | None = None) -> MonitorTarget:
    """删除指定监控目标，返回被删除的目标。"""

    targets = load_monitors(path)
    for index, target in enumerate(targets):
        if target.name == name:
            removed = targets.pop(index)
            save_monitors(targets, path)
            return removed
    raise ConfigError(f"未找到监控目标：{name}")


# ---------------------------------------------------------------------------
# 日志初始化
# ---------------------------------------------------------------------------

_LOGGING_CONFIGURED = False


def setup_logging(level: str | None = None, *, force: bool = False) -> None:
    """初始化根日志：同时输出到控制台和轮转文件。

    重复调用是安全的；``force=True`` 会替换本函数之前添加的处理器，但不会
    删除 Streamlit / pytest 等外部框架自己安装的处理器。
    """

    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED and not force:
        return

    root = logging.getLogger()
    if force:
        for handler in list(root.handlers):
            if getattr(handler, "_web_monitor_handler", False):
                root.removeHandler(handler)
                try:
                    handler.close()
                except Exception:  # pragma: no cover - 关闭处理器不应影响启动
                    pass

    # Windows 控制台可能是 GBK；把编码错误改为替换，避免日志里的特殊字符
    # （例如网页标题中的 emoji）导致日志模块自身抛异常。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass

    level_name = (level or settings.log_level or "INFO").upper()
    numeric_level = getattr(logging, level_name, None)
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO
    root.setLevel(numeric_level)

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler(stream=sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)
    console_handler._web_monitor_handler = True  # type: ignore[attr-defined]
    root.addHandler(console_handler)

    try:
        log_path = settings.log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        file_handler._web_monitor_handler = True  # type: ignore[attr-defined]
        root.addHandler(file_handler)
    except OSError as exc:
        logger.warning("无法创建日志文件，将只输出到控制台：%s", exc)

    # 第三方库的 DEBUG/INFO 日志通常过于嘈杂，统一压低到 WARNING。
    for noisy_logger in ("urllib3", "httpx", "httpcore", "openai"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    _LOGGING_CONFIGURED = True
