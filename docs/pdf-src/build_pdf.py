"""把 project-guide.html 渲染为最终的 A4 PDF。

依赖：Playwright（使用系统 Edge）+ PyMuPDF（书签、元数据、预览图）。
运行方式（在任意目录均可）：

    python docs/pdf-src/build_pdf.py
    python docs/pdf-src/build_pdf.py --preview C:/Temp/guide-preview

输出：docs/网页监控与AI摘要推送-项目讲解.pdf
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

try:
    import pymupdf
except ImportError:  # pragma: no cover - 兼容旧版 PyMuPDF
    import fitz as pymupdf  # type: ignore[no-redef]

from playwright.sync_api import sync_playwright

SOURCE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SOURCE_DIR.parents[1]
HTML_PATH = SOURCE_DIR / "project-guide.html"
OUTPUT_PDF = PROJECT_ROOT / "docs" / "网页监控与AI摘要推送-项目讲解.pdf"
EXPECTED_PAGES = 16

# PDF 左侧书签：[级别, 标题, 页码]；页码从 1 开始。
BOOKMARKS: list[list[Any]] = [
    [1, "封面", 1],
    [1, "目录与一页看懂", 2],
    [1, "01 背景与目标", 3],
    [1, "02 系统架构", 4],
    [1, "03 一次抓取的生命周期", 5],
    [1, "04 抓取与解析", 6],
    [1, "05 去重与存储", 7],
    [1, "06 AI 摘要", 8],
    [1, "07 多渠道推送", 9],
    [1, "08 调度：让系统自己跑", 10],
    [1, "08 管理界面", 11],
    [1, "09 测试体系", 12],
    [1, "09 验收与问题闭环", 13],
    [1, "10 运行与配置", 14],
    [1, "11 面试讲解：3 分钟故事", 15],
    [1, "11 高频追问与下一步", 16],
]


def find_edge() -> Path:
    """定位系统 Edge 可执行文件。"""

    candidates = [
        os.environ.get("EDGE_PATH", ""),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for raw in candidates:
        if raw and Path(raw).exists():
            return Path(raw)
    raise FileNotFoundError(
        "未找到 Microsoft Edge。请确认已安装 Edge，或设置环境变量 EDGE_PATH。"
    )


OVERFLOW_JS = r"""
() => {
  const pages = Array.from(document.querySelectorAll('.page'));
  return pages.map((page, index) => {
    if (page.classList.contains('cover') || page.classList.contains('no-chrome')) {
      return { page: index + 1, totalIssues: 0, issues: [], skipped: true };
    }
    const pageRect = page.getBoundingClientRect();
    const shell = page.querySelector('.shell');
    const shellRect = shell ? shell.getBoundingClientRect() : pageRect;
    const issues = [];
    for (const el of page.querySelectorAll('.shell *')) {
      if (el.closest('.page-header') || el.closest('.page-footer')) continue;
      if (el.closest('.pdf-ignore') || el.classList.contains('pdf-ignore')) continue;
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') continue;
      const rect = el.getBoundingClientRect();
      if (rect.width < 0.5 || rect.height < 0.5) continue;
      const overflowBottom = rect.bottom - shellRect.bottom;
      const overflowTop = shellRect.top - rect.top;
      const overflowRight = rect.right - pageRect.right;
      const overflowLeft = pageRect.left - rect.left;
      if (overflowBottom > 0.7 || overflowTop > 0.7 || overflowRight > 0.7 || overflowLeft > 0.7) {
        issues.push({
          tag: el.tagName.toLowerCase(),
          cls: typeof el.className === 'string' ? el.className : '',
          bottom: +overflowBottom.toFixed(1),
          top: +overflowTop.toFixed(1),
          right: +overflowRight.toFixed(1),
          left: +overflowLeft.toFixed(1),
          text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 42),
        });
      }
    }
    return {
      page: index + 1,
      totalIssues: issues.length,
      issues: issues.slice(0, 8),
      scrollHeight: page.scrollHeight,
      clientHeight: page.clientHeight,
    };
  });
}
"""


def render_pdf(pdf_path: Path) -> None:
    """用 Edge 以打印模式渲染 HTML。"""

    edge = find_edge()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(edge),
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--hide-scrollbars"],
        )
        page = browser.new_page(viewport={"width": 1240, "height": 1754})
        page.goto(HTML_PATH.as_uri(), wait_until="load")
        page.wait_for_function(
            "() => document.fonts && document.fonts.status === 'loaded'",
            timeout=15000,
        )
        page.wait_for_function(
            "() => Array.from(document.images).every(img => img.complete)",
            timeout=15000,
        )
        page.wait_for_timeout(350)

        pages_info = page.evaluate(OVERFLOW_JS)
        issues_total = sum(int(item.get("totalIssues", 0)) for item in pages_info)
        rendered_pages = len(pages_info)
        if rendered_pages != EXPECTED_PAGES:
            print(f"[warn] 页面数 {rendered_pages}，预期 {EXPECTED_PAGES}")
        print(f"[layout] {rendered_pages} pages, overflow issues: {issues_total}")
        for item in pages_info:
            if int(item.get("totalIssues", 0)) > 0:
                print(f"  [overflow] page {item['page']} ({item['totalIssues']}):")
                for issue in item.get("issues", []):
                    print(
                        "    - "
                        f"{issue['tag']}.{issue['cls']} "
                        f"bottom={issue['bottom']} top={issue['top']} "
                        f"left={issue['left']} right={issue['right']} "
                        f"text={issue['text']!r}"
                    )

        page.pdf(
            path=str(pdf_path),
            format="A4",
            print_background=True,
            prefer_css_page_size=True,
            margin={"top": "0", "bottom": "0", "left": "0", "right": "0"},
        )
        browser.close()


def add_bookmarks_and_metadata(pdf_path: Path) -> int:
    """写入 PDF 书签与元数据，返回最终页数。"""

    doc = pymupdf.open(pdf_path)
    page_count = doc.page_count
    toc = [item for item in BOOKMARKS if item[2] <= page_count]
    doc.set_toc(toc)
    doc.set_metadata(
        {
            "title": "网页监控 + AI 摘要推送 · 项目讲解",
            "author": "web-monitor-ai",
            "subject": "项目讲解与面试答辩手册：抓取、去重、AI 摘要、多渠道推送、测试与验收",
            "keywords": "Python, 网页监控, AI 摘要, SQLite, APScheduler, Streamlit, 项目讲解",
            "creator": "web-monitor-ai / docs/pdf-src/build_pdf.py",
            "producer": "Chromium Edge + PyMuPDF",
        }
    )
    temp_path = pdf_path.with_name(pdf_path.stem + ".tmp.pdf")
    doc.save(temp_path, garbage=4, deflate=True)
    doc.close()
    temp_path.replace(pdf_path)
    return page_count


def render_previews(pdf_path: Path, preview_dir: Path, contact_sheet: bool = True) -> None:
    """把每页渲染为 PNG，可选生成一张缩略图拼版。"""

    preview_dir.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(pdf_path)
    images: list[Any] = []
    for index, page in enumerate(doc, start=1):
        pixmap = page.get_pixmap(dpi=105, alpha=False)
        image_path = preview_dir / f"page-{index:02d}.png"
        pixmap.save(image_path)
        images.append(image_path)
    doc.close()

    if contact_sheet:
        try:
            from PIL import Image

            thumbs = []
            for image_path in images:
                with Image.open(image_path) as image:
                    image = image.convert("RGB")
                    image.thumbnail((420, 594), Image.Resampling.LANCZOS)
                    thumbs.append(image.copy())
            columns = 4
            rows = (len(thumbs) + columns - 1) // columns
            cell_w, cell_h = 430, 610
            sheet = Image.new("RGB", (columns * cell_w, rows * cell_h), "#e8eef0")
            for idx, image in enumerate(thumbs):
                x = (idx % columns) * cell_w + (cell_w - image.width) // 2
                y = (idx // columns) * cell_h + (cell_h - image.height) // 2
                sheet.paste(image, (x, y))
            sheet.save(preview_dir / "contact-sheet.png")
        except Exception as exc:  # 拼版失败不影响 PDF 交付
            print(f"[preview] contact sheet skipped: {exc}")
    print(f"[preview] {len(images)} pages -> {preview_dir}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the project guide PDF.")
    parser.add_argument(
        "--preview",
        metavar="DIR",
        default=None,
        help="可选：把 PDF 每页渲染成 PNG 到指定目录，便于版式检查。",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        default=str(OUTPUT_PDF),
        help=f"输出 PDF 路径（默认：{OUTPUT_PDF}）",
    )
    args = parser.parse_args()

    if not HTML_PATH.exists() or not (SOURCE_DIR / "guide.css").exists():
        print(f"[error] 缺少源文件：{HTML_PATH}")
        return 1

    output = Path(args.out).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    try:
        render_pdf(output)
        page_count = add_bookmarks_and_metadata(output)
    except Exception as exc:
        print(f"[error] 生成 PDF 失败：{type(exc).__name__}: {exc}")
        return 1

    size_mb = output.stat().st_size / (1024 * 1024)
    print(f"[done] {output}")
    print(f"[done] pages={page_count}, size={size_mb:.2f} MB")
    if args.preview:
        render_previews(output, Path(args.preview).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
