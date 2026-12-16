"""网页解析模块：从 HTML 中提取标题与正文纯文本。

对外接口：
- ``parse(html, url, title_selector="", content_selector="") -> dict``

返回字典只包含 ``title``、``content``、``url`` 三个键。解析过程对页面结构异常、
非法 CSS 选择器、空响应等情况都做兜底处理，不会向调用方抛出异常。

提取规则：
- 先移除 ``script`` / ``style`` / ``noscript`` / ``template`` / ``iframe`` / ``svg`` /
  ``canvas`` 以及 HTML 注释；
- 标题：``title_selector`` 为空时取 ``<title>``；非空时取所有匹配元素的文本，
  去重后用中文分号 ``；`` 连接；选择器非法或匹配不到有效文本时记录警告并回退到 ``<title>``；
- 正文：``content_selector`` 为空时清理 ``nav`` / ``header`` / ``footer`` / ``aside`` /
  ``form`` / ``menu`` 等噪声后取 ``<body>``（没有 ``<body>`` 时取整页）；非空时取所有
  匹配元素的文本，按文档顺序用空行连接并去重；选择器非法或匹配不到有效文本时记录警告
  并回退到正文默认提取；
- 文本归一化：压缩连续空白、去掉空行；块级元素之间保留换行，行内元素直接拼接，
  因此 ``<p>你好 <b>世界</b></p>`` 会得到 ``你好 世界`` 而不是被拆成两行。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from bs4 import BeautifulSoup, Comment, Doctype, NavigableString, Tag

logger = logging.getLogger(__name__)

# 与正文无关、需要整体移除的标签（不区分大小写，BeautifulSoup 会统一为小写标签名）
_REMOVED_TAGS: tuple[str, ...] = (
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "svg",
    "canvas",
)

# 回退到 <body> 提取正文时需要清理的页面噪声标签
_NOISE_TAGS: tuple[str, ...] = ("nav", "header", "footer", "aside", "form", "menu")

# 会把文本自然分段的块级标签：提取时在它们前后插入换行
_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "center",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "html",
        "li",
        "main",
        "menu",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)


# ---------------------------------------------------------------------------
# 文本归一化
# ---------------------------------------------------------------------------


def _normalize_text(text: str) -> str:
    """归一化纯文本：统一换行、压缩行内空白、去掉空行与首尾空白。"""
    if not text:
        return ""
    cleaned = (
        text.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u200b", "")  # 零宽空格
        .replace("\ufeff", "")  # BOM
    )
    lines: list[str] = []
    for line in cleaned.split("\n"):
        normalized = re.sub(r"\s+", " ", line).strip()
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _normalize_title(text: str) -> str:
    """归一化标题：把换行也压缩为单个空格，保证标题是单行文本。"""
    return _normalize_text(text).replace("\n", " ").strip()


# ---------------------------------------------------------------------------
# HTML 清理与文本提取
# ---------------------------------------------------------------------------


def _normalize_selector(value: Any) -> str:
    """把选择器参数归一化为去掉首尾空白的字符串；``None`` 视为空选择器。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return value.strip()


def _select(
    soup: BeautifulSoup, selector: str, label: str, url: str
) -> list[Tag] | None:
    """执行 CSS 选择器；选择器非法时记录警告并返回 ``None``。

    soupsieve 对语法错误会抛出 ``SelectorSyntaxError``，对不支持的伪类等也可能抛出
    其他异常，这里统一捕获，保证解析流程不中断。
    """
    try:
        return list(soup.select(selector))
    except Exception as exc:  # noqa: BLE001 - 选择器异常种类较多，统一兜底
        logger.warning(
            "%s选择器非法或无法执行（%r），将回退到默认提取：%s（%s: %s）",
            label,
            selector,
            url,
            type(exc).__name__,
            exc,
        )
        return None


def _remove_non_content(soup: BeautifulSoup) -> None:
    """移除注释与脚本、样式等非正文标签，原地修改 soup。"""
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()
    for tag_name in _REMOVED_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()


def _remove_noise(soup: BeautifulSoup) -> None:
    """移除导航、页眉、页脚等页面噪声标签，原地修改 soup。"""
    for tag_name in _NOISE_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()


def _extract_text(node: Any) -> str:
    """递归提取节点下的可见文本并归一化。

    行走规则：
    - 注释、DOCTYPE、声明、处理指令等非正文节点直接跳过；
    - ``<br>`` 记为换行；
    - 块级标签在进入与离开时各插入一个换行，行内标签直接拼接子节点文本；
    - 最终交给 ``_normalize_text`` 压缩空白、去掉空行。
    """
    parts: list[str] = []

    def walk(current: Any) -> None:
        if isinstance(current, Comment):
            return
        if isinstance(current, Doctype):
            return
        if isinstance(current, NavigableString):
            # Declaration / ProcessingInstruction / CData 等特殊字符串节点：
            # 只保留普通文本节点，避免把 "<!DOCTYPE html>" 之类的标记文本带入正文。
            if type(current) is not NavigableString:
                return
            parts.append(str(current))
            return
        if not isinstance(current, Tag):
            return
        name = (current.name or "").lower()
        if name == "br":
            parts.append("\n")
            return
        is_block = name in _BLOCK_TAGS
        if is_block:
            parts.append("\n")
        for child in current.children:
            walk(child)
        if is_block:
            parts.append("\n")

    walk(node)
    return _normalize_text("".join(parts))


# ---------------------------------------------------------------------------
# 标题与正文提取
# ---------------------------------------------------------------------------


def _extract_title(soup: BeautifulSoup, title_selector: str, url: str) -> str:
    """提取标题：优先按 title_selector 匹配多个元素，失败时回退到 ``<title>``。"""
    selector = _normalize_selector(title_selector)
    if selector:
        elements = _select(soup, selector, "标题", url)
        if elements is not None:
            texts: list[str] = []
            seen: set[str] = set()
            for element in elements:
                text = _normalize_title(_extract_text(element))
                if text and text not in seen:
                    seen.add(text)
                    texts.append(text)
            if texts:
                return "；".join(texts)
            logger.warning(
                "标题选择器 %r 未提取到有效文本，回退到 <title>：%s", selector, url
            )

    title_tag = soup.find("title")
    if title_tag is not None:
        return _normalize_title(_extract_text(title_tag))
    return ""


def _extract_content(soup: BeautifulSoup, content_selector: str, url: str) -> str:
    """提取正文：优先按 content_selector 匹配多个元素，失败时回退到页面正文。"""
    selector = _normalize_selector(content_selector)
    if selector:
        elements = _select(soup, selector, "正文", url)
        if elements is not None:
            blocks: list[str] = []
            seen: set[str] = set()
            for element in elements:
                text = _extract_text(element)
                if text and text not in seen:
                    seen.add(text)
                    blocks.append(text)
            if blocks:
                # 多个匹配区域按出现顺序用空行连接
                return "\n\n".join(blocks)
            logger.warning(
                "正文选择器 %r 未提取到有效文本，回退到页面正文：%s", selector, url
            )

    # 回退：清理页面噪声后取 <body>；没有 body 时退回整页。
    _remove_noise(soup)
    root: Any = soup.body if soup.body is not None else soup
    return _extract_text(root)


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def parse(
    html: str,
    url: str,
    title_selector: str = "",
    content_selector: str = "",
) -> dict[str, str]:
    """解析 HTML，返回标题、正文纯文本与原始 URL。

    Args:
        html: 网页 HTML 文本（也容忍 ``bytes`` 或 ``None``）。
        url: 页面地址，原样回填到结果中。
        title_selector: 标题 CSS 选择器；为空时取 ``<title>``。
        content_selector: 正文 CSS 选择器；为空时取 ``<body>``（清理噪声后）。

    Returns:
        仅含 ``title``、``content``、``url`` 三个键的字典；``title`` 与 ``content``
        均为归一化后的纯文本，正文为空时 ``content`` 为 ``""``。

    Notes:
        本函数不会因为页面结构异常或非法选择器而抛异常：选择器非法/无匹配时记录
        warning 并回退到默认提取；极端情况下返回空标题与空正文。
    """
    safe_url = "" if url is None else str(url)
    try:
        if html is None:
            markup: Any = ""
        elif isinstance(html, (bytes, bytearray)):
            markup = bytes(html)
        elif isinstance(html, str):
            markup = html
        else:
            markup = str(html)

        soup = BeautifulSoup(markup, "lxml")
        _remove_non_content(soup)

        # 注意顺序：先提取标题，再做正文回退时的噪声清理，
        # 这样 title_selector 仍可匹配 <header> 内的标题元素。
        title = _extract_title(soup, title_selector, safe_url)
        content = _extract_content(soup, content_selector, safe_url)
        return {"title": title, "content": content, "url": safe_url}
    except Exception as exc:  # noqa: BLE001 - 解析必须对调用方永不抛异常
        logger.warning(
            "解析页面失败，返回空结果：%s（%s: %s）", safe_url, type(exc).__name__, exc
        )
        return {"title": "", "content": "", "url": safe_url}
