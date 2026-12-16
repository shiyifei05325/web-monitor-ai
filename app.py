"""Streamlit 管理界面：系统状态、手动抓取、抓取历史与监控目标管理。

启动方式::

    streamlit run app.py

设计约定：
1. 页面中的数据（监控目标、抓取统计、历史记录、顶部指标）在每次 rerun 时都会
   重新读取 ``config`` 与 ``core.storage``，不使用缓存，因此手动抓取或目标变更
   会立即反映到页面上；
2. 所有监控目标 / 抓取结果的用户可见文本都通过 ``st.text`` 或 ``st.dataframe``
   纯文本展示，不使用 ``unsafe_allow_html`` 渲染抓取内容，避免不可信 HTML 注入；
   唯一使用 ``unsafe_allow_html`` 的地方是文件内静态的页面样式常量；
3. 配置异常（``ConfigError``）统一转换为页面上的中文错误提示，不向用户抛出
   traceback；手动抓取阶段另有最外层 ``try/except`` 兜底。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd
import streamlit as st

# 保证从任意工作目录执行 ``streamlit run app.py`` 时都能导入项目内的模块。
_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import config  # noqa: E402  （必须在 sys.path 调整之后导入）
from config import ConfigError, MonitorTarget  # noqa: E402
from core import scheduler, storage  # noqa: E402

# ---------------------------------------------------------------------------
# 常量与配置
# ---------------------------------------------------------------------------

PAGE_TITLE = "网页监控 + AI 摘要推送"

# 「立即抓取」下拉框：用哨兵值表示“全部启用目标”，避免与真实目标名称冲突。
ALL_TARGETS_VALUE = "__all_enabled__"
ALL_TARGETS_LABEL = "全部启用目标"
# 「抓取历史」目标筛选下拉框：用哨兵值表示“全部目标”。
ALL_HISTORY_VALUE = "__all_targets__"
ALL_HISTORY_LABEL = "全部目标"

# 历史记录每页显示条数选项。
HISTORY_LIMIT_OPTIONS: tuple[int, ...] = (20, 50, 100, 200, 500)
DEFAULT_HISTORY_LIMIT = 100

# 表格列定义（DataFrame 的列顺序以此为准）。
TARGET_COLUMNS: tuple[str, ...] = (
    "名称",
    "URL",
    "抓取间隔（分钟）",
    "启用状态",
    "推送渠道",
    "最近抓取时间",
    "记录数",
)
HISTORY_COLUMNS: tuple[str, ...] = ("时间", "目标", "标题", "摘要", "原文链接")

# 抓取状态对应的图标；状态中文名统一取自 ``scheduler.STATUS_LABELS``。
RESULT_STATUS_ICONS: dict[str, str] = {
    scheduler.STATUS_UPDATED: "✅",
    scheduler.STATUS_DUPLICATE: "ℹ️",
    scheduler.STATUS_SKIPPED: "⚠️",
    scheduler.STATUS_FAILED: "❌",
}
RESULT_OK_STATUSES = frozenset(
    {
        scheduler.STATUS_UPDATED,
        scheduler.STATUS_DUPLICATE,
        scheduler.STATUS_SKIPPED,
    }
)

# 单个推送渠道的结果状态中文名（与 notifier.ChannelResult.status 对应）。
CHANNEL_STATUS_LABELS: dict[str, str] = {
    "sent": "已发送",
    "skipped": "已跳过",
    "failed": "失败",
}

# session_state 键名。
_FLASH_KEY = "flash_message"
_LAST_RUN_KEY = "last_run"
_RESET_ADD_FORM_KEY = "reset_add_form"
_RESET_DELETE_CONFIRM_KEY = "reset_delete_confirm"

# 添加目标表单中的控件 key；成功添加后在下一轮 rerun 前清空，失败时保留输入。
ADD_FORM_KEYS: tuple[str, ...] = (
    "add_name",
    "add_url",
    "add_title_selector",
    "add_content_selector",
    "add_interval",
    "add_enabled",
    "add_notify",
)

# 仅包含静态样式的页面 CSS：不插入任何用户输入或抓取内容。
_PAGE_CSS = """
<style>
/* 顶部与底部留白，让宽屏页面更适合截图展示 */
.block-container { padding-top: 2.2rem; padding-bottom: 2.6rem; }
/* 侧边栏使用浅灰底色，与主内容区形成层次 */
[data-testid="stSidebar"] { background: #f7f9fc; }
/* 侧边栏中的路径代码块字号稍小，避免长路径占用过多高度 */
[data-testid="stSidebar"] code { font-size: 0.82rem; }
</style>
"""


# ---------------------------------------------------------------------------
# 纯函数：时间、状态与结果格式化（便于单元测试）
# ---------------------------------------------------------------------------


def format_local_time(value: Any) -> str:
    """把 ISO 8601 时间字符串转换为本机本地时区的可读文本。

    抓取时间入库时带本地时区偏移（例如 ``2026-12-16T02:00:00+08:00``）；这里统一
    通过 ``astimezone()`` 转换到当前系统本地时区后再格式化，避免直接截取原字符串。
    无法解析的值会原样返回，空值显示为 ``—``，保证展示层不会因为脏数据崩溃。

    Args:
        value: ISO 8601 字符串、``datetime`` 或空值。

    Returns:
        ``YYYY-MM-DD HH:MM:SS`` 格式的本地时间，或 ``—`` / 原始文本。
    """

    if value is None:
        return "—"
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return "—"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return text
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def status_label(status: Any) -> str:
    """把抓取结果状态代码映射为中文标签；未知状态回退为原始文本。"""

    text = str(status or "").strip()
    if not text:
        return "未知状态"
    return scheduler.STATUS_LABELS.get(text, text)


def describe_notify_channels(
    notify: Sequence[str] | None,
    configured: Sequence[str] | None = None,
) -> str:
    """把目标配置中的 ``notify`` 字段转换成可读说明。

    - ``None``：跟随 ``.env`` 中所有已配置渠道（YAML 中省略 notify 时的语义）；
    - 空列表：只入库、不推送；
    - 显式列表：按中文渠道名展示；传入 ``configured`` 时会给未配置的渠道加上
      ``（未配置）`` 标记，方便用户发现“勾选了但发不出去”的渠道。

    Args:
        notify: 目标配置的推送渠道列表或 ``None``。
        configured: 当前已配置的渠道列表；``None`` 表示不标注未配置渠道。

    Returns:
        适合直接展示在表格中的中文说明。
    """

    if notify is None:
        return "跟随全局配置"
    channels: list[str] = []
    for item in notify:
        name = str(item).strip().lower()
        if name and name not in channels:
            channels.append(name)
    if not channels:
        return "不推送（仅入库）"
    configured_set = (
        {str(item).strip().lower() for item in configured}
        if configured is not None
        else None
    )
    parts: list[str] = []
    for channel in channels:
        label = config.CHANNEL_LABELS.get(channel, channel)
        if configured_set is not None and channel not in configured_set:
            label = f"{label}（未配置）"
        parts.append(label)
    return "、".join(parts)


def _shorten(text: Any, limit: int = 80) -> str:
    """压缩空白并把过长文本截断为 ``limit`` 个字符以内（末尾加省略号）。"""

    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "…"


def _channel_status_and_detail(item: Any) -> tuple[str, str]:
    """兼容 ``ChannelResult`` 对象与字典两种形态，取出渠道状态与说明。"""

    if isinstance(item, Mapping):
        return str(item.get("status") or ""), str(item.get("detail") or "")
    return str(getattr(item, "status", "") or ""), str(getattr(item, "detail", "") or "")


def format_notify_report(report: Mapping[str, Any] | None) -> str:
    """把 ``RunResult.notify`` 格式化为「渠道：状态（说明）」形式的中文文本。

    例如 ``邮件（SMTP）：已发送；企业微信群机器人：已跳过（未配置 WECHAT_WORK_WEBHOOK）``。
    没有推送记录时返回空字符串，由调用方决定是否展示“仅入库”提示。

    Args:
        report: 渠道名到 ``ChannelResult``（或同结构字典）的映射。

    Returns:
        用中文分号连接的可读文本；``report`` 为空时返回 ``""``。
    """

    if not report:
        return ""
    parts: list[str] = []
    for channel, item in report.items():
        channel_key = str(channel)
        label = config.CHANNEL_LABELS.get(channel_key, channel_key)
        raw_status, raw_detail = _channel_status_and_detail(item)
        status_text = CHANNEL_STATUS_LABELS.get(raw_status, raw_status or "未知")
        detail = _shorten(raw_detail)
        text = f"{label}：{status_text}"
        if detail:
            text = f"{text}（{detail}）"
        parts.append(text)
    return "；".join(parts)


def _result_field(result: Any, name: str, default: Any = "") -> Any:
    """从 ``RunResult`` 对象或字典中读取字段，兼容两种输入形态。"""

    if isinstance(result, Mapping):
        return result.get(name, default)
    return getattr(result, name, default)


def _to_duration_ms(value: Any) -> int:
    """把耗时安全地转换为非负整数毫秒，异常输入回退为 0。"""

    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def serialize_run_result(result: Any) -> dict[str, Any]:
    """把一条 ``RunResult`` 转换为可放入 ``session_state`` 的纯字典。

    转换后的字典包含：目标名、URL、状态代码与中文标签、标题、摘要、错误、说明、
    推送结果文本、记录 ID、耗时与是否正常完成（``ok``）。所有字段都是基础类型，
    可以安全地跨 rerun 保存在 ``session_state`` 中，也方便测试断言。

    Args:
        result: ``RunResult`` 对象，或结构相同的字典。

    Returns:
        供结果区域渲染的字典。
    """

    status = str(_result_field(result, "status", "") or "").strip()
    report = _result_field(result, "notify", None)
    record_id = _result_field(result, "record_id", None)
    return {
        "target_name": str(_result_field(result, "target_name", "") or "未知目标"),
        "url": str(_result_field(result, "url", "") or ""),
        "status": status,
        "status_label": status_label(status),
        "title": str(_result_field(result, "title", "") or ""),
        "summary": str(_result_field(result, "summary", "") or ""),
        "error": str(_result_field(result, "error", "") or ""),
        "detail": str(_result_field(result, "detail", "") or ""),
        "notify_text": format_notify_report(report if isinstance(report, Mapping) else None),
        "record_id": record_id,
        "duration_ms": _to_duration_ms(_result_field(result, "duration_ms", 0)),
        "ok": status in RESULT_OK_STATUSES,
    }


def serialize_run_results(results: Sequence[Any]) -> list[dict[str, Any]]:
    """批量把 ``RunResult`` 序列化为结果行字典列表。"""

    return [serialize_run_result(result) for result in results]


def make_failed_row(target_name: str, error: str) -> dict[str, Any]:
    """构造一条“失败”结果行，用于兜底展示未预期异常或空结果。"""

    return serialize_run_result(
        {
            "target_name": target_name,
            "status": scheduler.STATUS_FAILED,
            "error": str(error).strip() or "未知错误",
            "detail": "",
            "notify": {},
            "duration_ms": 0,
            "record_id": None,
            "title": "",
        }
    )


# ---------------------------------------------------------------------------
# 纯函数：DataFrame 构建（便于单元测试）
# ---------------------------------------------------------------------------


def _format_interval(value: Any) -> str:
    """把抓取间隔格式化为紧凑数字文本（30 -> "30"，0.5 -> "0.5"）。"""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—" if value is None else str(value)
    return f"{float(value):g}"


def build_targets_dataframe(
    targets: Sequence[MonitorTarget],
    stats: Mapping[str, Mapping[str, Any]],
    configured_channels: Sequence[str] | None = None,
) -> pd.DataFrame:
    """合并 monitors.yaml 中的目标与数据库抓取统计，生成「监控目标」表格。

    - 以 ``config.load_monitors()`` 的目标顺序为主，关联 ``storage.list_targets()``
      返回的记录数、最近抓取时间；
    - 仅存在于数据库历史中的目标（配置文件中已删除或改名）也会追加到表格末尾，
      配置相关列显示 ``—``，避免历史记录在目标列表中“消失”；
    - 没有任何统计数据的目标显示记录数 0、最近抓取时间 ``—``。

    Args:
        targets: 监控目标列表（来自 ``config.load_monitors()``）。
        stats: ``target_name -> {target_name, record_count, last_captured_at}``。
        configured_channels: 当前已配置的渠道；用于给未配置渠道加标注。

    Returns:
        列顺序为 :data:`TARGET_COLUMNS` 的 DataFrame。
    """

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for target in targets:
        stat = stats.get(target.name) or {}
        rows.append(
            {
                "名称": target.name,
                "URL": target.url,
                "抓取间隔（分钟）": _format_interval(target.interval_minutes),
                "启用状态": "启用" if target.enabled else "暂停",
                "推送渠道": describe_notify_channels(target.notify, configured_channels),
                "最近抓取时间": format_local_time(stat.get("last_captured_at")),
                "记录数": int(stat.get("record_count") or 0),
            }
        )
        seen.add(target.name)

    # 仅存在于数据库中的目标（配置里已删除/改名）：保留其历史统计，配置列显示 —。
    for name in sorted(set(stats) - seen):
        stat = stats.get(name) or {}
        rows.append(
            {
                "名称": name,
                "URL": "—",
                "抓取间隔（分钟）": "—",
                "启用状态": "—",
                "推送渠道": "—",
                "最近抓取时间": format_local_time(stat.get("last_captured_at")),
                "记录数": int(stat.get("record_count") or 0),
            }
        )
    return pd.DataFrame(rows, columns=list(TARGET_COLUMNS))


def build_history_dataframe(records: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    """把 ``storage.list_records()`` 返回的记录转换为「抓取历史」表格。

    - 时间列转换为本机本地时区显示；
    - 标题、摘要等抓取内容保持原始文本（纯字符串），由 ``st.dataframe`` 以纯文本
      单元格渲染，不做 HTML 拼接。

    Args:
        records: 记录字典列表，字段含 ``created_at``、``target_name``、``title``、
            ``summary``、``url``。

    Returns:
        列顺序为 :data:`HISTORY_COLUMNS` 的 DataFrame。
    """

    rows: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        rows.append(
            {
                "时间": format_local_time(record.get("created_at")),
                "目标": str(record.get("target_name") or ""),
                "标题": str(record.get("title") or ""),
                "摘要": str(record.get("summary") or ""),
                "原文链接": str(record.get("url") or ""),
            }
        )
    return pd.DataFrame(rows, columns=list(HISTORY_COLUMNS))


# ---------------------------------------------------------------------------
# 数据读取：每次 rerun 都重新读取，不使用缓存
# ---------------------------------------------------------------------------


def load_targets() -> tuple[list[MonitorTarget], str | None]:
    """读取监控目标列表；配置错误转为可读错误信息而不抛出。

    Returns:
        ``(目标列表, 错误信息)``；读取成功时错误信息为 ``None``。
    """

    try:
        return list(config.load_monitors()), None
    except ConfigError as exc:
        return [], str(exc)
    except Exception as exc:  # 兜底：文件系统等未预期异常不应让整页崩掉
        return [], f"读取监控目标失败：{type(exc).__name__}: {exc}"


def load_target_stats() -> tuple[dict[str, dict[str, Any]], str | None]:
    """读取按目标汇总的抓取统计，返回 ``target_name -> 统计字典`` 与错误信息。"""

    try:
        rows = storage.list_targets()
    except Exception as exc:
        return {}, f"读取抓取统计失败：{type(exc).__name__}: {exc}"
    stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("target_name") or "").strip()
        if name:
            stats[name] = dict(row)
    return stats, None


def load_record_total() -> tuple[int, str | None]:
    """读取历史记录总数（用于顶部指标）；失败时返回 0 与可读错误信息。"""

    try:
        # 优先使用 storage.count_records()，避免为了统计总数而把所有记录读进内存。
        count_fn = getattr(storage, "count_records", None)
        if callable(count_fn):
            return max(0, int(count_fn())), None
        return len(storage.list_records(limit=1_000_000)), None
    except Exception as exc:
        return 0, f"读取历史记录总数失败：{type(exc).__name__}: {exc}"


def load_history(
    limit: int, target_name: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    """按条数与目标筛选读取抓取历史（按 id 倒序，最新在前）。"""

    try:
        records = storage.list_records(limit=limit, target_name=target_name)
    except Exception as exc:
        return [], f"读取抓取历史失败：{type(exc).__name__}: {exc}"
    return [dict(record) for record in records if isinstance(record, Mapping)], None


# ---------------------------------------------------------------------------
# session_state / 通用渲染辅助
# ---------------------------------------------------------------------------


def _set_flash(message: str, level: str = "success") -> None:
    """把一次性提示写入 ``session_state``，在下一轮 rerun 顶部展示后自动清除。"""

    st.session_state[_FLASH_KEY] = {"level": level, "message": message}


def _render_flash() -> None:
    """展示并清除一次性提示（添加 / 暂停 / 启用 / 删除成功后的反馈）。"""

    flash = st.session_state.pop(_FLASH_KEY, None)
    if not isinstance(flash, Mapping):
        return
    message = str(flash.get("message") or "").strip()
    if not message:
        return
    renderers = {
        "success": st.success,
        "info": st.info,
        "warning": st.warning,
        "error": st.error,
    }
    level = str(flash.get("level") or "success")
    renderers.get(level, st.success)(message)


def _ensure_selection(key: str, options: Sequence[str], default: str) -> None:
    """确保下拉框在 ``session_state`` 中保存的值仍存在于选项里。

    例如某个目标被删除后，之前选中的目标名不再出现在选项列表中；此时在控件创建
    之前把值重置为默认项，避免 Streamlit 因选项不匹配而报错。
    """

    if st.session_state.get(key) not in options:
        st.session_state[key] = default


def inject_css() -> None:
    """注入页面静态样式（仅使用文件内常量，不包含任何用户内容）。"""

    st.markdown(_PAGE_CSS, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# 侧边栏：系统状态
# ---------------------------------------------------------------------------


def render_sidebar(settings: config.Settings) -> None:
    """渲染侧边栏「系统状态」：大模型、推送渠道、路径、配置检查与刷新按钮。"""

    sidebar = st.sidebar
    sidebar.header("系统状态")

    # ---- 大模型（只显示模型与接口地址，绝不显示 API Key）------------------
    sidebar.markdown("**大模型**")
    if settings.llm_configured:
        sidebar.success("已配置")
    else:
        sidebar.warning("未完整配置，将使用正文摘录降级摘要")
    sidebar.caption(f"模型：{settings.llm_model or '未配置'}")
    sidebar.caption(f"接口：{settings.llm_base_url or '未配置'}")
    sidebar.caption(
        "API Key：已配置（不显示明文）" if settings.llm_api_key else "API Key：未配置"
    )

    # ---- 推送渠道 ---------------------------------------------------------
    sidebar.markdown("**推送渠道**")
    configured_channels = set(settings.configured_channels())
    for channel, label in config.CHANNEL_LABELS.items():
        if channel in configured_channels:
            sidebar.markdown(f"✅ {label}：已配置")
        else:
            sidebar.markdown(f"⚪ {label}：未配置")

    # ---- 文件与数据路径 ---------------------------------------------------
    sidebar.markdown("**文件与数据**")
    sidebar.caption("数据库（SQLite）")
    sidebar.code(str(config.DB_PATH), language=None, wrap_lines=True)
    sidebar.caption("日志文件")
    sidebar.code(str(settings.log_path), language=None, wrap_lines=True)
    sidebar.caption("监控目标配置")
    sidebar.code(str(config.MONITORS_FILE), language=None, wrap_lines=True)

    # ---- .env 提示 --------------------------------------------------------
    if config.ENV_FILE.exists():
        sidebar.caption("✅ 已找到 .env 配置文件")
    else:
        sidebar.warning(
            "未找到 .env 文件：请复制 .env.example 为 .env，填写真实配置后重启。"
        )

    # ---- 配置缺失检查（settings.check()）----------------------------------
    sidebar.markdown("**配置检查**")
    missing = settings.check()
    if missing:
        sidebar.warning("以下关键配置缺失，程序将以降级模式运行：")
        for item in missing:
            sidebar.markdown(f"- {item}")
    else:
        sidebar.success("通过：大模型与至少一个推送渠道均已配置")

    sidebar.divider()
    sidebar.caption(
        "提示：修改 monitors.yaml 后，正在运行的常驻 `python main.py` 需重启才会生效；"
        "本页面每次交互都会重新读取配置与数据库。"
    )
    if sidebar.button("刷新数据", key="refresh_data", width="stretch"):
        st.rerun()


# ---------------------------------------------------------------------------
# 顶部：标题、说明与指标
# ---------------------------------------------------------------------------


def render_header() -> None:
    """渲染页面标题与简短说明。"""

    st.title("🛰️ 网页监控 + AI 摘要推送")
    st.caption(
        "定时抓取监控网页 → 内容哈希去重 → AI 中文摘要 → 多渠道推送；"
        "可在本页手动抓取、查看抓取历史并管理监控目标。"
    )


def render_metrics(
    targets: Sequence[MonitorTarget],
    total_records: int,
    settings: config.Settings,
) -> None:
    """渲染顶部四个指标：目标数、启用数、历史记录数、已配置渠道数。"""

    enabled_count = sum(1 for target in targets if target.enabled)
    configured = settings.configured_channels()
    configured_labels = [config.CHANNEL_LABELS.get(name, name) for name in configured]
    channel_help = (
        "当前可用：" + "、".join(configured_labels)
        if configured_labels
        else "尚未配置任何推送渠道，抓取结果只入库不推送"
    )
    columns = st.columns(4)
    columns[0].metric(
        "监控目标数",
        len(targets),
        help="monitors.yaml 中配置的监控目标总数",
        border=True,
    )
    columns[1].metric(
        "启用中",
        enabled_count,
        help="参与常驻定时调度的目标数量",
        border=True,
    )
    columns[2].metric(
        "历史记录数",
        total_records,
        help="本地 SQLite 中已入库的内容记录总数",
        border=True,
    )
    columns[3].metric(
        "已配置推送渠道",
        len(configured),
        help=channel_help,
        border=True,
    )


# ---------------------------------------------------------------------------
# 立即抓取：触发、结果保存与展示
# ---------------------------------------------------------------------------


def _run_targets_once(
    targets: Sequence[MonitorTarget], selected: str
) -> list[dict[str, Any]]:
    """执行手动抓取并返回结果行；任何异常都在此转换为失败结果行。

    参数 ``selected`` 为 :data:`ALL_TARGETS_VALUE` 时运行全部启用目标
    （``scheduler.run_all_once``）；否则按名称查找目标并调用
    ``scheduler.run_once``（暂停的目标同样允许手动执行一次）。

    Args:
        targets: 当前读取到的监控目标列表。
        selected: 下拉框选中的值（哨兵值或目标名称）。

    Returns:
        可直接保存到 ``session_state`` 的结果行列表。
    """

    display_name = ALL_TARGETS_LABEL if selected == ALL_TARGETS_VALUE else str(selected)
    try:
        if selected == ALL_TARGETS_VALUE:
            runnable = [target for target in targets if target.enabled]
            if not runnable:
                # 这里返回一条说明性失败行，由页面提示用户先启用目标。
                return [
                    make_failed_row(
                        ALL_TARGETS_LABEL,
                        "当前没有启用的监控目标，未执行抓取；请先启用目标或选择单个目标手动抓取。",
                    )
                ]
            with st.spinner(f"正在抓取 {len(runnable)} 个启用目标，请稍候……"):
                results = scheduler.run_all_once(runnable, include_disabled=False)
            rows = serialize_run_results(results)
            if not rows:
                rows = [
                    make_failed_row(
                        ALL_TARGETS_LABEL,
                        "本轮未返回任何抓取结果，请查看日志排查。",
                    )
                ]
            return rows

        target = next((item for item in targets if item.name == selected), None)
        if target is None:
            return [
                make_failed_row(
                    display_name,
                    f"未找到监控目标「{display_name}」，可能已被删除，请刷新数据后重试。",
                )
            ]
        # 直接传入目标对象：即使目标处于暂停状态，也允许手动抓取一次。
        with st.spinner(f"正在抓取「{target.name}」，请稍候……"):
            result = scheduler.run_once(target)
        return [serialize_run_result(result)]
    except Exception as exc:  # 最外层兜底：run_once 本身不抛异常，这里再隔离一次
        return [
            make_failed_row(
                display_name,
                f"手动抓取时出现未预期异常：{type(exc).__name__}: {exc}",
            )
        ]


def render_run_panel(
    targets: Sequence[MonitorTarget], targets_error: str | None
) -> None:
    """渲染「立即抓取」区域：选择抓取范围并触发一次抓取。"""

    st.subheader("立即抓取")
    st.caption(
        "选择单个目标或全部启用目标立即执行一轮抓取；手动触发单个目标时，"
        "即使该目标已暂停也会执行一次。抓取完成后，历史记录与指标会立即刷新。"
    )

    if targets_error:
        st.error(f"读取监控目标失败，暂时无法手动抓取：{targets_error}")
        return
    if not targets:
        st.info(
            "还没有可抓取的目标。请先在下方「目标管理」中添加监控目标，"
            "或编辑 monitors.yaml 后重启常驻进程。"
        )
        return

    names = [target.name for target in targets]
    options = [ALL_TARGETS_VALUE, *names]
    _ensure_selection("run_target", options, ALL_TARGETS_VALUE)

    select_column, button_column = st.columns([4, 1], vertical_alignment="bottom")
    with select_column:
        selected = st.selectbox(
            "抓取范围",
            options=options,
            key="run_target",
            format_func=lambda value: (
                ALL_TARGETS_LABEL if value == ALL_TARGETS_VALUE else str(value)
            ),
            help="选择「全部启用目标」只抓取启用中的目标；选择单个目标时，暂停的目标也会被手动执行一次。",
        )
    with button_column:
        run_clicked = st.button(
            "开始抓取", key="run_now", type="primary", width="stretch"
        )

    if not run_clicked:
        return

    # 「全部启用目标」但当前没有任何启用目标时，直接给出提示而不是伪造失败结果。
    if selected == ALL_TARGETS_VALUE and not any(target.enabled for target in targets):
        st.warning(
            "当前没有启用的监控目标，未执行抓取；请先在下方「目标管理」中启用目标，"
            "或在上方选择单个目标手动抓取一次。"
        )
        return

    # 抓取在 spinner 中同步执行；结果写入 session_state 后立即 rerun，
    # 让历史记录、指标与目标统计从数据库重新读取并刷新。
    rows = _run_targets_once(targets, str(selected))
    st.session_state[_LAST_RUN_KEY] = {
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "rows": rows,
    }
    st.rerun()


def _render_result_row(row: Mapping[str, Any]) -> None:
    """渲染单条抓取结果卡片。

    状态标签使用固定的中文常量；目标名、标题、错误、说明、推送状态等动态文本
    全部通过 ``st.text`` 纯文本展示，不经过 Markdown / HTML 渲染。
    """

    status = str(row.get("status") or "")
    label = str(row.get("status_label") or status_label(status))
    icon = RESULT_STATUS_ICONS.get(status, "•")
    with st.container(border=True):
        header_columns = st.columns([6, 2])
        with header_columns[0]:
            if status == scheduler.STATUS_UPDATED:
                st.success(f"{icon} {label}")
            elif status == scheduler.STATUS_FAILED:
                st.error(f"{icon} {label}")
            elif status == scheduler.STATUS_SKIPPED:
                st.warning(f"{icon} {label}")
            else:
                st.info(f"{icon} {label}")
        with header_columns[1]:
            duration_ms = _to_duration_ms(row.get("duration_ms"))
            if duration_ms:
                st.caption(f"耗时 {duration_ms} ms")

        st.text(f"目标：{row.get('target_name') or '未知目标'}")
        title = str(row.get("title") or "")
        if title:
            st.text(f"标题：{title}")
        error = str(row.get("error") or "")
        detail = str(row.get("detail") or "")
        if error:
            st.text(f"错误：{error}")
        elif detail:
            st.text(f"说明：{detail}")
        notify_text = str(row.get("notify_text") or "")
        if notify_text:
            st.text(f"推送：{notify_text}")
        elif status == scheduler.STATUS_UPDATED:
            st.text("推送：未配置或未启用推送渠道（仅入库）")
        record_id = row.get("record_id")
        if record_id is not None:
            st.caption(f"记录 ID：{record_id}")


def render_run_results_panel() -> None:
    """展示最近一次手动抓取的结果（来自 ``session_state``），支持一键关闭。"""

    payload = st.session_state.get(_LAST_RUN_KEY)
    if not isinstance(payload, Mapping):
        return
    rows = payload.get("rows")
    rows = rows if isinstance(rows, list) else []
    finished_at = format_local_time(payload.get("finished_at"))

    st.markdown("#### 最近一次抓取结果")
    header_columns = st.columns([6, 2])
    with header_columns[0]:
        st.caption(f"完成时间：{finished_at}")
    with header_columns[1]:
        if st.button("关闭结果", key="dismiss_run_results", width="stretch"):
            st.session_state.pop(_LAST_RUN_KEY, None)
            st.rerun()

    if not rows:
        st.info("本次没有执行任何目标。")
        return
    for row in rows:
        if isinstance(row, Mapping):
            _render_result_row(row)


# ---------------------------------------------------------------------------
# 监控目标表格
# ---------------------------------------------------------------------------


def render_targets_section(
    targets: Sequence[MonitorTarget],
    stats: Mapping[str, Mapping[str, Any]],
    targets_error: str | None,
    stats_error: str | None,
    settings: config.Settings,
) -> None:
    """渲染「监控目标」表格：配置目标与数据库统计合并展示。"""

    st.subheader("监控目标")
    st.caption(
        "合并展示 monitors.yaml 中的目标配置与本地数据库中的抓取统计；每次 rerun 都会重新读取。"
    )
    if targets_error:
        st.error(f"读取监控目标失败：{targets_error}")
    if stats_error:
        st.error(stats_error)

    if not targets and not stats:
        if not targets_error:
            st.info(
                "还没有监控目标。请在下方「目标管理」中添加，或直接编辑 monitors.yaml 后重启常驻进程。"
            )
        return

    dataframe = build_targets_dataframe(
        targets, stats, configured_channels=settings.configured_channels()
    )
    st.dataframe(
        dataframe,
        hide_index=True,
        width="stretch",
        height=min(460, max(90, 40 + 36 * len(dataframe))),
        column_config={
            # 使用像素宽度精确分配列宽：保证中文渠道名与完整时间戳不被截断。
            "名称": st.column_config.TextColumn("名称", width=150),
            "URL": st.column_config.LinkColumn("URL", width=345),
            "抓取间隔（分钟）": st.column_config.TextColumn(
                "抓取间隔（分钟）", width=115
            ),
            "启用状态": st.column_config.TextColumn("启用状态", width=85),
            "推送渠道": st.column_config.TextColumn("推送渠道", width=365),
            "最近抓取时间": st.column_config.TextColumn(
                "最近抓取时间", width=175
            ),
            "记录数": st.column_config.NumberColumn(
                "记录数", width=65, format="%d"
            ),
        },
    )

    orphan_names = sorted(set(stats) - {target.name for target in targets})
    if orphan_names:
        st.caption(
            f"另有 {len(orphan_names)} 个目标仅存在于历史数据库中"
            "（配置文件中已删除或改名），其抓取记录仍保留在下方「抓取历史」中。"
        )


# ---------------------------------------------------------------------------
# 抓取历史
# ---------------------------------------------------------------------------


def render_history_section(
    targets: Sequence[MonitorTarget],
    stats: Mapping[str, Mapping[str, Any]],
) -> None:
    """渲染「抓取历史」：目标筛选、条数选择与历史表格。"""

    st.subheader("抓取历史")
    st.caption(
        "按入库顺序倒序展示（最新在前）；时间已转换为本机本地时区。"
        "摘要较长时可通过加宽列或横向滚动查看。"
    )

    # 筛选选项：配置文件中的目标 + 仅存在于数据库历史中的目标。
    names: list[str] = []
    for target in targets:
        if target.name not in names:
            names.append(target.name)
    for name in sorted(stats):
        if name not in names:
            names.append(name)
    filter_options = [ALL_HISTORY_VALUE, *names]
    _ensure_selection("history_target_filter", filter_options, ALL_HISTORY_VALUE)

    filter_column, limit_column = st.columns([3, 1])
    with filter_column:
        selected = st.selectbox(
            "按目标筛选",
            options=filter_options,
            key="history_target_filter",
            format_func=lambda value: (
                ALL_HISTORY_LABEL if value == ALL_HISTORY_VALUE else str(value)
            ),
        )
    with limit_column:
        limit = st.selectbox(
            "显示条数",
            options=list(HISTORY_LIMIT_OPTIONS),
            index=HISTORY_LIMIT_OPTIONS.index(DEFAULT_HISTORY_LIMIT),
            key="history_limit",
        )

    target_name = None if selected == ALL_HISTORY_VALUE else str(selected)
    records, history_error = load_history(int(limit), target_name)
    if history_error:
        st.error(history_error)
        return

    if not records:
        if target_name is not None:
            st.info("所选目标暂无抓取记录，可以切换其他目标或点击上方「开始抓取」。")
        else:
            st.info(
                "暂无抓取历史。点击上方「开始抓取」或运行 `python main.py --once` 后，"
                "新内容会出现在这里。"
            )
        return

    dataframe = build_history_dataframe(records)
    st.dataframe(
        dataframe,
        hide_index=True,
        width="stretch",
        height=min(560, max(90, 40 + 35 * len(dataframe))),
        column_config={
            "时间": st.column_config.TextColumn("时间", width=170),
            "目标": st.column_config.TextColumn("目标", width=150),
            "标题": st.column_config.TextColumn("标题", width=290),
            "摘要": st.column_config.TextColumn(
                "摘要",
                width=500,
                help="完整摘要保存在本地 SQLite 中；列宽有限时可横向滚动查看。",
            ),
            "原文链接": st.column_config.LinkColumn(
                "原文链接",
                width=110,
                display_text="打开原文",
                alignment="center",
            ),
        },
    )
    st.caption(f"共显示 {len(dataframe)} 条记录（最多显示 {int(limit)} 条）。")


# ---------------------------------------------------------------------------
# 目标管理：添加 / 暂停启用 / 删除
# ---------------------------------------------------------------------------


def _render_add_target_form(settings: config.Settings) -> None:
    """渲染「添加目标」表单并处理提交。

    校验与写入全部复用 ``config.MonitorTarget`` / ``config.add_monitor``；
    失败时在表单下方给出可读错误并保留用户输入，成功后写入一次性提示并 rerun。
    """

    # 上一次成功添加后，在下一次 rerun 创建控件之前清空输入；校验失败时不清空。
    if st.session_state.pop(_RESET_ADD_FORM_KEY, False):
        for key in ADD_FORM_KEYS:
            st.session_state.pop(key, None)

    default_notify = [
        channel
        for channel in settings.configured_channels()
        if channel in config.SUPPORTED_CHANNELS
    ]
    with st.form("add_target_form", clear_on_submit=False):
        name = st.text_input(
            "目标名称",
            key="add_name",
            placeholder="例如：Python 官方招聘",
            help="名称必须唯一，用于日志、历史记录与推送通知。",
        )
        url = st.text_input(
            "目标 URL",
            key="add_url",
            placeholder="https://example.com/news",
            help="仅支持 http/https 地址。",
        )
        title_column, content_column = st.columns(2)
        with title_column:
            title_selector = st.text_input(
                "标题选择器（可选）",
                key="add_title_selector",
                placeholder="例如：h1；留空使用 <title>",
                help="CSS 选择器；留空时回退到页面 <title> 标签。",
            )
        with content_column:
            content_selector = st.text_input(
                "正文选择器（可选）",
                key="add_content_selector",
                placeholder="例如：.content；留空提取 <body> 文本",
                help="CSS 选择器；留空时提取 <body> 文本并自动清理导航、页脚等噪声。",
            )
        interval_column, enabled_column = st.columns(2)
        with interval_column:
            interval_minutes = st.number_input(
                "抓取间隔（分钟）",
                min_value=1,
                max_value=10080,
                value=30,
                step=1,
                key="add_interval",
                help="常驻调度按该间隔抓取；最小 1 分钟，最大 10080 分钟（7 天）。",
            )
        with enabled_column:
            enabled = st.checkbox(
                "添加后启用（参与常驻定时调度）",
                value=True,
                key="add_enabled",
            )
        notify = st.multiselect(
            "推送渠道",
            options=list(config.SUPPORTED_CHANNELS),
            default=default_notify,
            format_func=lambda channel: config.CHANNEL_LABELS.get(
                channel, str(channel)
            ),
            key="add_notify",
            help="默认选中当前已配置的渠道；留空表示只入库、不推送（notify: []）。",
        )
        st.caption(
            "提示：notify 留空 = 只入库不推送；未配置的渠道即使勾选也会被跳过；"
            "留空字段将按默认规则回退。"
        )
        submitted = st.form_submit_button(
            "添加监控目标", type="primary", key="add_submit"
        )

    if not submitted:
        return

    try:
        target = MonitorTarget(
            name=(name or "").strip(),
            url=(url or "").strip(),
            title_selector=(title_selector or "").strip(),
            content_selector=(content_selector or "").strip(),
            interval_minutes=interval_minutes,
            enabled=bool(enabled),
            notify=list(notify),
        )
        config.add_monitor(target)
    except ConfigError as exc:
        st.error(f"添加失败：{exc}")
    except Exception as exc:  # 兜底：文件系统等未预期异常也给出可读提示
        st.error(f"添加失败：{type(exc).__name__}: {exc}")
    else:
        # 标记下一轮 rerun 清空表单，并写入一次性成功提示。
        st.session_state[_RESET_ADD_FORM_KEY] = True
        _set_flash(
            f"已添加监控目标「{target.name}」（每 {_format_interval(target.interval_minutes)} 分钟抓取一次）。"
        )
        st.rerun()


def _render_toggle_target_form(
    names: Sequence[str], target_map: Mapping[str, MonitorTarget]
) -> None:
    """渲染「暂停 / 启用」表单；按目标当前状态切换按钮语义。"""

    if not names:
        st.info("还没有监控目标，暂无可以暂停或启用的目标。")
        return

    _ensure_selection("toggle_target", names, names[0])
    selected_name = st.selectbox("选择目标", options=list(names), key="toggle_target")
    target = target_map.get(str(selected_name))
    if target is None:
        st.error("所选目标已不存在，请点击侧边栏「刷新数据」后重试。")
        return

    if target.enabled:
        st.caption(
            f"当前状态：启用中（每 {_format_interval(target.interval_minutes)} 分钟抓取一次，参与常驻调度）。"
        )
    else:
        st.caption(
            "当前状态：已暂停（不参与常驻调度，但仍可通过上方「立即抓取」手动执行一次）。"
        )

    action = "暂停" if target.enabled else "启用"
    if st.button(f"{action}该目标", key="toggle_submit"):
        try:
            updated = config.set_monitor_enabled(target.name, not target.enabled)
        except ConfigError as exc:
            st.error(f"{action}失败：{exc}")
        except Exception as exc:
            st.error(f"{action}失败：{type(exc).__name__}: {exc}")
        else:
            new_state = "启用" if updated.enabled else "暂停"
            _set_flash(f"已{new_state}监控目标「{updated.name}」。")
            st.rerun()


def _clear_delete_confirm() -> None:
    """切换待删除目标时取消勾选确认框，避免误删其他目标。"""

    st.session_state.pop("delete_confirm", None)


def _render_delete_target_form(
    names: Sequence[str], target_map: Mapping[str, MonitorTarget]
) -> None:
    """渲染「删除目标」表单：目标选择 + 勾选确认 + 删除按钮（二次确认）。"""

    # 删除成功后重置确认框，避免下次进入页面时仍处于勾选状态。
    if st.session_state.pop(_RESET_DELETE_CONFIRM_KEY, False):
        st.session_state.pop("delete_confirm", None)

    if not names:
        st.info("还没有监控目标，暂无可以删除的目标。")
        return

    _ensure_selection("delete_target", names, names[0])
    selected_name = st.selectbox(
        "选择要删除的目标",
        options=list(names),
        key="delete_target",
        on_change=_clear_delete_confirm,
    )
    target = target_map.get(str(selected_name))
    if target is None:
        st.error("所选目标已不存在，请点击侧边栏「刷新数据」后重试。")
        return
    st.caption("删除只会从 monitors.yaml 中移除该目标；数据库中已抓取的历史记录会保留。")

    confirmed = st.checkbox(
        "我确认删除该目标（此操作不可撤销）",
        key="delete_confirm",
    )
    if st.button("删除目标", key="delete_submit", type="primary"):
        if not confirmed:
            st.warning("请先勾选确认框，再点击「删除目标」。")
            return
        try:
            removed = config.remove_monitor(target.name)
        except ConfigError as exc:
            st.error(f"删除失败：{exc}")
        except Exception as exc:
            st.error(f"删除失败：{type(exc).__name__}: {exc}")
        else:
            st.session_state[_RESET_DELETE_CONFIRM_KEY] = True
            _set_flash(f"已删除监控目标「{removed.name}」，其历史记录仍保留在数据库中。")
            st.rerun()


def render_target_management(
    targets: Sequence[MonitorTarget],
    targets_error: str | None,
    settings: config.Settings,
) -> None:
    """渲染「目标管理」：添加、暂停/启用、删除三个页签。"""

    st.subheader("目标管理")
    st.caption(
        "通过页面新增、暂停/启用或删除目标会直接改写 monitors.yaml"
        "（原有注释与手工排版会被覆盖）；正在运行的常驻 python main.py 需重启后才会应用变更。"
    )
    if targets_error:
        st.error(f"读取监控目标失败：{targets_error}")

    names = [target.name for target in targets]
    target_map = {target.name: target for target in targets}
    add_tab, toggle_tab, delete_tab = st.tabs(["添加目标", "暂停 / 启用", "删除目标"])
    with add_tab:
        _render_add_target_form(settings)
    with toggle_tab:
        _render_toggle_target_form(names, target_map)
    with delete_tab:
        _render_delete_target_form(names, target_map)


# ---------------------------------------------------------------------------
# 页脚与主入口
# ---------------------------------------------------------------------------


def render_footer(settings: config.Settings) -> None:
    """渲染页脚：日志位置、SQLite 存储说明与常驻进程提示。"""

    st.divider()
    st.caption(
        f"数据存储于本地 SQLite：{config.DB_PATH} ｜ 日志文件：{settings.log_path} ｜ "
        "常驻调度：`python main.py`（修改 monitors.yaml 后需重启）。"
    )


def main() -> None:
    """页面主函数：Streamlit 每次 rerun 都会完整执行一次。"""

    st.set_page_config(
        page_title=PAGE_TITLE,
        page_icon="🛰️",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    inject_css()

    # 每次 rerun 都重新读取配置、目标、统计与历史（不使用缓存）。
    settings = config.settings
    render_sidebar(settings)

    targets, targets_error = load_targets()
    stats, stats_error = load_target_stats()
    total_records, count_error = load_record_total()

    render_header()
    _render_flash()

    if count_error:
        st.error(count_error)
    render_metrics(targets, total_records, settings)

    render_run_panel(targets, targets_error)
    render_run_results_panel()

    st.divider()
    render_targets_section(targets, stats, targets_error, stats_error, settings)

    st.divider()
    render_history_section(targets, stats)

    st.divider()
    render_target_management(targets, targets_error, settings)

    render_footer(settings)


if __name__ == "__main__":
    main()
