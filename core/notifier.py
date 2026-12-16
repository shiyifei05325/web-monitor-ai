"""多渠道通知模块。

职责：
1. :func:`format_notification` 把监控目标、标题、摘要、原文链接组装成统一正文；
2. :func:`send` 是统一入口，支持 email、wechat_work、serverchan、pushplus 四个渠道，
   按顺序逐个发送；
3. 每个渠道独立处理异常，任何失败都不会向上抛出，也不影响其他渠道；
4. 日志与返回的 detail 中绝不出现密码、授权码、webhook key、SendKey、token
   等敏感信息。

所有配置都在调用时从 ``config.settings`` 读取（而不是在导入时缓存），
这样运行期修改配置或测试中替换 ``config.settings`` 都能立即生效。
"""

from __future__ import annotations

import html
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, parseaddr
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qs, quote, urlparse

import requests

import config

logger = logging.getLogger(__name__)

# 渠道结果状态常量。
STATUS_SENT = "sent"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

# 各渠道的长度限制。
MAX_SUBJECT_CHARS = 80  # 主题（邮件主题、Server酱/PushPlus 标题）的基础长度上限
WECHAT_CONTENT_MAX_BYTES = 4096  # 企业微信 markdown 内容按 UTF-8 字节截断
SERVERCHAN_TITLE_MAX_CHARS = 32
SERVERCHAN_DESP_MAX_CHARS = 20000
PUSHPLUS_TITLE_MAX_CHARS = 100
PUSHPLUS_CONTENT_MAX_CHARS = 20000
MAX_DETAIL_CHARS = 200  # 失败 detail 的最大长度，避免刷屏与泄露大段响应

# 主题/标题为空时的兜底文案，避免部分渠道因空标题被拒。
DEFAULT_TITLE = "网页监控通知"

# 原文链接行前缀，与 summarizer 的降级摘要保持一致。
LINK_LABEL = "原文链接："

_DEFAULT_SERVERCHAN_API_BASE = "https://sctapi.ftqq.com"
_DEFAULT_PUSHPLUS_API_URL = "https://www.pushplus.plus/send"
_DEFAULT_HTTP_TIMEOUT = 20.0
_DEFAULT_SMTP_TIMEOUT = 20.0
_SUPPORTED_CHANNELS_FALLBACK: tuple[str, ...] = (
    "email",
    "wechat_work",
    "serverchan",
    "pushplus",
)

# 只读别名，方便外部引用；实际分发时仍以 ``config.SUPPORTED_CHANNELS`` 的最新值为准。
SUPPORTED_CHANNELS: tuple[str, ...] = tuple(
    getattr(config, "SUPPORTED_CHANNELS", _SUPPORTED_CHANNELS_FALLBACK)
)


# ---------------------------------------------------------------------------
# 结果对象与通用小工具
# ---------------------------------------------------------------------------


@dataclass
class ChannelResult:
    """单个渠道的发送结果。

    属性：
        channel: 渠道名称（email / wechat_work / serverchan / pushplus）。
        status: ``"sent"`` 表示成功，``"skipped"`` 表示未配置而跳过，
            ``"failed"`` 表示发送失败。
        detail: 便于排查的简短说明，已做脱敏与长度限制，不包含密钥。
    """

    channel: str
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        """是否发送成功（仅 ``status == "sent"`` 为真）。"""

        return self.status == STATUS_SENT


def _to_text(value: Any) -> str:
    """把任意值安全转换成字符串；``None`` 转为空串。"""

    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _normalize_whitespace(text: str) -> str:
    """把连续空白（含换行、制表符）压缩成单个空格，并去掉首尾空白。"""

    return " ".join(text.split())


def _truncate_chars(text: str, limit: int, suffix: str = "") -> str:
    """按字符数截断，结果长度不超过 ``limit``。

    默认直接舍弃超出部分（保证结果是原文前缀）；需要省略号等收尾时可通过
    ``suffix`` 指定，收尾内容同样计入 ``limit``。
    """

    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    clean_suffix = suffix if len(suffix) < limit else ""
    return text[: limit - len(clean_suffix)] + clean_suffix


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "") -> str:
    """按 UTF-8 字节数安全截断，绝不截断半个多字节字符。

    中文一个字通常占 3 字节；逐字符累加字节数可保证结果既是合法 UTF-8，
    又不超过 ``max_bytes``。默认直接保留最长可容纳的完整字符前缀；需要
    省略号等收尾时可通过 ``suffix`` 指定，收尾内容同样计入字节预算。
    """

    if max_bytes <= 0:
        return ""
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    suffix_bytes = suffix.encode("utf-8")
    replacement = suffix if len(suffix_bytes) < max_bytes else ""
    budget = max_bytes - len(replacement.encode("utf-8"))

    used = 0
    chars: list[str] = []
    for char in text:
        size = len(char.encode("utf-8"))
        if used + size > budget:
            break
        chars.append(char)
        used += size
    return "".join(chars) + replacement


def _secret_variants(*values: str) -> list[str]:
    """生成需要脱敏的密钥变体（原文与 URL 编码形式），空值自动忽略。"""

    variants: list[str] = []
    for value in values:
        text = _to_text(value)
        if not text:
            continue
        for candidate in (text, quote(text, safe="")):
            if candidate and candidate not in variants:
                variants.append(candidate)
    return variants


def _safe_detail(
    text: Any,
    secrets: Iterable[str] = (),
    limit: int = MAX_DETAIL_CHARS,
) -> str:
    """脱敏、压缩空白并截断为适合日志与返回的简短说明。

    除常见异常信息外，还会把 ``secrets`` 中出现的密钥替换成 ``***``，
    避免 requests 异常里的完整 URL 或服务端回显把密钥带进日志。
    """

    value = _to_text(text)
    for secret in secrets:
        secret_text = _to_text(secret)
        if secret_text:
            value = value.replace(secret_text, "***")
    value = _normalize_whitespace(value)
    return _truncate_chars(value, max(1, limit))


def _query_param(url: str, name: str) -> str:
    """从 URL 查询参数里取出某个值（用于提取企业微信 webhook 的 key）。"""

    try:
        parsed = urlparse(url)
        values = parse_qs(parsed.query).get(name, [])
        return _to_text(values[0]) if values else ""
    except (ValueError, TypeError):
        return ""


def _supported_channels() -> tuple[str, ...]:
    """返回当前受支持的渠道列表，优先读取 ``config.SUPPORTED_CHANNELS``。"""

    configured = getattr(config, "SUPPORTED_CHANNELS", None)
    if isinstance(configured, (list, tuple)) and configured:
        return tuple(_to_text(item) for item in configured)
    return _SUPPORTED_CHANNELS_FALLBACK


def _http_timeout(settings: Any) -> float:
    """读取 HTTP 请求超时时间；缺失或非法时回退到 20 秒。"""

    raw = getattr(settings, "http_timeout", _DEFAULT_HTTP_TIMEOUT)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_HTTP_TIMEOUT
    return value if value > 0 else _DEFAULT_HTTP_TIMEOUT


def _smtp_timeout(settings: Any) -> float:
    """读取 SMTP 连接超时时间；缺失或非法时回退到 20 秒。"""

    raw = getattr(settings, "smtp_timeout", _DEFAULT_SMTP_TIMEOUT)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_SMTP_TIMEOUT
    return value if value > 0 else _DEFAULT_SMTP_TIMEOUT


# ---------------------------------------------------------------------------
# 通知正文格式化
# ---------------------------------------------------------------------------


def format_notification(
    target_name: str,
    title: str,
    summary: str,
    url: str,
) -> str:
    """组装统一的通知正文。

    结构（各部分之间用空行分隔）::

        监控目标：{target_name}
        标题：{title}

        {summary}

        原文链接：{url}

    - 目标名、标题或链接为空时省略对应行；
    - ``summary`` 中已经包含 ``url`` 时不重复追加链接，避免出现两次；
    - 标题与摘要原样保留（仅去掉首尾空白），不在此处做长度截断，
      各渠道发送时会按自身限制处理。
    """

    clean_target = _normalize_whitespace(_to_text(target_name))
    clean_title = _normalize_whitespace(_to_text(title))
    clean_summary = _to_text(summary).strip()
    clean_url = _to_text(url).strip()

    sections: list[str] = []
    header_lines: list[str] = []
    if clean_target:
        header_lines.append(f"监控目标：{clean_target}")
    if clean_title:
        header_lines.append(f"标题：{clean_title}")
    if header_lines:
        sections.append("\n".join(header_lines))

    if clean_summary:
        sections.append(clean_summary)

    # 仅当摘要中没有出现原文链接时才追加，保证链接不重复。
    if clean_url and clean_url not in clean_summary:
        sections.append(f"{LINK_LABEL}{clean_url}")

    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# HTTP 渠道公共逻辑
# ---------------------------------------------------------------------------


def _post_and_parse_json(
    channel: str,
    url: str,
    *,
    timeout: float,
    secrets: Sequence[str],
    request_kwargs: dict[str, Any],
) -> tuple[dict[str, Any] | None, ChannelResult | None]:
    """发起 POST 并解析 JSON 响应。

    返回 ``(payload, None)`` 表示 HTTP 200 且响应体是 JSON 对象；
    返回 ``(None, ChannelResult)`` 表示网络异常、状态码非 200、JSON 解析失败
    或响应不是对象。所有异常都在本函数内消化，不会向上抛出。
    """

    try:
        response = requests.post(url, timeout=timeout, **request_kwargs)
    except requests.RequestException as exc:
        detail = _safe_detail(
            f"HTTP 请求失败（{type(exc).__name__}）：{exc}", secrets
        )
        return None, ChannelResult(channel, STATUS_FAILED, detail)
    except Exception as exc:  # noqa: BLE001 - 兜底，保证通知流程不中断
        detail = _safe_detail(
            f"HTTP 请求异常（{type(exc).__name__}）：{exc}", secrets
        )
        return None, ChannelResult(channel, STATUS_FAILED, detail)

    status_code = getattr(response, "status_code", None)
    if status_code != 200:
        snippet = _safe_detail(getattr(response, "text", ""), secrets, limit=120)
        detail = f"HTTP 状态码 {status_code}"
        if snippet:
            detail += f"：{snippet}"
        return None, ChannelResult(
            channel, STATUS_FAILED, _safe_detail(detail, secrets)
        )

    try:
        payload = response.json()
    except ValueError as exc:
        snippet = _safe_detail(getattr(response, "text", ""), secrets, limit=120)
        detail = f"响应不是合法 JSON（{type(exc).__name__}）"
        if snippet:
            detail += f"：{snippet}"
        return None, ChannelResult(
            channel, STATUS_FAILED, _safe_detail(detail, secrets)
        )
    except Exception as exc:  # noqa: BLE001 - 解析异常同样转成失败结果
        detail = _safe_detail(
            f"解析响应 JSON 失败（{type(exc).__name__}）：{exc}", secrets
        )
        return None, ChannelResult(channel, STATUS_FAILED, detail)

    if not isinstance(payload, dict):
        detail = _safe_detail(f"响应 JSON 不是对象：{payload!r}", secrets)
        return None, ChannelResult(channel, STATUS_FAILED, detail)
    return payload, None


# ---------------------------------------------------------------------------
# 渠道实现：企业微信群机器人
# ---------------------------------------------------------------------------


def _send_wechat_work(message: str, settings: Any) -> ChannelResult:
    """企业微信群机器人：POST markdown 消息，HTTP 200 且 errcode==0 才算成功。"""

    webhook = _to_text(getattr(settings, "wechat_work_webhook", "")).strip()
    if not webhook:
        return ChannelResult(
            "wechat_work", STATUS_SKIPPED, "未配置 WECHAT_WORK_WEBHOOK（企业微信群机器人）"
        )

    # 错误信息里可能带出完整 webhook（含 key），日志与 detail 统一脱敏。
    key = _query_param(webhook, "key")
    secrets = _secret_variants(webhook, key)

    # 企业微信 markdown 内容上限 4096 字节，按 UTF-8 安全截断。
    content = _truncate_utf8(message, WECHAT_CONTENT_MAX_BYTES)
    payload = {"msgtype": "markdown", "markdown": {"content": content}}

    response, failure = _post_and_parse_json(
        "wechat_work",
        webhook,
        timeout=_http_timeout(settings),
        secrets=secrets,
        request_kwargs={"json": payload},
    )
    if failure is not None:
        return failure
    if response is None:  # pragma: no cover - 防御性分支，正常不会走到
        return ChannelResult("wechat_work", STATUS_FAILED, "企业微信未返回响应")

    errcode = response.get("errcode")
    if errcode == 0:
        return ChannelResult("wechat_work", STATUS_SENT, "企业微信群机器人推送成功")

    errmsg = _safe_detail(response.get("errmsg", ""), secrets, limit=120)
    detail = f"企业微信返回错误 errcode={errcode}"
    if errmsg:
        detail += f"：{errmsg}"
    return ChannelResult(
        "wechat_work", STATUS_FAILED, _safe_detail(detail, secrets)
    )


# ---------------------------------------------------------------------------
# 渠道实现：Server酱
# ---------------------------------------------------------------------------


def _send_serverchan(message: str, subject: str, settings: Any) -> ChannelResult:
    """Server酱 Turbo：POST 表单 title + desp，JSON code==0 才算成功。"""

    key = _to_text(getattr(settings, "serverchan_key", "")).strip()
    if not key:
        return ChannelResult(
            "serverchan", STATUS_SKIPPED, "未配置 SERVERCHAN_KEY（Server酱 SendKey）"
        )

    api_base = (
        _to_text(getattr(settings, "serverchan_api_base", "")).strip().rstrip("/")
        or _DEFAULT_SERVERCHAN_API_BASE
    )
    url = f"{api_base}/{key}.send"
    # SendKey 出现在 URL 路径中，异常信息可能包含完整 URL，需要一并脱敏。
    secrets = _secret_variants(url, key)

    title = _truncate_chars(subject or DEFAULT_TITLE, SERVERCHAN_TITLE_MAX_CHARS)
    desp = _truncate_chars(message, SERVERCHAN_DESP_MAX_CHARS)

    response, failure = _post_and_parse_json(
        "serverchan",
        url,
        timeout=_http_timeout(settings),
        secrets=secrets,
        request_kwargs={"data": {"title": title, "desp": desp}},
    )
    if failure is not None:
        return failure
    if response is None:  # pragma: no cover - 防御性分支，正常不会走到
        return ChannelResult("serverchan", STATUS_FAILED, "Server酱未返回响应")

    code = response.get("code")
    if code == 0:
        return ChannelResult("serverchan", STATUS_SENT, "Server酱推送成功")

    message_text = _safe_detail(
        response.get("message") or response.get("msg") or "", secrets, limit=120
    )
    detail = f"Server酱返回错误 code={code}"
    if message_text:
        detail += f"：{message_text}"
    return ChannelResult("serverchan", STATUS_FAILED, _safe_detail(detail, secrets))


# ---------------------------------------------------------------------------
# 渠道实现：PushPlus
# ---------------------------------------------------------------------------


def _send_pushplus(message: str, subject: str, settings: Any) -> ChannelResult:
    """PushPlus：POST JSON，HTTP 200 且 JSON code==200 才算成功。"""

    token = _to_text(getattr(settings, "pushplus_token", "")).strip()
    if not token:
        return ChannelResult(
            "pushplus", STATUS_SKIPPED, "未配置 PUSHPLUS_TOKEN（PushPlus token）"
        )

    url = (
        _to_text(getattr(settings, "pushplus_api_url", "")).strip()
        or _DEFAULT_PUSHPLUS_API_URL
    )
    template = (
        _to_text(getattr(settings, "pushplus_template", "")).strip() or "markdown"
    )
    topic = _to_text(getattr(settings, "pushplus_topic", "")).strip()
    secrets = _secret_variants(token)

    payload: dict[str, Any] = {
        "token": token,
        "title": _truncate_chars(subject or DEFAULT_TITLE, PUSHPLUS_TITLE_MAX_CHARS),
        "content": _truncate_chars(message, PUSHPLUS_CONTENT_MAX_CHARS),
        "template": template,
    }
    # topic 非空时才携带，为空时不传该字段（PushPlus 对空 topic 的处理不一致）。
    if topic:
        payload["topic"] = topic

    response, failure = _post_and_parse_json(
        "pushplus",
        url,
        timeout=_http_timeout(settings),
        secrets=secrets,
        request_kwargs={"json": payload},
    )
    if failure is not None:
        return failure
    if response is None:  # pragma: no cover - 防御性分支，正常不会走到
        return ChannelResult("pushplus", STATUS_FAILED, "PushPlus 未返回响应")

    code = response.get("code")
    if code == 200:
        return ChannelResult("pushplus", STATUS_SENT, "PushPlus 推送成功")

    message_text = _safe_detail(
        response.get("msg") or response.get("message") or "", secrets, limit=120
    )
    detail = f"PushPlus 返回错误 code={code}"
    if message_text:
        detail += f"：{message_text}"
    return ChannelResult("pushplus", STATUS_FAILED, _safe_detail(detail, secrets))


# ---------------------------------------------------------------------------
# 渠道实现：邮件（SMTP）
# ---------------------------------------------------------------------------


def _resolve_email_recipients(settings: Any) -> list[str]:
    """获取收件人列表：优先 ``Settings.email_recipients``，否则解析 ``email_to``。"""

    recipients = getattr(settings, "email_recipients", None)
    if isinstance(recipients, (list, tuple)):
        cleaned = [str(item).strip() for item in recipients if str(item).strip()]
        return list(dict.fromkeys(cleaned))

    raw = _to_text(getattr(settings, "email_to", ""))
    normalized = raw.replace(";", ",").replace("\n", ",")
    result: list[str] = []
    for item in normalized.split(","):
        address = item.strip()
        if address and address not in result:
            result.append(address)
    return result


def _resolve_email_sender(settings: Any) -> str:
    """获取发件人地址：优先 ``Settings.email_from``，否则回退到 SMTP 字段。"""

    for attr in ("email_from", "smtp_from", "smtp_user"):
        value = _to_text(getattr(settings, attr, "")).strip()
        if value:
            return value
    return ""


def _email_missing_config(settings: Any) -> list[str]:
    """列出邮件渠道缺失的配置项名称，用于 skipped 的 detail。"""

    missing: list[str] = []
    if not _to_text(getattr(settings, "smtp_host", "")).strip():
        missing.append("SMTP_HOST")
    if not _to_text(getattr(settings, "smtp_user", "")).strip():
        missing.append("SMTP_USER")
    if not _to_text(getattr(settings, "smtp_password", "")).strip():
        missing.append("SMTP_PASSWORD")
    if not _resolve_email_recipients(settings):
        missing.append("EMAIL_TO")
    if not _resolve_email_sender(settings):
        missing.append("SMTP_FROM")
    return missing


def _email_is_configured(settings: Any) -> bool:
    """邮件渠道是否具备发送条件。

    优先使用 ``Settings.email_configured``；若传入的是不含该属性的简化配置
    对象（例如测试桩），则按各必填字段自行判断。
    """

    flag = getattr(settings, "email_configured", None)
    if isinstance(flag, bool):
        return flag
    return not _email_missing_config(settings)


def _build_email_html(message: str) -> str:
    """把纯文本通知转换成安全转义的简单 HTML 正文。"""

    escaped = html.escape(message).replace("\n", "<br>\n")
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n'
        "<head><meta charset=\"utf-8\"></head>\n"
        "<body style=\"font-family: Arial, 'Microsoft YaHei', sans-serif; "
        "font-size: 14px; line-height: 1.7; color: #333;\">\n"
        f"<div>{escaped}</div>\n"
        "</body>\n"
        "</html>"
    )


def _encode_address_header(value: str) -> str:
    """编码地址类邮件头。

    纯 ASCII 地址原样返回（保证常见的 ``user@example.com`` 形式不变）；
    当发件人/收件人带有中文显示名时，用 :class:`Header` 正确编码显示名，
    避免直接拼进邮件头后 ``as_string()`` 乱码或报错。
    """

    text = _to_text(value).strip()
    if not text or text.isascii():
        return text
    display_name, address = parseaddr(text)
    if display_name and address:
        return formataddr((str(Header(display_name, "utf-8")), address))
    # 无法拆出“显示名 + 地址”时，整体按 Header 编码，避免非 ASCII 原始头出错。
    return str(Header(text, "utf-8"))


def _bare_address(value: str) -> str:
    """从 ``显示名 <地址>`` 中取出纯邮箱地址，用于 SMTP 信封；解析失败时原样返回。"""

    text = _to_text(value).strip()
    if not text:
        return ""
    _, address = parseaddr(text)
    return address or text


def _build_email_message(
    subject_text: str,
    message: str,
    sender: str,
    recipients: Sequence[str],
) -> MIMEMultipart:
    """构建 multipart/alternative 邮件（纯文本 + HTML，UTF-8，主题正确编码）。"""

    email_message = MIMEMultipart("alternative")
    # 用 Header 把中文主题编码成 RFC 2047 的 encoded-word，避免乱码。
    email_message["Subject"] = Header(subject_text, "utf-8")
    email_message["From"] = _encode_address_header(sender)
    email_message["To"] = ", ".join(
        encoded
        for encoded in (_encode_address_header(item) for item in recipients)
        if encoded
    )
    email_message["Date"] = formatdate(localtime=True)
    email_message.attach(MIMEText(message, "plain", "utf-8"))
    email_message.attach(MIMEText(_build_email_html(message), "html", "utf-8"))
    return email_message


def _send_email(message: str, subject: str, settings: Any) -> ChannelResult:
    """通过 SMTP 发送邮件；支持 SSL 直连与 STARTTLS 两种加密方式。"""

    if not _email_is_configured(settings):
        missing = _email_missing_config(settings)
        detail = "邮件渠道未配置完整"
        if missing:
            detail += "，缺少：" + "、".join(missing)
        return ChannelResult("email", STATUS_SKIPPED, _safe_detail(detail))

    host = _to_text(getattr(settings, "smtp_host", "")).strip()
    try:
        port = int(getattr(settings, "smtp_port", 465))
    except (TypeError, ValueError):
        port = 465
    username = _to_text(getattr(settings, "smtp_user", "")).strip()
    password = _to_text(getattr(settings, "smtp_password", ""))
    sender = _resolve_email_sender(settings)
    recipients = _resolve_email_recipients(settings)
    # SMTP 信封要求纯地址；若配置里带“显示名 <地址>”，这里取出真实地址。
    envelope_sender = _bare_address(sender)
    envelope_recipients = [_bare_address(item) for item in recipients]
    use_ssl = bool(getattr(settings, "smtp_use_ssl", True))
    use_tls = bool(getattr(settings, "smtp_use_tls", False))
    timeout = _smtp_timeout(settings)

    prefix = _to_text(getattr(settings, "email_subject_prefix", ""))
    subject_text = _normalize_whitespace(prefix + (subject or DEFAULT_TITLE))

    # 密码/授权码绝不允许出现在日志或 detail 中，异常文本统一脱敏。
    secrets = _secret_variants(password)

    try:
        email_message = _build_email_message(
            subject_text, message, sender, recipients
        )
        raw_message = email_message.as_string()
    except Exception as exc:  # noqa: BLE001 - 构建邮件失败也不能中断流程
        detail = _safe_detail(
            f"构建邮件内容失败（{type(exc).__name__}）：{exc}", secrets
        )
        return ChannelResult("email", STATUS_FAILED, detail)

    smtp: Any = None
    try:
        # 只有 SSL 直连或 STARTTLS 时才需要默认 SSL 上下文。
        context: ssl.SSLContext | None = None
        if use_ssl or use_tls:
            context = ssl.create_default_context()
        if use_ssl:
            smtp = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
        else:
            smtp = smtplib.SMTP(host, port, timeout=timeout)
            if use_tls:
                smtp.starttls(context=context)

        smtp.login(username, password)
        refused = smtp.sendmail(envelope_sender, envelope_recipients, raw_message)
        if refused:
            refused_text = "、".join(str(address) for address in refused)
            detail = _safe_detail(
                f"部分收件人被 SMTP 服务器拒绝：{refused_text}", secrets
            )
            return ChannelResult("email", STATUS_FAILED, detail)
        return ChannelResult(
            "email", STATUS_SENT, f"邮件已发送至 {len(recipients)} 个收件人"
        )
    except smtplib.SMTPException as exc:
        detail = _safe_detail(
            f"SMTP 发送失败（{type(exc).__name__}）：{exc}", secrets
        )
        return ChannelResult("email", STATUS_FAILED, detail)
    except (OSError, ssl.SSLError) as exc:
        detail = _safe_detail(
            f"连接 SMTP 服务器失败（{type(exc).__name__}）：{exc}", secrets
        )
        return ChannelResult("email", STATUS_FAILED, detail)
    except Exception as exc:  # noqa: BLE001 - 兜底，保证通知流程不中断
        detail = _safe_detail(
            f"发送邮件时出现未预期错误（{type(exc).__name__}）：{exc}", secrets
        )
        return ChannelResult("email", STATUS_FAILED, detail)
    finally:
        if smtp is not None:
            # 无论成功失败都尝试正常退出，失败时再 close 兜底释放连接。
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001 - 退出阶段的异常一律忽略
                logger.debug("SMTP quit 失败，尝试 close", exc_info=True)
            try:
                smtp.close()
            except Exception:  # noqa: BLE001 - 关闭阶段的异常一律忽略
                logger.debug("SMTP close 失败，已忽略", exc_info=True)


# ---------------------------------------------------------------------------
# 分发与统一入口
# ---------------------------------------------------------------------------


def _resolve_subject(subject: str | None, message: str) -> str:
    """确定通知主题：优先使用显式 subject，否则取 message 第一行。

    主题中的换行/制表符会被清理成单个空格，并截断到 ``MAX_SUBJECT_CHARS``。
    """

    raw = _to_text(subject).strip()
    if not raw:
        stripped = message.strip()
        raw = stripped.splitlines()[0] if stripped else ""
    return _truncate_chars(_normalize_whitespace(raw), MAX_SUBJECT_CHARS)


def _collect_channel_names(channels: Any, settings: Any) -> list[str]:
    """把 ``channels`` 参数整理成去重、保序的渠道名列表。

    - ``None``：使用 ``settings.configured_channels()``；
    - 字符串：按单个渠道处理；
    - 其他可迭代对象：逐个处理；
    - 渠道名统一去空白并转小写；空名称被忽略并记录 warning。
    """

    if channels is None:
        try:
            raw_items: Any = settings.configured_channels()
        except Exception as exc:  # noqa: BLE001 - 读取配置失败时按空渠道处理
            logger.warning(
                "读取已配置渠道失败：%s", _safe_detail(f"{type(exc).__name__}: {exc}")
            )
            raw_items = []
    elif isinstance(channels, str):
        raw_items = [channels]
    else:
        try:
            raw_items = list(channels)
        except TypeError:
            raw_items = [channels]

    names: list[str] = []
    for item in raw_items:
        name = _to_text(item).strip().lower()
        if not name:
            logger.warning("忽略空的推送渠道名：%r", item)
            continue
        if name not in names:
            names.append(name)
    return names


def _dispatch(
    channel: str, message: str, subject: str, settings: Any
) -> ChannelResult:
    """按渠道名调用对应发送实现；未知渠道返回 failed。"""

    if channel == "email":
        return _send_email(message, subject, settings)
    if channel == "wechat_work":
        return _send_wechat_work(message, settings)
    if channel == "serverchan":
        return _send_serverchan(message, subject, settings)
    if channel == "pushplus":
        return _send_pushplus(message, subject, settings)

    supported = "、".join(_supported_channels())
    return ChannelResult(
        channel,
        STATUS_FAILED,
        _safe_detail(f"不支持的推送渠道：{channel}（可选值：{supported}）"),
    )


def _log_result(result: ChannelResult) -> None:
    """记录单个渠道结果：成功/跳过用 info，失败用 warning。"""

    if result.status == STATUS_SENT:
        logger.info("推送渠道 %s 发送成功：%s", result.channel, result.detail)
    elif result.status == STATUS_SKIPPED:
        logger.info("推送渠道 %s 已跳过：%s", result.channel, result.detail)
    else:
        logger.warning("推送渠道 %s 发送失败：%s", result.channel, result.detail)


def send(
    message: str,
    channels: Iterable[str] | str | None = None,
    subject: str | None = None,
) -> dict[str, ChannelResult]:
    """按渠道分发通知，返回 ``{渠道名: ChannelResult}``；任何异常都不会抛出。

    参数：
        message: 通知正文（通常由 :func:`format_notification` 生成）。
        channels: 渠道名列表、单个渠道名字符串，或 ``None``（使用
            ``config.settings.configured_channels()`` 中已配置的渠道）。
            显式传入空列表表示不推送任何渠道。
        subject: 可选主题；为空时从 ``message`` 第一行推断并清理换行。

    行为：
        - 渠道按传入顺序处理并去重；
        - 未知渠道返回 ``failed`` 并记录 warning；
        - 未配置的渠道返回 ``skipped``（detail 说明缺少哪些配置）；
        - 每个渠道独立 try/except 并单独记录日志，一个失败不影响其他渠道。
    """

    results: dict[str, ChannelResult] = {}
    try:
        message_text = _to_text(message)
        settings = config.settings
        resolved_subject = _resolve_subject(subject, message_text)
        channel_names = _collect_channel_names(channels, settings)
        supported = _supported_channels()

        if not channel_names:
            logger.info("没有可用的推送渠道，跳过本次推送")
            return results

        for channel in channel_names:
            try:
                if channel not in supported:
                    result = ChannelResult(
                        channel,
                        STATUS_FAILED,
                        _safe_detail(
                            f"不支持的推送渠道：{channel}（可选值：{'、'.join(supported)}）"
                        ),
                    )
                else:
                    result = _dispatch(
                        channel, message_text, resolved_subject, settings
                    )
            except Exception as exc:  # noqa: BLE001 - 单渠道异常隔离
                result = ChannelResult(
                    channel,
                    STATUS_FAILED,
                    _safe_detail(
                        f"推送时出现未预期错误（{type(exc).__name__}）：{exc}"
                    ),
                )
            results[channel] = result
            _log_result(result)
    except Exception as exc:  # noqa: BLE001 - 兜底，绝不向上抛出
        logger.error(
            "推送分发过程出现未预期错误：%s",
            _safe_detail(f"{type(exc).__name__}: {exc}"),
        )
    return results
