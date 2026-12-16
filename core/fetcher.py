"""网页抓取模块：带超时、重试与指数退避的 HTML 下载。

对外接口：
- ``fetch(url, headers=None, timeout=None, retries=None, backoff=None, max_bytes=None) -> str``
- 异常：``FetchError``、``FetchTimeoutError``、``FetchConnectionError``、``FetchHTTPError``

设计要点：
- 每次调用都动态读取 ``config.settings`` 中的默认参数，便于测试注入与环境变量覆盖；
- 仅 HTTP 200 视为成功；429 与 5xx 允许重试，其余非 200 状态码立即失败；
- 超时、连接错误按指数退避重试；429/503 等响应带 ``Retry-After`` 时优先采用，但受上限约束；
- 使用流式读取，响应体超过 ``max_bytes`` 时立即中止，避免大文件占满内存；
- 中文页面编码识别顺序：响应头中非 latin-1 的显式 charset → UTF-8 → HTML ``<meta charset>``
  → 在 GB18030 与 apparent_encoding（统计推断）之间择一 → latin-1 兜底。未声明编码的
  页面优先用 GB18030 解码中文，但若 GB18030 结果混入假名/私用区等乱码特征而统计推断给出
  了其他编码（典型如 Big5 页面），则改用统计推断结果；详见 ``_decode_body``。

关于 ``max_bytes`` 超限的异常类型：统一抛出基类 ``FetchError``（而不是 ``FetchHTTPError``）。
原因是此时 HTTP 请求本身已经成功返回 200，失败原因在于响应体体积不符合调用方约束，
重试不会改变结果，所以不重试、也不应被调用方误判为“服务器返回了错误状态码”。
"""

from __future__ import annotations

import codecs
import logging
import math
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import requests

import config

logger = logging.getLogger(__name__)

# 流式读取的块大小（字节）
_CHUNK_SIZE = 64 * 1024
# Retry-After 的绝对上限（秒）：即使配置的退避上限很大，也不会因为服务器返回
# 超长的 Retry-After 而让抓取线程长时间阻塞。
_MAX_RETRY_AFTER_SECONDS = 30.0

# 默认请求头：除 User-Agent 外再补齐常用的浏览器请求头，降低被站点拒绝的概率。
_DEFAULT_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
_DEFAULT_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"

# GB18030 解码结果中的“乱码特征”字符：日文假名、私用区、CJK 部首补充、CJK 兼容表意文字。
# Big5 页面的字节流往往也能被 GB18030 严格解码，但会混入这些字符（例如 Big5 的 A4-A9
# 区在 GBK 中对应假名区），据此可以在 GB18030 与 apparent_encoding 之间做出更可靠的选择。
_SUSPICIOUS_MOJIBAKE_RE = re.compile(
    r"[\u3040-\u30ff\u31f0-\u31ff\u2e80-\u2eff\uf900-\ufaff\ue000-\uf8ff]"
)

# 从 HTML 头部嗅探 <meta charset="..."> 或 <meta http-equiv="Content-Type" content="...charset=...">
_META_CHARSET_RE = re.compile(
    rb"""<meta\b[^>]*?charset\s*=\s*["']?\s*([A-Za-z0-9][A-Za-z0-9._-]*)""",
    re.IGNORECASE,
)
_META_SNIFF_BYTES = 8192

# 这些 requests 异常属于调用参数/地址本身的问题，重试没有意义，直接转为 FetchError。
_NON_RETRYABLE_REQUEST_ERRORS: tuple[type[Exception], ...] = (
    requests.exceptions.InvalidURL,
    requests.exceptions.MissingSchema,
    requests.exceptions.InvalidSchema,
    requests.exceptions.InvalidHeader,
    requests.exceptions.URLRequired,
    requests.exceptions.TooManyRedirects,
    requests.exceptions.InvalidProxyURL,
)


# ---------------------------------------------------------------------------
# 异常定义
# ---------------------------------------------------------------------------


class FetchError(Exception):
    """抓取失败的统一异常基类；所有对外抛出的抓取异常都是它的子类。"""


class FetchTimeoutError(FetchError):
    """请求超时（连接超时或读取超时）且重试次数已用尽。"""


class FetchConnectionError(FetchError):
    """网络连接失败（DNS 解析、拒绝连接、TLS 握手、响应读取中断等）且重试已用尽。"""


class FetchHTTPError(FetchError):
    """服务器返回了非 200 的 HTTP 状态码。

    Attributes:
        url: 本次请求的 URL。
        status_code: 服务器返回的 HTTP 状态码。
        retry_after: 若响应带 ``Retry-After`` 且状态码可重试，则为解析出的等待秒数，
            否则为 ``None``（仅供模块内部决定重试间隔使用）。
    """

    def __init__(
        self,
        message: str,
        url: str = "",
        status_code: int = 0,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.status_code = status_code
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# 请求头与重试策略辅助函数
# ---------------------------------------------------------------------------


def _build_headers(user_agent: str, custom: Mapping[str, str] | None) -> dict[str, str]:
    """合并默认请求头与调用方自定义请求头。

    - 默认头包含 User-Agent、Accept、Accept-Language；
    - 自定义头大小写不敏感地覆盖同名默认头（例如只覆盖 User-Agent 时，
      Accept 与 Accept-Language 仍会保留）；
    - 值为 ``None`` 或空键名的自定义项被忽略。
    """
    headers: dict[str, str] = {
        "User-Agent": user_agent,
        "Accept": _DEFAULT_ACCEPT,
        "Accept-Language": _DEFAULT_ACCEPT_LANGUAGE,
    }
    if not custom:
        return headers

    # 记录“小写键名 -> 当前实际键名”，用于大小写不敏感地替换默认头。
    current_keys: dict[str, str] = {key.lower(): key for key in headers}
    for raw_key, raw_value in custom.items():
        if raw_value is None:
            continue
        key = str(raw_key).strip()
        if not key:
            continue
        lower_key = key.lower()
        existing = current_keys.get(lower_key)
        if existing is not None and existing in headers and existing != key:
            del headers[existing]
        headers[key] = str(raw_value)
        current_keys[lower_key] = key
    return headers


def _is_retryable_status(status_code: int) -> bool:
    """判断状态码是否值得重试：仅 429 与 5xx。"""
    return status_code == 429 or 500 <= status_code < 600


def _is_latin1_encoding(encoding: str) -> bool:
    """判断编码名是否等价于 ISO-8859-1 / latin-1。

    ``requests`` 对未声明 charset 的 ``text/*`` 响应会默认给出 ``ISO-8859-1``，
    中文页面若直接按 latin-1 解码必然乱码，因此这里把它视为“不可靠编码”。
    """
    try:
        return codecs.lookup(encoding).name == "iso8859-1"
    except (LookupError, ValueError):
        return False


def _parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After`` 响应头，返回需要等待的秒数；无法解析时返回 ``None``。

    支持两种格式：非负数字秒数，以及 HTTP-date（RFC 7231）。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        # NaN 或负数视为无效；0 表示可以立即重试。
        if math.isnan(seconds) or seconds < 0:
            return None
        return seconds

    try:
        target = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    delay = (target - datetime.now(UTC)).total_seconds()
    return max(0.0, delay)


def _compute_delay(
    attempt: int,
    backoff: float,
    max_backoff: float,
    retry_after: float | None,
) -> float:
    """计算下一次重试前的等待秒数。

    Args:
        attempt: 刚刚失败的尝试序号（从 1 开始）。
        backoff: 基础退避秒数，可为 0。
        max_backoff: 退避上限（来自 ``config.settings.http_backoff_max_seconds``）。
        retry_after: 服务器通过 ``Retry-After`` 指定的等待秒数，可为 ``None``。

    第 n 次重试前等待 ``backoff * 2 ** (n - 1)``，并封顶到 ``max_backoff``；
    若响应给出了 ``Retry-After``，优先采用它，同时受 ``max_backoff`` 与
    ``_MAX_RETRY_AFTER_SECONDS`` 双重上限保护。
    """
    if retry_after is not None:
        return max(0.0, min(retry_after, max_backoff, _MAX_RETRY_AFTER_SECONDS))
    delay = backoff * (2 ** (attempt - 1))
    return max(0.0, min(delay, max_backoff))


def _parse_content_length(value: str | None) -> int | None:
    """解析 Content-Length；缺失或非法时返回 ``None``。"""
    if value is None:
        return None
    try:
        length = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return length if length >= 0 else None


def _truncate_reason(text: str, limit: int = 300) -> str:
    """压缩并截断异常原因文本，避免异常消息和日志过长。"""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


# ---------------------------------------------------------------------------
# 页面编码识别
# ---------------------------------------------------------------------------


def _sniff_meta_charset(raw: bytes) -> str:
    """从 HTML 前若干字节中嗅探 ``<meta charset>`` 声明的编码；未找到返回空串。"""
    match = _META_CHARSET_RE.search(raw[:_META_SNIFF_BYTES])
    if match is None:
        return ""
    return match.group(1).decode("ascii", errors="ignore").strip()


def _detect_with_charset_normalizer(raw: bytes) -> str:
    """用 charset_normalizer（requests 的默认编码检测库）推断编码；不可用时返回空串。"""
    try:
        from charset_normalizer import from_bytes
    except ImportError:
        return ""
    try:
        best = from_bytes(raw).best()
    except Exception:  # pragma: no cover - 第三方检测库的意外异常不应影响抓取
        logger.debug("charset_normalizer 检测编码失败，继续尝试其他回退方案", exc_info=True)
        return ""
    encoding = getattr(best, "encoding", "") if best is not None else ""
    return str(encoding or "")


def _detect_with_chardet(raw: bytes) -> str:
    """用 chardet 推断编码（兼容以 chardet 作为 requests 检测后端的旧环境）；不可用时返回空串。"""
    try:
        import chardet
    except ImportError:
        return ""
    try:
        detected = chardet.detect(raw)
    except Exception:  # pragma: no cover - 同上
        logger.debug("chardet 检测编码失败，继续尝试其他回退方案", exc_info=True)
        return ""
    return str(detected.get("encoding") or "")


def _detect_apparent_encoding(raw: bytes) -> str:
    """基于字节内容做编码统计推断，等价于 ``requests.Response.apparent_encoding``。

    这里不直接使用 ``response.apparent_encoding``，因为流式读取场景下该属性会
    触发整包读取，绕过 ``max_bytes`` 保护；改用同一套底层库对已读取的字节做检测。
    优先 charset_normalizer，必要时退回 chardet；两者都不可用时返回空串。
    """
    return _detect_with_charset_normalizer(raw) or _detect_with_chardet(raw)


def _try_decode(raw: bytes, encoding: str) -> str | None:
    """尝试用指定编码严格解码；编码未知或存在非法字节时返回 ``None``。"""
    if not encoding:
        return None
    try:
        return raw.decode(encoding)
    except (UnicodeDecodeError, LookupError, ValueError):
        return None


def _is_gb_family(encoding: str) -> bool:
    """判断编码是否属于 GB 系列（GB18030 / GBK / GB2312 等）。"""
    try:
        name = codecs.lookup(encoding).name
    except (LookupError, ValueError):
        return False
    return name.startswith("gb") or name in {"cp936", "hz"}


def _looks_like_gb18030_mojibake(text: str) -> bool:
    """判断按 GB18030 解码出的文本是否带有明显乱码特征。

    Big5 等页面的字节流往往也能被 GB18030 严格解码，但会混入假名、私用区字符或 CJK
    部首补充字符（例如 Big5 的 A4-A9 区在 GBK 中对应假名区）。而正常的中文 GBK/GB18030
    文本不会出现这些字符，因此可据此在 GB18030 与统计推断之间切换。
    """
    return _SUSPICIOUS_MOJIBAKE_RE.search(text) is not None


def _decode_body(raw: bytes, header_encoding: str | None) -> str:
    """把响应体字节解码为文本，优先保证中文页面不乱码。

    解码策略：
    1. 响应头声明的非 latin-1 编码（例如 ``charset=gbk`` / ``charset=utf-8``）优先；
    2. UTF-8（带 BOM 时用 utf-8-sig）——自校验能力强，是中文页面最可靠的候选；
    3. HTML ``<meta charset>`` 声明（对未声明响应头的 Big5 等页面有效）；
    4. 未声明编码的东亚多字节页面：在 GB18030（GBK / GB2312 超集）与
       apparent_encoding 的统计推断结果之间择一：
       - 短 GBK 文本常被统计推断误判为 cp949 / big5hkscs，因此默认优先 GB18030；
       - 若 GB18030 解码结果带有假名/私用区等乱码特征（典型如 Big5 页面），
         且统计推断给出了非 GB 系列的编码，则改用统计推断结果；
    5. 以上均无法严格解码时（例如响应在中文多字节字符中间被截断），用最有希望的
       候选编码带替换符解码；最后退回不会失败的 latin-1。

    统计推断只在 UTF-8 / 显式声明 / meta 声明都未命中时才计算，避免对绝大多数页面
    重复做编码检测。
    """
    header = (header_encoding or "").strip()
    explicit = header if header and not _is_latin1_encoding(header) else ""
    meta = _sniff_meta_charset(raw)
    if meta and _is_latin1_encoding(meta):
        meta = ""

    # 第 1 步：高确定性候选，严格解码成功即返回。
    confident: list[str] = []

    def add(encoding: str) -> None:
        """按顺序加入候选编码并去重（忽略大小写）。"""
        if not encoding:
            return
        lowered = encoding.lower()
        if not any(existing.lower() == lowered for existing in confident):
            confident.append(encoding)

    if raw.startswith(codecs.BOM_UTF8):
        add("utf-8-sig")
    add(explicit)
    add("utf-8")
    add(meta)

    for encoding in confident:
        text = _try_decode(raw, encoding)
        if text is not None:
            return text.lstrip("\ufeff")

    # 第 2 步：未声明编码的中文/东亚页面，在 GB18030 与统计推断之间选择。
    # 统计推断开销较大，只在 GB18030 解码失败或结果明显是乱码时才计算。
    gb_text = _try_decode(raw, "gb18030")
    gb_looks_wrong = gb_text is not None and _looks_like_gb18030_mojibake(gb_text)
    apparent = (
        _detect_apparent_encoding(raw) if (gb_text is None or gb_looks_wrong) else ""
    )
    apparent_text = (
        _try_decode(raw, apparent)
        if apparent and not _is_latin1_encoding(apparent)
        else None
    )

    if gb_text is not None:
        if gb_looks_wrong and apparent_text is not None and not _is_gb_family(apparent):
            # GB18030 虽然能解码但明显是乱码（典型如 Big5），采用统计推断结果。
            return apparent_text.lstrip("\ufeff")
        return gb_text.lstrip("\ufeff")

    if apparent_text is not None:
        # GB18030 无法严格解码（例如 cp1252 等单字节西文页面），采用统计推断结果。
        return apparent_text.lstrip("\ufeff")

    # 第 3 步：严格解码全部失败（例如响应被截断在多字节字符中间）：带替换字符解码。
    for encoding in (explicit, meta, apparent, "utf-8"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding, errors="replace").lstrip("\ufeff")
        except (LookupError, ValueError):
            continue
    return raw.decode("latin-1")


# ---------------------------------------------------------------------------
# 单次请求与异常转换
# ---------------------------------------------------------------------------


def _translate_request_exception(
    exc: Exception,
    *,
    url: str,
    attempt: int,
    total_attempts: int,
    timeout: float,
) -> FetchError:
    """把 requests 异常转换为本模块定义的 Fetch* 异常，不向调用方泄漏原始异常类型。"""
    tries = f"第 {attempt}/{total_attempts} 次尝试，已重试 {attempt - 1} 次"

    if isinstance(exc, requests.exceptions.Timeout):
        return FetchTimeoutError(
            f"请求 {url} 超时：{timeout:g} 秒内未完成（{tries}）"
        )

    if isinstance(
        exc, (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError)
    ):
        reason = _truncate_reason(str(exc)) or type(exc).__name__
        return FetchConnectionError(f"请求 {url} 连接失败：{reason}（{tries}）")

    if isinstance(exc, requests.exceptions.HTTPError):
        response = getattr(exc, "response", None)
        status_code = int(getattr(response, "status_code", 0) or 0)
        return FetchHTTPError(
            f"请求 {url} 失败：HTTP 状态码 {status_code}（{tries}）",
            url=url,
            status_code=status_code,
        )

    if isinstance(exc, _NON_RETRYABLE_REQUEST_ERRORS):
        reason = _truncate_reason(str(exc)) or type(exc).__name__
        return FetchError(
            f"请求 {url} 失败：{type(exc).__name__}：{reason}（未重试）"
        )

    # 其他未归类的 requests 异常按网络连接类错误处理：转换类型、允许重试。
    reason = _truncate_reason(str(exc)) or type(exc).__name__
    return FetchConnectionError(
        f"请求 {url} 连接失败：{type(exc).__name__}：{reason}（{tries}）"
    )


def _perform_request(
    url: str,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
    attempt: int,
    total_attempts: int,
) -> tuple[bytes, str]:
    """执行一次 HTTP GET 并读取响应体。

    返回 ``(响应体字节, 响应头推断出的编码名)``；仅状态码 200 且响应体不超过
    ``max_bytes`` 时正常返回，否则抛出对应的 Fetch* 异常。
    """
    try:
        response = requests.get(
            url,
            headers=headers,
            timeout=timeout,
            stream=True,
            allow_redirects=True,
        )
    except requests.exceptions.RequestException as exc:
        raise _translate_request_exception(
            exc, url=url, attempt=attempt, total_attempts=total_attempts, timeout=timeout
        ) from exc
    except UnicodeError as exc:
        # requests/urllib3 只能发送 latin-1 请求头；自定义头里有中文等字符时会在发送前
        # 抛 UnicodeEncodeError。它不是 requests 异常，但同样不应泄漏给调用方；重试无意义。
        reason = _truncate_reason(str(exc)) or type(exc).__name__
        raise FetchError(
            f"请求 {url} 失败：请求头包含无法按 latin-1 编码的字符（{reason}），未重试"
        ) from exc

    try:
        status_code = int(response.status_code)
        header_encoding = response.encoding or ""
        if status_code != 200:
            retry_after: float | None = None
            if _is_retryable_status(status_code):
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            raise FetchHTTPError(
                f"请求 {url} 失败：HTTP 状态码 {status_code}"
                f"（第 {attempt}/{total_attempts} 次尝试，已重试 {attempt - 1} 次）",
                url=url,
                status_code=status_code,
                retry_after=retry_after,
            )

        content_length = _parse_content_length(response.headers.get("Content-Length"))
        if content_length is not None and content_length > max_bytes:
            raise FetchError(
                f"请求 {url} 失败：响应体 {content_length} 字节，"
                f"超过上限 {max_bytes} 字节，已中止下载"
            )

        chunks: list[bytes] = []
        received = 0
        try:
            for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                if not chunk:
                    continue
                received += len(chunk)
                if received > max_bytes:
                    raise FetchError(
                        f"请求 {url} 失败：响应体超过上限 {max_bytes} 字节"
                        f"（已读取 {received} 字节），已中止下载"
                    )
                chunks.append(chunk)
        except requests.exceptions.RequestException as exc:
            raise _translate_request_exception(
                exc,
                url=url,
                attempt=attempt,
                total_attempts=total_attempts,
                timeout=timeout,
            ) from exc

        return b"".join(chunks), header_encoding
    finally:
        # 无论成功、失败还是超限，都关闭连接，避免连接池泄漏。
        try:
            response.close()
        except Exception:  # pragma: no cover - 关闭响应失败不应覆盖主异常
            logger.debug("关闭 HTTP 响应失败：%s", url, exc_info=True)


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def fetch(
    url: str,
    headers: Mapping[str, str] | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    backoff: float | None = None,
    max_bytes: int | None = None,
) -> str:
    """抓取网页并返回解码后的 HTML 文本。

    Args:
        url: 目标网址（http/https）。
        headers: 自定义请求头；大小写不敏感地覆盖默认头，未覆盖的默认头继续保留。
        timeout: 单次请求超时秒数；默认读取 ``config.settings.http_timeout``。
        retries: 重试次数（总尝试次数 = retries + 1）；默认读取
            ``config.settings.http_max_retries``（默认 3，即最多 4 次尝试）。
        backoff: 指数退避的基础秒数，可为 0；默认读取
            ``config.settings.http_backoff_seconds``。第 n 次重试前等待
            ``backoff * 2 ** (n - 1)``，并封顶到
            ``config.settings.http_backoff_max_seconds``。
        max_bytes: 响应体字节数上限；默认读取 ``config.settings.http_max_bytes``。
            超过上限时立即中止下载并抛出 ``FetchError``（不重试）。

    Returns:
        解码后的 HTML 文本（仅当 HTTP 状态码为 200 时返回）。

    Raises:
        FetchTimeoutError: 超时且重试耗尽。
        FetchConnectionError: 连接失败且重试耗尽。
        FetchHTTPError: 非 200 状态码；携带 ``url`` 与 ``status_code`` 属性。
            4xx（429 除外）不重试；429 与 5xx 重试，耗尽后抛出。
        FetchError: 响应体超过 ``max_bytes``，或 URL/请求头本身非法等不可重试错误。
        ValueError: ``timeout`` 不大于 0（调用参数错误，不发起网络请求）。
    """
    settings = config.settings
    timeout_value = float(settings.http_timeout if timeout is None else timeout)
    retries_value = int(settings.http_max_retries if retries is None else retries)
    backoff_value = float(settings.http_backoff_seconds if backoff is None else backoff)
    max_backoff_value = max(0.0, float(settings.http_backoff_max_seconds))
    max_bytes_value = int(settings.http_max_bytes if max_bytes is None else max_bytes)

    if timeout_value <= 0:
        raise ValueError(f"timeout 必须大于 0，当前为 {timeout_value}")
    if retries_value < 0:
        logger.warning("retries=%s 为负数，按 0 处理：%s", retries_value, url)
        retries_value = 0
    if backoff_value < 0:
        logger.warning("backoff=%s 为负数，按 0 处理：%s", backoff_value, url)
        backoff_value = 0.0
    # max_bytes=0 合法：此时空响应可通过，任何非空响应都会被判定为超限。
    max_bytes_value = max(0, max_bytes_value)

    user_agent = str(settings.user_agent or config.DEFAULT_USER_AGENT)
    request_headers = _build_headers(user_agent, headers)
    total_attempts = retries_value + 1

    attempt = 1
    pending_delay = 0.0
    while True:
        if attempt > 1 and pending_delay > 0:
            logger.info(
                "等待 %.2f 秒后进行第 %d/%d 次尝试：%s",
                pending_delay,
                attempt,
                total_attempts,
                url,
            )
            time.sleep(pending_delay)

        try:
            raw, header_encoding = _perform_request(
                url,
                request_headers,
                timeout_value,
                max_bytes_value,
                attempt,
                total_attempts,
            )
        except FetchHTTPError as exc:
            retryable = _is_retryable_status(exc.status_code)
            if not retryable:
                # 404 等 4xx：重试没有意义，记录日志后立即抛出。
                logger.error(
                    "抓取失败（第 %d/%d 次尝试）%s：HTTP 状态码 %d，不可重试",
                    attempt,
                    total_attempts,
                    url,
                    exc.status_code,
                )
                raise
            if attempt >= total_attempts:
                logger.error(
                    "抓取失败（第 %d/%d 次尝试）%s：HTTP 状态码 %d，重试次数已用尽",
                    attempt,
                    total_attempts,
                    url,
                    exc.status_code,
                )
                raise
            pending_delay = _compute_delay(
                attempt, backoff_value, max_backoff_value, exc.retry_after
            )
            logger.warning(
                "抓取失败（第 %d/%d 次尝试）%s：HTTP 状态码 %d，%.2f 秒后重试",
                attempt,
                total_attempts,
                url,
                exc.status_code,
                pending_delay,
            )
            attempt += 1
            continue
        except (FetchTimeoutError, FetchConnectionError) as exc:
            if attempt >= total_attempts:
                logger.error(
                    "抓取失败（第 %d/%d 次尝试）%s：%s，重试次数已用尽",
                    attempt,
                    total_attempts,
                    url,
                    exc,
                )
                raise
            pending_delay = _compute_delay(
                attempt, backoff_value, max_backoff_value, None
            )
            logger.warning(
                "抓取失败（第 %d/%d 次尝试）%s：%s；%.2f 秒后重试",
                attempt,
                total_attempts,
                url,
                exc,
                pending_delay,
            )
            attempt += 1
            continue
        except FetchError as exc:
            # 响应体超限、URL 非法等确定性错误：不重试，记录后直接抛出。
            logger.error(
                "抓取失败（第 %d/%d 次尝试）%s：%s", attempt, total_attempts, url, exc
            )
            raise

        return _decode_body(raw, header_encoding)
