"""core.parser 的离线单元测试。

覆盖：无选择器默认提取、单/多选择器、选择器失效与非法 CSS 的优雅回退、script/style 等
非正文标签与注释清理、空白归一化、多个匹配的去重与连接顺序、空正文、无 body 回退、
以及“任何输入都不抛异常”的稳健性。
"""

from __future__ import annotations

import logging

import pytest

from core.parser import parse

URL = "https://example.com/post/1"

# 一份包含常见页面噪声、脚本、样式、注释与多级结构的完整页面
FULL_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="utf-8">
    <title>  示例   页面  标题  </title>
    <script>var secret = "脚本里的秘密";</script>
    <style>.hidden { color: red; }</style>
</head>
<body>
    <header><h1>页眉站点名</h1></header>
    <nav><a href="/">首页</a><a href="/news">新闻</a></nav>
    <main>
        <article class="post">
            <h1 class="post-title">文章标题</h1>
            <div class="post-body">
                <p>第一段  内容</p>
                <p>第二段 <strong>加粗</strong> 文本</p>
            </div>
        </article>
    </main>
    <aside class="sidebar">侧边栏推荐</aside>
    <footer>版权所有 © 示例网站</footer>
    <!-- 这是一段不应出现的注释 -->
</body>
</html>"""

# 无选择器时，清理掉页眉/导航/侧边栏/页脚/脚本/样式/注释后应得到的正文
DEFAULT_BODY_TEXT = "文章标题\n第一段 内容\n第二段 加粗 文本"


def _parser_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    """返回 core.parser 记录的全部日志消息文本。"""
    return [record.getMessage() for record in caplog.records if record.name == "core.parser"]


# ---------------------------------------------------------------------------
# 默认提取（选择器为空）
# ---------------------------------------------------------------------------


def test_parse_without_selectors_uses_title_and_clean_body() -> None:
    """选择器为空：标题取 <title>，正文取清理噪声后的 <body>，且只返回三个键。"""
    result = parse(FULL_PAGE, URL)

    assert set(result.keys()) == {"title", "content", "url"}
    assert result["title"] == "示例 页面 标题"
    assert result["url"] == URL
    assert result["content"] == DEFAULT_BODY_TEXT

    content = result["content"]
    for noise in [
        "页眉站点名",  # header
        "首页",  # nav
        "侧边栏推荐",  # aside
        "版权所有",  # footer
        "脚本里的秘密",  # script
        "color: red",  # style
        "不应出现的注释",  # comment
        "DOCTYPE",  # doctype
    ]:
        assert noise not in content
    # 纯文本中不应残留 HTML 标签
    assert "<" not in content
    assert ">" not in content


# ---------------------------------------------------------------------------
# 单选择器与多选择器
# ---------------------------------------------------------------------------


def test_parse_with_single_selectors() -> None:
    """标题与正文分别按选择器提取，并保留块级元素的换行结构。"""
    result = parse(
        FULL_PAGE,
        URL,
        title_selector="h1.post-title",
        content_selector="div.post-body",
    )

    assert result["title"] == "文章标题"
    assert result["content"] == "第一段 内容\n第二段 加粗 文本"
    assert result["url"] == URL


def test_parse_multiple_matches_are_deduped_and_joined() -> None:
    """标题多匹配用“；”连接去重；正文多匹配按出现顺序用空行连接去重。"""
    html = """<html><head><title>回退标题</title></head><body>
    <h2 class="t">标题一</h2><h2 class="t">标题二</h2><h2 class="t">标题一</h2>
    <div class="c">第一块正文</div><div class="c">第二块正文</div><div class="c">第一块正文</div>
    </body></html>"""

    result = parse(html, URL, title_selector="h2.t", content_selector="div.c")

    assert result["title"] == "标题一；标题二"
    assert result["content"] == "第一块正文\n\n第二块正文"


def test_parse_content_matches_follow_document_order() -> None:
    """组合选择器（逗号）的多个匹配按文档出现顺序连接，而不是按选择器书写顺序。"""
    html = (
        "<html><body>"
        "<div class='a'>甲区域</div>"
        "<div class='b'>乙区域</div>"
        "<div class='a'>丙区域</div>"
        "</body></html>"
    )

    result = parse(html, URL, content_selector=".b, .a")

    assert result["content"] == "甲区域\n\n乙区域\n\n丙区域"


# ---------------------------------------------------------------------------
# 选择器失效/非法时的回退
# ---------------------------------------------------------------------------


def test_parse_invalid_selector_falls_back_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """非法 CSS 选择器不抛异常：记录 warning，并回退到 <title> 与正文默认提取。"""
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.parser"):
        result = parse(
            FULL_PAGE,
            URL,
            title_selector="h1[",
            content_selector="div..bad",
        )

    assert result["title"] == "示例 页面 标题"
    assert result["content"] == DEFAULT_BODY_TEXT

    messages = _parser_records(caplog)
    assert len(messages) == 2
    assert any("标题选择器" in message and "h1[" in message for message in messages)
    assert any("正文选择器" in message and "div..bad" in message for message in messages)
    assert all(URL in message for message in messages)
    assert all("回退" in message for message in messages)


def test_parse_unmatched_selector_falls_back_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """选择器合法但匹配不到元素：同样记录 warning 并回退到默认提取。"""
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.parser"):
        result = parse(
            FULL_PAGE,
            URL,
            title_selector=".not-exist-title",
            content_selector=".not-exist-content",
        )

    assert result["title"] == "示例 页面 标题"
    assert result["content"] == DEFAULT_BODY_TEXT

    messages = _parser_records(caplog)
    assert len(messages) == 2
    assert any(".not-exist-title" in message and "回退到 <title>" in message for message in messages)
    assert any(".not-exist-content" in message and "未提取到有效文本" in message for message in messages)
    assert all(URL in message for message in messages)


def test_parse_selector_matching_only_whitespace_falls_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """选择器匹配到元素但其中没有有效文本时，也视为失败并回退。"""
    html = (
        "<html><head><title>正常标题</title></head><body>"
        "<div class='empty'>   \n\t  </div>"
        "<h2 class='empty-title'> \n </h2>"
        "<p>页面正文</p>"
        "</body></html>"
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.parser"):
        result = parse(html, URL, title_selector=".empty-title", content_selector=".empty")

    assert result["title"] == "正常标题"
    assert result["content"] == "页面正文"
    messages = _parser_records(caplog)
    assert len(messages) == 2
    assert all("未提取到有效文本" in message for message in messages)


# ---------------------------------------------------------------------------
# 标签清理与文本归一化
# ---------------------------------------------------------------------------


def test_parse_removes_non_content_tags_and_comments() -> None:
    """script/style/noscript/template/iframe/svg/canvas 与注释一律不进入正文。"""
    html = """<html><head><title>清理测试</title></head><body>
    <p>可见正文</p>
    <script>var secret = "脚本内容";</script>
    <style>.x { color: red; }</style>
    <noscript>请启用 JavaScript</noscript>
    <template><p>模板内容</p></template>
    <iframe src="https://example.com/embed">框架内容</iframe>
    <svg><text>矢量文本</text></svg>
    <canvas>画布回退文本</canvas>
    <!-- 注释内容 -->
    <p>结尾段落</p>
    </body></html>"""

    result = parse(html, URL)

    assert result["title"] == "清理测试"
    assert result["content"] == "可见正文\n结尾段落"
    for forbidden in [
        "脚本内容",
        "color: red",
        "请启用",
        "模板内容",
        "框架内容",
        "矢量文本",
        "画布回退文本",
        "注释内容",
        "script",
        "style",
    ]:
        assert forbidden not in result["content"]


def test_parse_removes_scripts_inside_selected_content() -> None:
    """自定义选择器命中的区域内部，script/style 与注释同样会被清理。"""
    html = (
        "<div class='article'>"
        "<p>正文段落</p>"
        "<script>var bad = '脚本内容';</script>"
        "<style>.bad { display: none; }</style>"
        "<!-- 内部注释 -->"
        "</div>"
    )

    result = parse(html, URL, content_selector=".article")

    assert result["content"] == "正文段落"
    for forbidden in ["脚本内容", "display: none", "内部注释"]:
        assert forbidden not in result["content"]


def test_parse_normalizes_whitespace_and_blank_lines() -> None:
    """压缩多余空白、去掉空行；<br> 产生的空行被折叠为单换行。"""
    html = (
        "<html><head><title>  标题\n    换行  </title></head><body>"
        "<div class='c'>  第一段   内容  \n\n\t 第二段&nbsp;&nbsp;继续<br><br><br>第三行  </div>"
        "</body></html>"
    )

    result = parse(html, URL, content_selector=".c")

    assert result["title"] == "标题 换行"
    assert result["content"] == "第一段 内容\n第二段 继续\n第三行"
    assert "\n\n" not in result["content"]
    assert "  " not in result["content"]
    assert "\u3000" not in result["content"]
    assert "\xa0" not in result["content"]
    assert result["content"] == result["content"].strip()


def test_parse_preserves_block_structure_and_joins_inline_tags() -> None:
    """块级元素之间保留换行；行内标签直接拼接，不把一句话拆成多行。"""
    html = (
        "<html><body>"
        "<p>Hello <strong>world</strong>!</p>"
        "<ul><li>条目一</li><li>条目二</li></ul>"
        "<p>第三段<br>换行</p>"
        "</body></html>"
    )

    result = parse(html, URL)

    assert result["content"] == "Hello world!\n条目一\n条目二\n第三段\n换行"


# ---------------------------------------------------------------------------
# 空内容、空页面与无 body 回退
# ---------------------------------------------------------------------------


def test_parse_empty_content_returns_empty_string() -> None:
    """正文为空（只有空白/噪声）时 content 为 ""；空 HTML 也不抛异常。"""
    assert parse("<html><head><title>空页面</title></head><body>   \n\t </body></html>", URL) == {
        "title": "空页面",
        "content": "",
        "url": URL,
    }
    assert parse("<html><body><script>var x = 1;</script>   </body></html>", URL)["content"] == ""
    assert parse("<p>   </p>", URL)["content"] == ""
    assert parse("", URL) == {"title": "", "content": "", "url": URL}
    assert parse(None, URL) == {"title": "", "content": "", "url": URL}
    assert parse(None, None) == {"title": "", "content": "", "url": ""}


def test_parse_without_body_falls_back_to_whole_page() -> None:
    """页面没有 <body>（如 frameset / 只有 head）时不崩溃：有文本则取整页文本，无文本则为空。"""
    head_only = "<head><title>只有头部</title></head>"
    result = parse(head_only, URL)
    assert result["title"] == "只有头部"
    assert result["content"] == "只有头部"  # 无 body 时退回整页文本

    frameset = "<html><head><title>框架页</title></head><frameset><frame src='a'></frame></frameset></html>"
    frameset_result = parse(frameset, URL)
    assert frameset_result["title"] == "框架页"
    assert frameset_result["content"] == "框架页"  # 整页中仅有 <title> 文本


# ---------------------------------------------------------------------------
# 标题回退、大小写与兼容输入
# ---------------------------------------------------------------------------


def test_parse_title_selector_can_target_header_before_noise_removal() -> None:
    """标题选择器可命中 <header> 内元素（噪声清理发生在标题提取之后），正文仍会清理页眉。"""
    result = parse(FULL_PAGE, URL, title_selector="header h1")

    assert result["title"] == "页眉站点名"
    assert result["content"] == DEFAULT_BODY_TEXT  # 页眉没有进入正文


def test_parse_missing_title_tag_returns_empty_title(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """没有 <title> 且标题选择器无匹配时，title 返回空串并记录 warning。"""
    html = "<html><body><p>只有正文</p></body></html>"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.parser"):
        result = parse(html, URL, title_selector="h1.missing")

    assert result["title"] == ""
    assert result["content"] == "只有正文"
    messages = _parser_records(caplog)
    assert len(messages) == 1
    assert "标题选择器" in messages[0] and "回退到 <title>" in messages[0]


def test_parse_accepts_bytes_and_returns_strings() -> None:
    """容忍 bytes 输入；返回值均为字符串。"""
    result = parse(b"<html><body><p>hello bytes</p></body></html>", URL)

    assert result["content"] == "hello bytes"
    assert isinstance(result["title"], str)
    assert isinstance(result["content"], str)
    assert isinstance(result["url"], str)


def test_parse_never_raises_on_malformed_html_or_weird_selectors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """畸形 HTML、非法选择器、非字符串选择器都不会让 parse 抛异常。"""
    cases = [
        ("<div><p>未闭合的段落", "", "", "未闭合的段落"),
        ("<html><body><p>正文</p></body></html>", ">>>", ":::bad:::", "正文"),
        ("<html><body><p>正文</p></body></html>", None, None, "正文"),
        ("<!-- 只有注释 -->", "", "", ""),
        ("<html><body><p>正文</p></body></html>", 12345, "p", "正文"),
        ("<html><body><p>正文</p></body></html>", "a[href=", "p:nth-child(", "正文"),
    ]

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.parser"):
        for html, title_selector, content_selector, expected_content in cases:
            result = parse(html, URL, title_selector, content_selector)  # type: ignore[arg-type]
            assert set(result.keys()) == {"title", "content", "url"}
            assert isinstance(result["title"], str)
            assert isinstance(result["content"], str)
            assert result["url"] == URL
            assert result["content"] == expected_content

    # 非法选择器与无匹配都留下了 warning，便于排查配置问题
    assert len(_parser_records(caplog)) >= 2


def test_parse_returns_only_the_three_documented_keys() -> None:
    """无论在什么分支下，返回字典都只有 title/content/url 三个键且值类型正确。"""
    url = "https://example.com/path?a=1&b=2#frag"
    result = parse("<html><body><p>正文</p></body></html>", url)

    assert list(result.keys()) == ["title", "content", "url"]
    assert result == {"title": "", "content": "正文", "url": url}
