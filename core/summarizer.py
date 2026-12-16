"""AI 摘要模块。

职责：
1. 调用 OpenAI 兼容接口，把网页标题、正文与链接整理成中文摘要；
2. 对超时、连接失败、限流、服务端错误等瞬时问题做有上限的指数退避重试，
   对 400/401/403 等不可重试错误立即停止；
3. 任何异常都不向上抛出，最终统一退回“正文前 200 字”的降级摘要，
   保证监控流程不中断。

所有配置都在调用时从 ``config.settings`` 读取（而不是在导入时缓存），
这样运行期修改配置或测试中替换 ``config.settings`` 都能立即生效。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import openai

import config

logger = logging.getLogger(__name__)

# 记录导入时的原始构造器，用于兼容两种测试替换方式：
# ``monkeypatch.setattr(summarizer, "OpenAI", Fake)`` 与
# ``monkeypatch.setattr(openai, "OpenAI", Fake)``。
_ORIGINAL_OPENAI_FACTORY = openai.OpenAI
OpenAI = openai.OpenAI

# 摘要提示词模板：与项目需求逐字一致，仅 {title} / {content} / {url} 为占位符。
SUMMARY_PROMPT_TEMPLATE = """你是一名信息摘要助手。请根据下面的网页内容生成中文摘要，要求：
1. 第一行写标题；
2. 用 2-3 个要点概括核心信息，每个要点一句话，不超过 40 字；
3. 末尾附上原文链接；
4. 只基于给定内容总结，不补充、不编造、不发表评论；
5. 总字数控制在 150 字以内。
网页标题：{title}
网页内容：{content}
原文链接：{url}"""

# 降级摘要最多保留的正文字符数（规范化空白后）。
FALLBACK_CONTENT_CHARS = 200

# 正文被截断后追加在提示词正文末尾的提示，不修改模板其他文字。
CONTENT_TRUNCATED_NOTICE = "\n（内容过长，已截断）"

# 正文为空时降级摘要中的占位文案。
EMPTY_CONTENT_PLACEHOLDER = "（正文为空）"

# 日志里错误描述的最大长度，避免错误信息过长淹没日志。
_MAX_ERROR_LOG_CHARS = 200


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _to_text(value: Any) -> str:
    """把任意值安全转换成字符串；``None`` 转为空串。"""

    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _normalize_whitespace(text: str) -> str:
    """把连续空白（含换行、制表符）压缩成单个空格，并去掉首尾空白。"""

    return " ".join(text.split())


def _get_field(obj: Any, key: str) -> Any:
    """兼容字典与对象两种形态读取字段，便于处理 SDK 返回值与测试桩。"""

    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _llm_configured(settings: Any) -> bool:
    """判断大模型关键配置是否齐全。

    优先使用 ``Settings.llm_configured``；若传入的是不含该属性的简化配置
    对象（例如测试桩），则按三个关键字段自行判断。
    """

    flag = getattr(settings, "llm_configured", None)
    if isinstance(flag, bool):
        return flag
    return bool(
        getattr(settings, "llm_base_url", "")
        and getattr(settings, "llm_api_key", "")
        and getattr(settings, "llm_model", "")
    )


def _sleep(seconds: float) -> None:
    """可注入的等待封装；等待时间不大于 0 时不真正休眠（测试中 base=0）。"""

    if seconds > 0:
        time.sleep(seconds)


def _describe_error(exc: BaseException) -> str:
    """生成不含请求正文与密钥的错误描述，供日志与降级流程使用。"""

    status_code = getattr(exc, "status_code", None)
    name = type(exc).__name__
    try:
        message = _normalize_whitespace(_to_text(exc))[:_MAX_ERROR_LOG_CHARS]
    except Exception:  # noqa: BLE001 - 异常对象的 __str__ 自身出错时也不能再抛出
        message = ""
    if status_code is not None:
        prefix = f"{name}（HTTP {status_code}）"
        return f"{prefix}：{message}" if message else prefix
    return f"{name}：{message}" if message else name


def _create_client(**kwargs: Any) -> Any:
    """创建 OpenAI 客户端，兼容替换 ``summarizer.OpenAI`` 或 ``openai.OpenAI``。"""

    factory: Any = OpenAI
    if factory is _ORIGINAL_OPENAI_FACTORY and openai.OpenAI is not _ORIGINAL_OPENAI_FACTORY:
        factory = openai.OpenAI
    return factory(**kwargs)


# ---------------------------------------------------------------------------
# 降级摘要
# ---------------------------------------------------------------------------


def build_fallback_summary(title: str, content: str, url: str) -> str:
    """构建降级摘要：正文规范化空白后取前 200 个字符。

    输出格式（标题或链接为空时省略对应行）::

        标题：{title}
        摘要（自动降级）：{正文前 200 字}
        原文链接：{url}

    正文为空时使用“（正文为空）”占位；正文最多保留 200 个字符。
    """

    clean_title = _normalize_whitespace(_to_text(title))
    normalized_content = _normalize_whitespace(_to_text(content))
    clean_url = _to_text(url).strip()

    excerpt = (
        normalized_content[:FALLBACK_CONTENT_CHARS]
        if normalized_content
        else EMPTY_CONTENT_PLACEHOLDER
    )

    lines: list[str] = []
    if clean_title:
        lines.append(f"标题：{clean_title}")
    lines.append(f"摘要（自动降级）：{excerpt}")
    if clean_url:
        lines.append(f"原文链接：{clean_url}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 提示词与响应处理
# ---------------------------------------------------------------------------


def _truncate_content_for_prompt(content: str, max_chars: Any) -> str:
    """把送入模型的正文截断到 ``max_chars`` 个字符（保留首部）。

    超长时在截断后的正文末尾追加“内容过长，已截断”提示；提示追加在正文
    之后，模板本身的文字保持不变。
    """

    try:
        limit = max(0, int(max_chars))
    except (TypeError, ValueError):
        # 配置值异常时退化为不截断，交由提示词与 max_tokens 控制长度。
        return content
    if len(content) <= limit:
        return content
    return content[:limit] + CONTENT_TRUNCATED_NOTICE


def _extract_summary_text(response: Any) -> str:
    """从 chat.completions 响应中取出助手回复文本；取不到时返回空串。

    空串会被上层视为“空响应”，从而进入重试或降级流程。
    """

    choices = _get_field(response, "choices")
    if not isinstance(choices, (list, tuple)) or not choices:
        return ""
    message = _get_field(choices[0], "message")
    content = _get_field(message, "content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, (list, tuple)):
        # 兼容分段内容（例如 [{"type": "text", "text": "..."}]）的返回形式。
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            text = _get_field(item, "text")
            if isinstance(text, str):
                parts.append(text)
        return "".join(parts).strip()
    return _to_text(content).strip()


def _postprocess_summary(text: str, title: str, url: str) -> str:
    """规整模型输出：补原文链接、补标题，不硬截断正文。

    - 去掉首尾空白；
    - 若摘要中不含原文链接，在末尾补一行 ``原文链接：{url}``；
    - 若标题非空且摘要中未出现标题，在第一行前补 ``标题：{title}``；
    - 不截断模型输出，避免把链接或句子截坏。
    """

    summary = _to_text(text).strip()
    if not summary:
        return ""
    if url and url not in summary:
        summary = f"{summary}\n原文链接：{url}"
    if title and title not in summary:
        summary = f"标题：{title}\n{summary}"
    return summary


# ---------------------------------------------------------------------------
# 重试与调用
# ---------------------------------------------------------------------------


def _is_retriable_error(exc: BaseException) -> bool:
    """判断异常是否属于可以重试的瞬时错误。

    可重试：超时、连接失败、限流、服务端 5xx，以及 HTTP 429/5xx 的
    ``APIStatusError``；400/401/403 等客户端错误不重试。
    """

    if isinstance(exc, openai.APITimeoutError):
        return True
    if isinstance(exc, openai.APIConnectionError):
        return True
    if isinstance(exc, openai.RateLimitError):
        return True
    if isinstance(exc, openai.InternalServerError):
        return True
    if isinstance(exc, openai.APIStatusError):
        status_code = getattr(exc, "status_code", None)
        return status_code == 429 or (
            isinstance(status_code, int) and 500 <= status_code <= 599
        )
    return False


def _request_summary(prompt: str, settings: Any) -> str | None:
    """调用大模型并返回原始摘要文本；最终失败返回 ``None``。

    重试策略：首次调用 + 最多 ``llm_max_retries`` 次重试；每次重试前按
    ``llm_retry_base_seconds * 2 ** attempt`` 指数退避。只重试瞬时错误；
    空响应同样视为失败并进入重试。客户端在 ``finally`` 中关闭，关闭异常
    被忽略。
    """

    try:
        max_retries = max(0, int(getattr(settings, "llm_max_retries", 0) or 0))
    except (TypeError, ValueError):
        max_retries = 0
    try:
        retry_base = max(
            0.0, float(getattr(settings, "llm_retry_base_seconds", 0.0) or 0.0)
        )
    except (TypeError, ValueError):
        retry_base = 0.0

    client: OpenAI | None = None
    try:
        client = _create_client(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=getattr(settings, "llm_timeout", 60.0),
            max_retries=0,
        )
        total_attempts = max_retries + 1
        for attempt in range(total_attempts):
            is_last_attempt = attempt >= max_retries
            try:
                response = client.chat.completions.create(
                    model=settings.llm_model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=getattr(settings, "llm_temperature", 0.2),
                    max_tokens=getattr(settings, "llm_max_tokens", 512),
                )
                text = _extract_summary_text(response)
            except Exception as exc:  # noqa: BLE001 - 需要按类型区分是否重试
                retriable = _is_retriable_error(exc)
                description = _describe_error(exc)
                if retriable and not is_last_attempt:
                    delay = retry_base * (2**attempt)
                    logger.warning(
                        "大模型调用出现瞬时错误（第 %s/%s 次尝试）：%s；"
                        "%.2f 秒后重试",
                        attempt + 1,
                        total_attempts,
                        description,
                        delay,
                    )
                    _sleep(delay)
                    continue
                reason = (
                    "可重试错误但重试次数已用尽"
                    if retriable
                    else "不可重试错误，立即停止"
                )
                logger.error(
                    "大模型调用失败（第 %s/%s 次尝试，%s）：%s",
                    attempt + 1,
                    total_attempts,
                    reason,
                    description,
                )
                return None

            if text:
                return text

            # 空响应（choices 为空或 content 为空）同样视为失败。
            if not is_last_attempt:
                delay = retry_base * (2**attempt)
                logger.warning(
                    "大模型返回空摘要（第 %s/%s 次尝试）；%.2f 秒后重试",
                    attempt + 1,
                    total_attempts,
                    delay,
                )
                _sleep(delay)
                continue
            logger.error(
                "大模型连续 %s 次返回空摘要，改用降级摘要", total_attempts
            )
            return None
        return None
    except Exception as exc:  # noqa: BLE001 - 初始化客户端等兜底，绝不向上抛出
        logger.error("初始化或调用大模型客户端失败：%s", _describe_error(exc))
        return None
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭异常一律忽略
                logger.debug("关闭大模型客户端时出现异常，已忽略", exc_info=True)


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def summarize(title: str, content: str, url: str) -> str:
    """生成网页摘要；任何异常都不会抛出，最终返回降级摘要。

    参数：
        title: 网页标题，可为空。
        content: 网页正文纯文本，可为空。
        url: 网页原文链接，可为空。

    返回：
        模型生成的摘要（已补链接/标题），或“正文前 200 字”的降级摘要。
    """

    try:
        clean_title = _normalize_whitespace(_to_text(title))
        raw_content = _to_text(content)
        clean_url = _to_text(url).strip()
        settings = config.settings
        if not _llm_configured(settings):
            logger.info(
                "大模型未配置完整（需要 LLM_BASE_URL、LLM_API_KEY、LLM_MODEL），"
                "使用降级摘要"
            )
            return build_fallback_summary(clean_title, raw_content, clean_url)

        truncated_content = _truncate_content_for_prompt(
            raw_content, getattr(settings, "llm_max_content_chars", 6000)
        )
        prompt = SUMMARY_PROMPT_TEMPLATE.format(
            title=clean_title,
            content=truncated_content,
            url=clean_url,
        )
        raw_summary = _request_summary(prompt, settings)
        if raw_summary is None:
            return build_fallback_summary(clean_title, raw_content, clean_url)

        summary = _postprocess_summary(raw_summary, clean_title, clean_url)
        if not summary:
            logger.error("摘要后处理结果为空，使用降级摘要")
            return build_fallback_summary(clean_title, raw_content, clean_url)

        logger.info("AI 摘要生成成功（共 %s 字）", len(summary))
        return summary
    except Exception as exc:  # noqa: BLE001 - 摘要失败不能阻断监控流程
        logger.error("生成摘要时出现未预期错误，使用降级摘要：%s", _describe_error(exc))
        try:
            return build_fallback_summary(title, content, url)
        except Exception:  # noqa: BLE001 - 极端情况下也保证返回字符串
            return "摘要生成失败，请查看日志。"
