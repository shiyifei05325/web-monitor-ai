"""app.py 的测试：纯函数单元测试 + Streamlit AppTest 交互测试。

隔离与离线约定：
1. 每个测试通过 ``sandbox`` fixture 把 ``config.DB_PATH``、``config.MONITORS_FILE``、
   ``config.ENV_FILE``、``config.LOG_FILE`` 与 ``config.settings`` 全部指向临时目录，
   不会读写项目真实的 ``data/monitor.db``、``monitors.yaml`` 或 ``.env``；
2. 手动抓取测试通过 monkeypatch ``core.scheduler.run_once`` / ``run_all_once``
   返回伪造的 ``RunResult``，不访问真实网络、不发送真实通知；
3. AppTest 在 Streamlit 1.68 下执行脚本时 ``__name__ == "__main__"``，因此
   ``app.py`` 末尾的 ``if __name__ == "__main__": main()`` 可以直接驱动页面。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

# 允许从任意工作目录运行 ``pytest tests/test_app.py``：把项目根加入 sys.path。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app  # noqa: E402
import config  # noqa: E402
from config import MonitorTarget  # noqa: E402
from core import notifier, scheduler, storage  # noqa: E402

APP_PATH = PROJECT_ROOT / "app.py"


# ---------------------------------------------------------------------------
# 测试夹具与辅助函数
# ---------------------------------------------------------------------------


@dataclass
class Sandbox:
    """临时数据目录：数据库、monitors.yaml、.env 与日志路径全部隔离在此。"""

    root: Path
    db_path: Path
    monitors_path: Path
    env_path: Path
    log_path: Path


@pytest.fixture()
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    """把 ``config`` 的路径与配置全部替换到临时目录，并写入空的 monitors.yaml。"""

    box = Sandbox(
        root=tmp_path,
        db_path=tmp_path / "monitor.db",
        monitors_path=tmp_path / "monitors.yaml",
        env_path=tmp_path / ".env",
        log_path=tmp_path / "monitor.log",
    )
    monkeypatch.setattr(config, "DB_PATH", box.db_path)
    monkeypatch.setattr(config, "MONITORS_FILE", box.monitors_path)
    monkeypatch.setattr(config, "ENV_FILE", box.env_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "LOG_FILE", box.log_path)
    # 默认使用“全部未配置”的 Settings，避免受本机 .env / 环境变量影响。
    monkeypatch.setattr(config, "settings", config.Settings.from_env({}))
    config.save_monitors([])
    return box


def _target(name: str, url: str | None = None, **overrides: Any) -> MonitorTarget:
    """构造测试用监控目标；未指定时启用、不推送（notify=[]）。"""

    payload: dict[str, Any] = {
        "name": name,
        "url": url or f"https://example.com/{name}",
        "interval_minutes": 30,
        "enabled": True,
        "notify": [],
    }
    payload.update(overrides)
    return MonitorTarget(**payload)


def _write_targets(*targets: MonitorTarget) -> None:
    """把目标写入临时 monitors.yaml（自动使用 fixture 替换后的路径）。"""

    config.save_monitors(list(targets))


def _seed_record(
    target_name: str,
    *,
    url: str,
    title: str,
    summary: str,
    created_at: str,
    content_hash: str,
) -> int:
    """向临时数据库写入一条抓取记录，并返回自增 id。"""

    record_id = storage.save_record(
        target_name,
        url,
        content_hash,
        title,
        summary,
        created_at=created_at,
    )
    assert record_id is not None, "测试数据不应触发 (url, content_hash) 唯一约束冲突"
    return record_id


def _run_app() -> AppTest:
    """启动一次 AppTest 并运行页面，返回运行完成后的测试实例。"""

    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    return at


def _assert_clean(at: AppTest) -> None:
    """断言页面本轮运行没有未捕获异常（即没有向用户暴露 traceback）。"""

    assert not at.exception, [str(item.value) for item in at.exception]


def _block_values(block: Any, *attrs: str) -> list[str]:
    """收集某个区块（根 / 侧边栏 / 主区域）中指定类型元素的文本值。"""

    values: list[str] = []
    for attr in attrs:
        collection = getattr(block, attr, None)
        if collection is None:
            continue
        for element in collection:
            value = getattr(element, "value", None)
            if value is not None:
                values.append(str(value))
    return values


_TEXT_ATTRS = (
    "title",
    "header",
    "subheader",
    "markdown",
    "caption",
    "text",
    "success",
    "info",
    "warning",
    "error",
    "code",
)


def _all_texts(at: AppTest) -> list[str]:
    """收集页面所有可见文本（含侧边栏、指标与按钮标签），便于做包含性断言。"""

    values = _block_values(at, *_TEXT_ATTRS)
    values += _block_values(at.sidebar, *_TEXT_ATTRS)
    for metric in at.metric:
        values.append(str(metric.label))
        values.append(str(metric.value))
    for button in at.button:
        values.append(str(button.label))
    return values


def _metrics(at: AppTest) -> dict[str, str]:
    """返回 ``{指标名: 指标值}``，指标值在 AppTest 中为字符串。"""

    return {str(metric.label): str(metric.value) for metric in at.metric}


def _tables(at: AppTest) -> dict[str, pd.DataFrame]:
    """按首列名索引页面上的 DataFrame：``名称``=监控目标表，``时间``=抓取历史表。"""

    tables: dict[str, pd.DataFrame] = {}
    for block in at.dataframe:
        value = block.value
        if isinstance(value, pd.DataFrame) and len(value.columns) > 0:
            tables[str(value.columns[0])] = value
    return tables


# ===========================================================================
# 一、纯函数单元测试（不启动 Streamlit）
# ===========================================================================


def test_format_local_time_converts_to_local_timezone() -> None:
    """带时区偏移的 ISO 时间应转换为本机本地时区，空值与脏数据有兜底。"""

    raw = "2026-12-16T02:00:00+00:00"
    expected = datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    assert app.format_local_time(raw) == expected

    # 带本地偏移的时间同样按本机时区转换（在 UTC+8 机器上与原始时刻一致）。
    local_raw = "2026-12-16T10:00:00+08:00"
    local_expected = (
        datetime.fromisoformat(local_raw).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    )
    assert app.format_local_time(local_raw) == local_expected

    # 无时区信息的时间按原样展示；None / 空串 / 非时间文本不崩溃。
    assert app.format_local_time("2026-12-16T02:00:00") == "2026-12-16 02:00:00"
    assert app.format_local_time(None) == "—"
    assert app.format_local_time("") == "—"
    assert app.format_local_time("   ") == "—"
    assert app.format_local_time("不是时间") == "不是时间"

    # 直接传入 datetime 也可以。
    moment = datetime.fromisoformat("2026-12-16T02:00:00+08:00")
    assert app.format_local_time(moment) == moment.astimezone().strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def test_status_label_maps_scheduler_statuses() -> None:
    """抓取状态代码应映射为 scheduler.STATUS_LABELS 中的中文标签。"""

    for status, label in scheduler.STATUS_LABELS.items():
        assert app.status_label(status) == label

    assert app.status_label("unknown-status") == "unknown-status"
    assert app.status_label("") == "未知状态"
    assert app.status_label(None) == "未知状态"


def test_format_notify_report_formats_channels_and_details() -> None:
    """推送结果应格式化为「中文渠道名：中文状态（说明）」，并兼容字典形态。"""

    report = {
        "email": notifier.ChannelResult("email", "sent", "邮件已发送至 2 个收件人"),
        "wechat_work": notifier.ChannelResult(
            "wechat_work", "skipped", "未配置 WECHAT_WORK_WEBHOOK"
        ),
        "serverchan": notifier.ChannelResult("serverchan", "failed", "x" * 200),
    }
    text = app.format_notify_report(report)
    assert "邮件（SMTP）：已发送（邮件已发送至 2 个收件人）" in text
    assert "企业微信群机器人：已跳过（未配置 WECHAT_WORK_WEBHOOK）" in text
    # 过长的说明会被截断并追加省略号
    assert "Server酱：失败（" in text
    assert "…" in text
    # 渠道之间用中文分号分隔
    assert len(text.split("；")) == 3

    # 字典形态（例如从 session_state 反序列化后的结果）同样支持
    assert (
        app.format_notify_report({"pushplus": {"status": "sent", "detail": ""}})
        == "PushPlus：已发送"
    )
    # 没有 detail 时不追加括号；未知渠道回退为渠道原名
    assert (
        app.format_notify_report({"custom": {"status": "failed"}})
        == "custom：失败"
    )
    # 空结果与 None 返回空字符串
    assert app.format_notify_report({}) == ""
    assert app.format_notify_report(None) == ""


def test_serialize_run_result_maps_status_title_and_notify() -> None:
    """RunResult 应被转换为包含中文状态、标题、错误与推送文本的纯字典。"""

    result = scheduler.RunResult(
        target_name="目标甲",
        url="https://example.com/a",
        status=scheduler.STATUS_UPDATED,
        title="页面标题",
        summary="摘要内容",
        content_hash="hash-1",
        record_id=7,
        notify={
            "wechat_work": notifier.ChannelResult(
                "wechat_work", "sent", "企业微信群机器人推送成功"
            )
        },
        duration_ms=321,
        detail="新内容已入库并推送",
    )
    row = app.serialize_run_result(result)
    assert row["target_name"] == "目标甲"
    assert row["url"] == "https://example.com/a"
    assert row["status"] == "updated"
    assert row["status_label"] == "已更新"
    assert row["ok"] is True
    assert row["title"] == "页面标题"
    assert row["summary"] == "摘要内容"
    assert row["detail"] == "新内容已入库并推送"
    assert row["record_id"] == 7
    assert row["duration_ms"] == 321
    assert row["notify_text"] == "企业微信群机器人：已发送（企业微信群机器人推送成功）"

    # 失败结果：ok=False，错误信息保留，不产生推送文本
    failed = scheduler.RunResult(
        target_name="目标乙",
        url="https://example.com/b",
        status=scheduler.STATUS_FAILED,
        error="抓取失败：连接超时",
    )
    failed_row = app.serialize_run_result(failed)
    assert failed_row["status_label"] == "失败"
    assert failed_row["ok"] is False
    assert failed_row["error"] == "抓取失败：连接超时"
    assert failed_row["notify_text"] == ""

    # 去重与跳过都算正常完成
    for status in (scheduler.STATUS_DUPLICATE, scheduler.STATUS_SKIPPED):
        row = app.serialize_run_result({"target_name": "目标丙", "status": status})
        assert row["ok"] is True
        assert row["status_label"] == scheduler.STATUS_LABELS[status]

    # 字典形态 + 非法耗时：耗时回退为 0，不抛异常
    row = app.serialize_run_result(
        {
            "target_name": "目标丁",
            "status": "duplicate",
            "notify": {"email": {"status": "skipped", "detail": "未配置"}},
            "duration_ms": "not-a-number",
        }
    )
    assert row["duration_ms"] == 0
    assert row["notify_text"] == "邮件（SMTP）：已跳过（未配置）"


def test_serialize_run_results_and_make_failed_row() -> None:
    """批量序列化保持顺序；兜底失败行包含可读错误且状态为失败。"""

    results = [
        scheduler.RunResult(target_name="甲", url="https://example.com/a", status="updated"),
        scheduler.RunResult(target_name="乙", url="https://example.com/b", status="failed", error="坏了"),
    ]
    rows = app.serialize_run_results(results)
    assert [row["target_name"] for row in rows] == ["甲", "乙"]
    assert [row["status"] for row in rows] == ["updated", "failed"]

    row = app.make_failed_row("目标甲", "手动抓取时出现未预期异常：RuntimeError: boom")
    assert row["target_name"] == "目标甲"
    assert row["status"] == scheduler.STATUS_FAILED
    assert row["status_label"] == "失败"
    assert row["ok"] is False
    assert row["error"] == "手动抓取时出现未预期异常：RuntimeError: boom"
    assert row["notify_text"] == ""
    assert row["record_id"] is None
    assert row["duration_ms"] == 0

    # 空白错误信息回退为“未知错误”
    assert app.make_failed_row("目标甲", "   ")["error"] == "未知错误"


def test_describe_notify_channels() -> None:
    """notify 字段的三种语义（跟随全局 / 空列表 / 显式列表）及未配置标注。"""

    assert app.describe_notify_channels(None) == "跟随全局配置"
    assert app.describe_notify_channels([]) == "不推送（仅入库）"
    assert app.describe_notify_channels(["email", "wechat_work"]) == (
        "邮件（SMTP）、企业微信群机器人"
    )
    # 传入已配置渠道时，未配置的渠道会带上标注
    assert app.describe_notify_channels(
        ["email", "pushplus"], configured=["pushplus"]
    ) == "邮件（SMTP）（未配置）、PushPlus"
    # 重复与大小写混合的渠道名会归一化去重
    assert app.describe_notify_channels(
        ["Email", " email ", "EMAIL"], configured=["email"]
    ) == "邮件（SMTP）"


def test_build_targets_dataframe_merges_config_and_stats() -> None:
    """目标表应合并配置目标与数据库统计，并为历史孤儿目标追加占位行。"""

    targets = [
        _target(
            "目标甲",
            "https://example.com/a",
            interval_minutes=30,
            enabled=True,
            notify=["email"],
        ),
        _target(
            "目标乙",
            "https://example.com/b",
            interval_minutes=1.5,
            enabled=False,
            notify=[],
        ),
    ]
    stats = {
        "目标甲": {
            "target_name": "目标甲",
            "record_count": 3,
            "last_captured_at": "2026-12-16T02:00:00+08:00",
        },
        "孤儿目标": {
            "target_name": "孤儿目标",
            "record_count": 2,
            "last_captured_at": "2026-12-15T23:00:00+08:00",
        },
    }
    dataframe = app.build_targets_dataframe(
        targets, stats, configured_channels=["email"]
    )
    assert list(dataframe.columns) == list(app.TARGET_COLUMNS)
    rows = dataframe.to_dict("records")
    assert [row["名称"] for row in rows] == ["目标甲", "目标乙", "孤儿目标"]

    first = rows[0]
    assert first["URL"] == "https://example.com/a"
    assert first["抓取间隔（分钟）"] == "30"
    assert first["启用状态"] == "启用"
    assert first["推送渠道"] == "邮件（SMTP）"
    assert first["记录数"] == 3
    assert first["最近抓取时间"] == app.format_local_time("2026-12-16T02:00:00+08:00")

    second = rows[1]
    assert second["抓取间隔（分钟）"] == "1.5"
    assert second["启用状态"] == "暂停"
    assert second["推送渠道"] == "不推送（仅入库）"
    assert second["记录数"] == 0
    assert second["最近抓取时间"] == "—"

    orphan = rows[2]
    assert orphan["URL"] == "—"
    assert orphan["抓取间隔（分钟）"] == "—"
    assert orphan["启用状态"] == "—"
    assert orphan["推送渠道"] == "—"
    assert orphan["记录数"] == 2
    assert orphan["最近抓取时间"] == app.format_local_time("2026-12-15T23:00:00+08:00")

    # 没有任何统计时：记录数 0，最近抓取时间为 —；空输入返回带列名的空表。
    empty_stats = app.build_targets_dataframe(targets, {})
    assert list(empty_stats["记录数"]) == [0, 0]
    assert list(empty_stats["最近抓取时间"]) == ["—", "—"]
    empty = app.build_targets_dataframe([], {})
    assert list(empty.columns) == list(app.TARGET_COLUMNS)
    assert empty.empty


def test_build_history_dataframe_keeps_untrusted_text_plain() -> None:
    """历史表应保留抓取原文（尤其是 HTML 片段），仅做纯文本转换与本地时间展示。"""

    records = [
        {
            "id": 2,
            "created_at": "2026-12-16T02:00:00+08:00",
            "target_name": "目标甲",
            "title": "<script>alert('x')</script>",
            "summary": "<img src=x onerror=alert(1)> 摘要",
            "url": "https://example.com/a",
        },
        {
            "id": 1,
            "created_at": "",
            "target_name": "目标乙",
            "title": None,
            "summary": "",
            "url": None,
        },
    ]
    dataframe = app.build_history_dataframe(records)
    assert list(dataframe.columns) == list(app.HISTORY_COLUMNS)
    assert len(dataframe) == 2
    # 抓取内容保持原始文本，不转义也不拼接 HTML（渲染层用 st.dataframe 纯文本单元格）
    assert dataframe.loc[0, "标题"] == "<script>alert('x')</script>"
    assert dataframe.loc[0, "摘要"] == "<img src=x onerror=alert(1)> 摘要"
    assert dataframe.loc[0, "时间"] == app.format_local_time(
        "2026-12-16T02:00:00+08:00"
    )
    assert dataframe.loc[0, "原文链接"] == "https://example.com/a"
    # 缺失字段被转换为空字符串或占位符，不出现 None
    assert dataframe.loc[1, "标题"] == ""
    assert dataframe.loc[1, "摘要"] == ""
    assert dataframe.loc[1, "原文链接"] == ""
    assert dataframe.loc[1, "时间"] == "—"

    empty = app.build_history_dataframe([])
    assert list(empty.columns) == list(app.HISTORY_COLUMNS)
    assert empty.empty


def test_unsafe_html_only_used_for_static_css() -> None:
    """源码中 ``unsafe_allow_html=True`` 只能出现在静态 CSS 注入处，不得渲染抓取内容。"""

    source = APP_PATH.read_text(encoding="utf-8")
    call_lines = [
        line.strip() for line in source.splitlines() if "unsafe_allow_html=True" in line
    ]
    assert call_lines == ["st.markdown(_PAGE_CSS, unsafe_allow_html=True)"]
    # 抓取结果与标题等动态文本通过 st.text 纯文本展示
    assert "st.text(f\"标题：{title}\")" in source
    assert "st.text(f\"推送：{notify_text}\")" in source


# ===========================================================================
# 二、AppTest 交互测试（临时数据库 / 临时 YAML / 不访问真实网络）
# ===========================================================================


def test_app_empty_state_renders_friendly_hints(sandbox: Sandbox) -> None:
    """空目标、空历史、未配置的初始状态：页面正常渲染并给出友好提示。"""

    at = _run_app()
    _assert_clean(at)

    assert "网页监控 + AI 摘要推送" in at.title[0].value
    assert _metrics(at) == {
        "监控目标数": "0",
        "启用中": "0",
        "历史记录数": "0",
        "已配置推送渠道": "0",
    }
    assert len(at.dataframe) == 0

    texts = _all_texts(at)
    # 主区域：无目标 / 无历史 / 目标管理空态提示
    assert any("还没有可抓取的目标" in text for text in texts)
    assert any("还没有监控目标" in text for text in texts)
    assert any("暂无抓取历史" in text for text in texts)
    assert any("暂无可以暂停或启用的目标" in text for text in texts)
    assert any("暂无可以删除的目标" in text for text in texts)

    # 侧边栏：未配置提示、.env 缺失提示、三类路径与重启说明
    assert any("未完整配置" in text for text in texts)
    assert any("未找到 .env 文件" in text for text in texts)
    assert any("复制 .env.example" in text for text in texts)
    assert any("⚪ 邮件（SMTP）：未配置" == text for text in texts)
    assert any("⚪ 企业微信群机器人：未配置" == text for text in texts)
    assert any("⚪ Server酱：未配置" == text for text in texts)
    assert any("⚪ PushPlus：未配置" == text for text in texts)
    assert any("- LLM_BASE_URL" == text for text in texts)
    assert any("- LLM_API_KEY" == text for text in texts)
    assert any("- LLM_MODEL" == text for text in texts)
    assert any("- 至少一个推送渠道" in text for text in texts)
    assert any(str(sandbox.db_path) in text for text in texts)
    assert any(str(sandbox.monitors_path) in text for text in texts)
    assert any(str(sandbox.log_path) in text for text in texts)
    assert any("修改 monitors.yaml" in text for text in texts)
    assert any("数据存储于本地 SQLite" in text for text in texts)
    # 刷新按钮存在
    assert at.button(key="refresh_data").label == "刷新数据"


def test_app_renders_metrics_tables_and_config_status(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """有目标、有历史且配置完整时：指标、表格数据、侧边栏状态与密钥隐藏均正确。"""

    sandbox.env_path.write_text("# 测试用 .env\n", encoding="utf-8")
    monkeypatch.setattr(
        config,
        "settings",
        config.Settings.from_env(
            {
                "LLM_BASE_URL": "https://api.deepseek.com/v1",
                "LLM_API_KEY": "sk-super-secret-key",
                "LLM_MODEL": "deepseek-chat",
                "SMTP_HOST": "smtp.qq.com",
                "SMTP_USER": "sender@qq.com",
                "SMTP_PASSWORD": "smtp-auth-code-secret",
                "EMAIL_TO": "a@example.com",
                "WECHAT_WORK_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo",
            }
        ),
    )
    _write_targets(
        _target(
            "目标甲",
            "https://example.com/a",
            interval_minutes=30,
            enabled=True,
            notify=["email"],
        ),
        _target(
            "目标乙",
            "https://example.com/b",
            interval_minutes=90,
            enabled=False,
            notify=[],
        ),
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="甲的第一条",
        summary="摘要一",
        created_at="2026-12-16T02:00:00+08:00",
        content_hash="hash-a1",
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="甲的第二条",
        summary="摘要二",
        created_at="2026-12-16T02:05:00+08:00",
        content_hash="hash-a2",
    )
    _seed_record(
        "目标乙",
        url="https://example.com/b",
        title="乙的第一条",
        summary="摘要三",
        created_at="2026-12-16T01:00:00+08:00",
        content_hash="hash-b1",
    )

    at = _run_app()
    _assert_clean(at)

    # 顶部指标
    assert _metrics(at) == {
        "监控目标数": "2",
        "启用中": "1",
        "历史记录数": "3",
        "已配置推送渠道": "2",
    }

    # 侧边栏状态：LLM 模型/接口、渠道、.env、配置检查
    texts = _all_texts(at)
    assert any("模型：deepseek-chat" == text for text in texts)
    assert any("接口：https://api.deepseek.com/v1" == text for text in texts)
    assert any("API Key：已配置（不显示明文）" == text for text in texts)
    assert any("✅ 邮件（SMTP）：已配置" == text for text in texts)
    assert any("✅ 企业微信群机器人：已配置" == text for text in texts)
    assert any("⚪ Server酱：未配置" == text for text in texts)
    assert any("⚪ PushPlus：未配置" == text for text in texts)
    assert any("✅ 已找到 .env 配置文件" == text for text in texts)
    assert any("通过：大模型与至少一个推送渠道均已配置" == text for text in texts)
    assert not any("未找到 .env 文件" in text for text in texts)
    assert not any("以下关键配置缺失" in text for text in texts)

    # 密钥与密码绝不能出现在页面任何文本中
    assert not any("sk-super-secret-key" in text for text in texts)
    assert not any("smtp-auth-code-secret" in text for text in texts)
    assert not any("key=demo" in text for text in texts)

    # 表格：监控目标（配置 + 统计合并）
    tables = _tables(at)
    assert list(tables) == ["名称", "时间"]
    targets_df = tables["名称"]
    history_df = tables["时间"]
    assert list(targets_df.columns) == list(app.TARGET_COLUMNS)
    assert list(history_df.columns) == list(app.HISTORY_COLUMNS)

    target_rows = targets_df.to_dict("records")
    assert [row["名称"] for row in target_rows] == ["目标甲", "目标乙"]
    first, second = target_rows
    assert first["URL"] == "https://example.com/a"
    assert first["抓取间隔（分钟）"] == "30"
    assert first["启用状态"] == "启用"
    assert first["推送渠道"] == "邮件（SMTP）"
    assert first["记录数"] == 2
    assert first["最近抓取时间"] == app.format_local_time(
        "2026-12-16T02:05:00+08:00"
    )
    assert second["抓取间隔（分钟）"] == "90"
    assert second["启用状态"] == "暂停"
    assert second["推送渠道"] == "不推送（仅入库）"
    assert second["记录数"] == 1

    # 表格：抓取历史（按 id 倒序，时间本地化）。
    # 写入顺序：甲的第一条(id1) -> 甲的第二条(id2) -> 乙的第一条(id3)，故倒序为乙、甲二、甲一。
    history_rows = history_df.to_dict("records")
    assert [row["标题"] for row in history_rows] == ["乙的第一条", "甲的第二条", "甲的第一条"]
    newest = history_rows[0]
    assert newest["时间"] == app.format_local_time("2026-12-16T01:00:00+08:00")
    assert newest["目标"] == "目标乙"
    assert newest["摘要"] == "摘要三"
    assert newest["原文链接"] == "https://example.com/b"
    second = history_rows[1]
    assert second["时间"] == app.format_local_time("2026-12-16T02:05:00+08:00")
    assert second["目标"] == "目标甲"
    assert second["摘要"] == "摘要二"
    assert second["原文链接"] == "https://example.com/a"
    oldest = history_rows[2]
    assert oldest["时间"] == app.format_local_time("2026-12-16T02:00:00+08:00")
    assert oldest["目标"] == "目标甲"
    assert oldest["摘要"] == "摘要一"
    # 历史表格底部显示当前条数说明
    assert any("共显示 3 条记录" in text for text in texts)


def test_app_sidebar_partial_config_shows_missing_checks(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只配置大模型时：LLM 显示已配置，配置检查列出缺失渠道，且不泄露 Key。"""

    monkeypatch.setattr(
        config,
        "settings",
        config.Settings.from_env(
            {
                "LLM_BASE_URL": "https://api.deepseek.com/v1",
                "LLM_API_KEY": "sk-secret-partial",
                "LLM_MODEL": "deepseek-chat",
            }
        ),
    )
    at = _run_app()
    _assert_clean(at)

    texts = _all_texts(at)
    assert any("已配置" == text for text in texts)
    assert any("模型：deepseek-chat" == text for text in texts)
    assert any("以下关键配置缺失" in text for text in texts)
    assert any("- 至少一个推送渠道" in text for text in texts)
    # 已配置的 LLM 项不应出现在缺失清单中
    assert not any("- LLM_MODEL" == text for text in texts)
    assert not any("- LLM_BASE_URL" == text for text in texts)
    assert not any("- LLM_API_KEY" == text for text in texts)
    # .env 不存在时提示复制模板
    assert any("未找到 .env 文件" in text for text in texts)
    # 密钥不泄露；指标中已配置渠道数为 0
    assert not any("sk-secret-partial" in text for text in texts)
    assert _metrics(at)["已配置推送渠道"] == "0"


def test_app_add_target_flow_with_default_notify(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """添加目标：默认 notify 取自已配置渠道；提交后写入 YAML、刷新指标与表格、清空表单。"""

    monkeypatch.setattr(
        config,
        "settings",
        config.Settings.from_env(
            {
                "WECHAT_WORK_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            }
        ),
    )
    at = _run_app()
    _assert_clean(at)

    # notify 默认值 = settings.configured_channels()
    assert at.multiselect(key="add_notify").value == ["wechat_work"]

    at.text_input(key="add_name").set_value("新增目标")
    at.text_input(key="add_url").set_value("https://example.com/new")
    at.text_input(key="add_title_selector").set_value("h1")
    at.text_input(key="add_content_selector").set_value(".content")
    at.number_input(key="add_interval").set_value(15)
    at.multiselect(key="add_notify").set_value(["email", "pushplus"])
    at.button(key="add_submit").click()
    at.run()
    _assert_clean(at)

    # 写入临时 monitors.yaml 的字段与校验后的目标一致
    targets = config.load_monitors()
    assert [target.name for target in targets] == ["新增目标"]
    target = targets[0]
    assert target.url == "https://example.com/new"
    assert target.title_selector == "h1"
    assert target.content_selector == ".content"
    assert target.interval_minutes == 15
    assert target.enabled is True
    assert target.notify == ["email", "pushplus"]

    texts = _all_texts(at)
    assert any("已添加监控目标「新增目标」" in text for text in texts)
    assert _metrics(at)["监控目标数"] == "1"
    assert _metrics(at)["启用中"] == "1"
    assert _metrics(at)["已配置推送渠道"] == "1"

    # 目标表格立即出现新目标，未配置渠道带标注
    target_rows = _tables(at)["名称"].to_dict("records")
    assert len(target_rows) == 1
    row = target_rows[0]
    assert row["名称"] == "新增目标"
    assert row["URL"] == "https://example.com/new"
    assert row["抓取间隔（分钟）"] == "15"
    assert row["启用状态"] == "启用"
    assert row["推送渠道"] == "邮件（SMTP）（未配置）、PushPlus（未配置）"
    assert row["记录数"] == 0
    assert row["最近抓取时间"] == "—"

    # 添加成功后表单被清空，恢复默认值
    assert at.text_input(key="add_name").value == ""
    assert at.text_input(key="add_url").value == ""
    assert at.text_input(key="add_title_selector").value == ""
    assert at.text_input(key="add_content_selector").value == ""
    assert at.number_input(key="add_interval").value == 30
    assert at.multiselect(key="add_notify").value == ["wechat_work"]
    assert at.checkbox(key="add_enabled").value is True

    # 暂停/启用与删除下拉框也立即出现新目标
    assert "新增目标" in at.selectbox(key="toggle_target").options
    assert "新增目标" in at.selectbox(key="delete_target").options
    assert "新增目标" in at.selectbox(key="run_target").options


def test_app_add_target_validation_errors_are_readable(sandbox: Sandbox) -> None:
    """重名、非法 URL、空名称都应显示可读错误，不崩溃且不修改 YAML。"""

    _write_targets(_target("已有目标", "https://example.com/existing"))
    at = _run_app()
    _assert_clean(at)

    # 1) 重名
    at.text_input(key="add_name").set_value("已有目标")
    at.text_input(key="add_url").set_value("https://example.com/dup")
    at.button(key="add_submit").click()
    at.run()
    _assert_clean(at)
    assert any("已存在同名监控目标：已有目标" in text for text in _all_texts(at))
    assert [target.name for target in config.load_monitors()] == ["已有目标"]
    # 失败时保留用户输入，方便直接修改重试
    assert at.text_input(key="add_name").value == "已有目标"
    assert at.text_input(key="add_url").value == "https://example.com/dup"

    # 2) 非法 URL
    at.text_input(key="add_name").set_value("坏链接")
    at.text_input(key="add_url").set_value("not-a-url")
    at.button(key="add_submit").click()
    at.run()
    _assert_clean(at)
    assert any("必须是 http/https 地址" in text for text in _all_texts(at))
    assert [target.name for target in config.load_monitors()] == ["已有目标"]

    # 3) 空名称
    at.text_input(key="add_name").set_value("")
    at.text_input(key="add_url").set_value("https://example.com/ok")
    at.button(key="add_submit").click()
    at.run()
    _assert_clean(at)
    assert any("缺少 name" in text for text in _all_texts(at))
    assert [target.name for target in config.load_monitors()] == ["已有目标"]
    assert _metrics(at)["监控目标数"] == "1"


def test_app_manual_run_single_paused_target_refreshes_history_and_can_be_dismissed(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单目标手动抓取：暂停目标也允许执行；结果写入 session_state、历史立即刷新、可关闭。"""

    _write_targets(
        _target("目标甲", "https://example.com/a", enabled=True, notify=["email"]),
        _target("目标乙", "https://example.com/b", enabled=False, notify=[]),
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="旧记录",
        summary="旧摘要",
        created_at="2026-12-16T01:00:00+08:00",
        content_hash="hash-old",
    )

    calls: list[tuple[str, bool]] = []

    def fake_run_once(target: MonitorTarget) -> scheduler.RunResult:
        """伪造一次成功的抓取：真实写入临时数据库，但不访问网络、不推送。"""

        calls.append((target.name, target.enabled))
        record_id = storage.save_record(
            target.name,
            target.url,
            "hash-new",
            "新抓取标题",
            "新抓取摘要",
            created_at="2026-12-16T09:30:00+08:00",
        )
        assert record_id is not None
        return scheduler.RunResult(
            target_name=target.name,
            url=target.url,
            status=scheduler.STATUS_UPDATED,
            title="新抓取标题",
            summary="新抓取摘要",
            content_hash="hash-new",
            record_id=record_id,
            notify={
                "wechat_work": notifier.ChannelResult(
                    "wechat_work", "sent", "企业微信群机器人推送成功"
                ),
                "email": notifier.ChannelResult("email", "skipped", "未配置 SMTP"),
            },
            duration_ms=88,
            detail="新内容已入库并推送",
        )

    monkeypatch.setattr(scheduler, "run_once", fake_run_once)
    at = _run_app()
    _assert_clean(at)
    assert _metrics(at)["历史记录数"] == "1"

    # 选择暂停中的目标乙并手动触发
    at.selectbox(key="run_target").select("目标乙")
    at.run()
    at.button(key="run_now").click()
    at.run()
    _assert_clean(at)

    # 暂停目标允许手动触发：run_once 收到的是目标对象本身（enabled=False）
    assert calls == [("目标乙", False)]

    # 结果区域展示状态、标题、说明与各渠道推送状态
    texts = _all_texts(at)
    assert any("最近一次抓取结果" in text for text in texts)
    # Streamlit 会把提示框开头的 emoji 提取为图标，因此 body 文本为纯中文状态
    assert any(text == "已更新" for text in texts)
    assert any(text == "目标：目标乙" for text in texts)
    assert any(text == "标题：新抓取标题" for text in texts)
    assert any(text == "说明：新内容已入库并推送" for text in texts)
    assert any(
        text
        == "推送：企业微信群机器人：已发送（企业微信群机器人推送成功）；邮件（SMTP）：已跳过（未配置 SMTP）"
        for text in texts
    )
    assert any("耗时 88 ms" in text for text in texts)

    # 结果保存在 session_state 中，rerun 后历史与指标立即刷新
    last_run = at.session_state.get("last_run")
    assert isinstance(last_run, dict)
    assert isinstance(last_run.get("finished_at"), str)
    assert len(last_run["rows"]) == 1
    assert last_run["rows"][0]["status"] == "updated"
    assert last_run["rows"][0]["ok"] is True
    assert _metrics(at)["历史记录数"] == "2"
    history_df = _tables(at)["时间"]
    assert list(history_df["标题"]) == ["新抓取标题", "旧记录"]
    assert list(history_df["摘要"])[0] == "新抓取摘要"
    assert history_df.loc[0, "时间"] == app.format_local_time(
        "2026-12-16T09:30:00+08:00"
    )

    # 结果区域可关闭：点击后 session_state 清理、结果卡片消失、其余页面仍正常
    at.button(key="dismiss_run_results").click()
    at.run()
    _assert_clean(at)
    assert "last_run" not in at.session_state
    texts = _all_texts(at)
    assert not any("最近一次抓取结果" in text for text in texts)
    assert not any(text == "目标：目标乙" for text in texts)
    assert _metrics(at)["历史记录数"] == "2"
    assert "名称" in _tables(at)


def test_app_manual_run_all_enabled_targets(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """“全部启用目标”只把启用中的目标交给 run_all_once，并正确展示多条结果。"""

    _write_targets(
        _target("目标甲", "https://example.com/a", enabled=True, notify=["email"]),
        _target("目标乙", "https://example.com/b", enabled=False),
        _target("目标丙", "https://example.com/c", enabled=True),
    )
    calls: list[tuple[list[str], bool]] = []

    def fake_run_all_once(
        targets: list[MonitorTarget] | None = None, *, include_disabled: bool = False
    ) -> list[scheduler.RunResult]:
        calls.append(([target.name for target in (targets or [])], include_disabled))
        return [
            scheduler.RunResult(
                target_name="目标甲",
                url="https://example.com/a",
                status=scheduler.STATUS_UPDATED,
                title="甲更新",
                summary="甲摘要",
                content_hash="hash-x",
                record_id=11,
                notify={
                    "email": notifier.ChannelResult(
                        "email", "sent", "邮件已发送至 1 个收件人"
                    )
                },
                duration_ms=120,
                detail="新内容已入库并推送",
            ),
            scheduler.RunResult(
                target_name="目标丙",
                url="https://example.com/c",
                status=scheduler.STATUS_FAILED,
                error="抓取失败：HTTP 状态码 404",
                duration_ms=1500,
            ),
        ]

    monkeypatch.setattr(scheduler, "run_all_once", fake_run_all_once)
    at = _run_app()
    _assert_clean(at)

    # 默认抓取范围即“全部启用目标”
    assert at.selectbox(key="run_target").value == app.ALL_TARGETS_VALUE
    at.button(key="run_now").click()
    at.run()
    _assert_clean(at)

    # 只传入启用中的目标（目标甲、目标丙），include_disabled=False
    assert calls == [(["目标甲", "目标丙"], False)]

    texts = _all_texts(at)
    assert any(text == "已更新" for text in texts)
    assert any(text == "失败" for text in texts)
    assert any(text == "目标：目标甲" for text in texts)
    assert any(text == "标题：甲更新" for text in texts)
    assert any(
        text == "推送：邮件（SMTP）：已发送（邮件已发送至 1 个收件人）" for text in texts
    )
    assert any(text == "目标：目标丙" for text in texts)
    assert any(text == "错误：抓取失败：HTTP 状态码 404" for text in texts)

    rows = at.session_state["last_run"]["rows"]
    assert [row["target_name"] for row in rows] == ["目标甲", "目标丙"]
    assert [row["status"] for row in rows] == ["updated", "failed"]
    assert [row["ok"] for row in rows] == [True, False]


def test_app_manual_run_without_enabled_targets_warns(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有启用目标时点击“全部启用目标”：提示用户，不调用抓取、不伪造结果。"""

    _write_targets(_target("暂停目标", "https://example.com/p", enabled=False))
    called: list[Any] = []
    monkeypatch.setattr(scheduler, "run_once", lambda target: called.append(target))
    monkeypatch.setattr(
        scheduler, "run_all_once", lambda *args, **kwargs: called.append("run_all")
    )

    at = _run_app()
    _assert_clean(at)
    at.button(key="run_now").click()
    at.run()
    _assert_clean(at)

    texts = _all_texts(at)
    assert any("当前没有启用的监控目标" in text for text in texts)
    assert called == []
    assert "last_run" not in at.session_state


def test_app_manual_run_isolates_unexpected_exception(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """即使 run_once / run_all_once 意外抛异常，页面也只显示失败结果而不出现 traceback。"""

    _write_targets(_target("目标甲", "https://example.com/a", enabled=True))

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("模拟异常")

    monkeypatch.setattr(scheduler, "run_once", boom)
    at = _run_app()
    _assert_clean(at)

    # 单目标触发
    at.selectbox(key="run_target").select("目标甲")
    at.run()
    at.button(key="run_now").click()
    at.run()
    _assert_clean(at)
    texts = _all_texts(at)
    assert any(text == "失败" for text in texts)
    assert any(
        text == "错误：手动抓取时出现未预期异常：RuntimeError: 模拟异常"
        for text in texts
    )
    rows = at.session_state["last_run"]["rows"]
    assert len(rows) == 1
    assert rows[0]["target_name"] == "目标甲"
    assert rows[0]["status"] == "failed"
    assert rows[0]["ok"] is False
    # 页面其余区域仍正常渲染
    assert _metrics(at)["监控目标数"] == "1"
    assert "名称" in _tables(at)

    # “全部启用目标”同样兜底
    monkeypatch.setattr(scheduler, "run_all_once", boom)
    at.selectbox(key="run_target").select(app.ALL_TARGETS_VALUE)
    at.run()
    at.button(key="run_now").click()
    at.run()
    _assert_clean(at)
    texts = _all_texts(at)
    assert any(
        text == "错误：手动抓取时出现未预期异常：RuntimeError: 模拟异常"
        for text in texts
    )
    assert any(text == "目标：全部启用目标" for text in texts)
    assert at.session_state["last_run"]["rows"][0]["target_name"] == app.ALL_TARGETS_LABEL


def test_app_toggle_target_flow(sandbox: Sandbox) -> None:
    """暂停 / 启用：按钮随状态切换；操作后 YAML、指标与表格立即更新。"""

    _write_targets(
        _target("目标甲", "https://example.com/a", enabled=True),
        _target("目标乙", "https://example.com/b", enabled=False),
    )
    at = _run_app()
    _assert_clean(at)
    assert _metrics(at)["启用中"] == "1"
    assert at.button(key="toggle_submit").label == "暂停该目标"

    # 暂停默认选中的目标甲
    at.button(key="toggle_submit").click()
    at.run()
    _assert_clean(at)
    assert any("已暂停监控目标「目标甲」" in text for text in _all_texts(at))
    assert config.load_monitors()[0].enabled is False
    assert _metrics(at)["启用中"] == "0"
    assert at.button(key="toggle_submit").label == "启用该目标"
    assert _tables(at)["名称"].to_dict("records")[0]["启用状态"] == "暂停"

    # 再次点击：重新启用目标甲
    at.button(key="toggle_submit").click()
    at.run()
    _assert_clean(at)
    assert any("已启用监控目标「目标甲」" in text for text in _all_texts(at))
    assert config.load_monitors()[0].enabled is True
    assert _metrics(at)["启用中"] == "1"
    assert at.button(key="toggle_submit").label == "暂停该目标"

    # 切换到原本暂停的目标乙并启用
    at.selectbox(key="toggle_target").select("目标乙")
    at.run()
    assert at.button(key="toggle_submit").label == "启用该目标"
    at.button(key="toggle_submit").click()
    at.run()
    _assert_clean(at)
    assert any("已启用监控目标「目标乙」" in text for text in _all_texts(at))
    assert config.load_monitors()[1].enabled is True
    assert _metrics(at)["启用中"] == "2"
    assert _tables(at)["名称"].to_dict("records")[1]["启用状态"] == "启用"


def test_app_delete_target_requires_confirm_and_keeps_history(sandbox: Sandbox) -> None:
    """删除目标：未勾选确认时只提示不删除；确认后删除但保留历史记录；确认框自动复位。"""

    _write_targets(
        _target("目标甲", "https://example.com/a", enabled=True),
        _target("目标乙", "https://example.com/b", enabled=True),
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="甲的历史",
        summary="摘要",
        created_at="2026-12-16T02:00:00+08:00",
        content_hash="hash-a1",
    )
    at = _run_app()
    _assert_clean(at)

    # 选择目标甲（on_change 会清空确认框）
    at.selectbox(key="delete_target").select("目标甲")
    at.run()
    assert at.checkbox(key="delete_confirm").value is False

    # 未勾选确认直接点击删除：仅提示，不删除
    at.button(key="delete_submit").click()
    at.run()
    _assert_clean(at)
    assert any("请先勾选确认框" in text for text in _all_texts(at))
    assert [target.name for target in config.load_monitors()] == ["目标甲", "目标乙"]

    # 勾选确认后删除
    at.checkbox(key="delete_confirm").check()
    at.run()
    assert at.checkbox(key="delete_confirm").value is True
    at.button(key="delete_submit").click()
    at.run()
    _assert_clean(at)

    texts = _all_texts(at)
    assert any("已删除监控目标「目标甲」" in text for text in texts)
    assert [target.name for target in config.load_monitors()] == ["目标乙"]
    assert _metrics(at)["监控目标数"] == "1"
    # 历史记录仍保留在数据库中
    assert _metrics(at)["历史记录数"] == "1"
    # 删除后确认框自动复位，避免误删下一个目标
    assert at.checkbox(key="delete_confirm").value is False
    # 下拉框自动回退到剩余目标
    assert at.selectbox(key="delete_target").value == "目标乙"
    assert at.selectbox(key="toggle_target").value == "目标乙"

    # 历史记录保留在抓取历史中
    history_df = _tables(at)["时间"]
    assert list(history_df["标题"]) == ["甲的历史"]

    # 目标表中：剩余配置目标 + 仅存在于历史数据库的孤儿目标
    target_rows = _tables(at)["名称"].to_dict("records")
    assert [row["名称"] for row in target_rows] == ["目标乙", "目标甲"]
    orphan_row = target_rows[1]
    assert orphan_row["URL"] == "—"
    assert orphan_row["抓取间隔（分钟）"] == "—"
    assert orphan_row["启用状态"] == "—"
    assert orphan_row["推送渠道"] == "—"
    assert orphan_row["记录数"] == 1
    assert any("仅存在于历史数据库" in text for text in texts)


def test_app_history_filter_limit_and_refresh(sandbox: Sandbox) -> None:
    """抓取历史：按目标筛选、显示条数、无记录提示；点击“刷新数据”重新读取数据库。"""

    _write_targets(
        _target("目标甲", "https://example.com/a"),
        _target("目标乙", "https://example.com/b"),
        _target("目标丙", "https://example.com/c"),
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="甲1",
        summary="摘要",
        created_at="2026-12-16T01:00:00+08:00",
        content_hash="h-a1",
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="甲2",
        summary="摘要",
        created_at="2026-12-16T02:00:00+08:00",
        content_hash="h-a2",
    )
    _seed_record(
        "目标甲",
        url="https://example.com/a",
        title="甲3",
        summary="摘要",
        created_at="2026-12-16T03:00:00+08:00",
        content_hash="h-a3",
    )
    _seed_record(
        "目标乙",
        url="https://example.com/b",
        title="乙1",
        summary="摘要",
        created_at="2026-12-16T04:00:00+08:00",
        content_hash="h-b1",
    )

    at = _run_app()
    _assert_clean(at)
    assert _metrics(at)["历史记录数"] == "4"
    # 按 id 倒序：最新入库的在前
    assert list(_tables(at)["时间"]["标题"]) == ["乙1", "甲3", "甲2", "甲1"]

    # 按目标筛选
    at.selectbox(key="history_target_filter").select("目标甲")
    at.run()
    _assert_clean(at)
    assert list(_tables(at)["时间"]["标题"]) == ["甲3", "甲2", "甲1"]

    # 选择显示条数
    at.selectbox(key="history_limit").select(20)
    at.run()
    _assert_clean(at)
    assert at.selectbox(key="history_limit").value == 20
    assert len(_tables(at)["时间"]) == 3
    assert any("共显示 3 条记录（最多显示 20 条）" in text for text in _all_texts(at))

    # 切换到目标乙
    at.selectbox(key="history_target_filter").select("目标乙")
    at.run()
    _assert_clean(at)
    assert list(_tables(at)["时间"]["标题"]) == ["乙1"]

    # 目标丙暂无记录：友好提示且不渲染历史表格
    at.selectbox(key="history_target_filter").select("目标丙")
    at.run()
    _assert_clean(at)
    assert "时间" not in _tables(at)
    assert any("所选目标暂无抓取记录" in text for text in _all_texts(at))

    # 外部新增记录后点击“刷新数据”：历史与指标重新读取
    at.selectbox(key="history_target_filter").select("目标乙")
    at.run()
    _seed_record(
        "目标乙",
        url="https://example.com/b",
        title="乙2",
        summary="摘要",
        created_at="2026-12-16T05:00:00+08:00",
        content_hash="h-b2",
    )
    at.button(key="refresh_data").click()
    at.run()
    _assert_clean(at)
    assert list(_tables(at)["时间"]["标题"]) == ["乙2", "乙1"]
    assert _metrics(at)["历史记录数"] == "5"


def test_app_missing_monitors_file_and_invalid_yaml_do_not_crash(
    sandbox: Sandbox,
) -> None:
    """monitors.yaml 缺失或语法错误时：页面给出可读错误与降级提示，不出现 traceback。"""

    # 1) 配置文件缺失
    sandbox.monitors_path.unlink()
    at = _run_app()
    _assert_clean(at)
    texts = _all_texts(at)
    assert any("未找到监控配置文件" in text for text in texts)
    assert any("读取监控目标失败，暂时无法手动抓取" in text for text in texts)
    assert _metrics(at)["监控目标数"] == "0"
    assert any("暂无抓取历史" in text for text in texts)

    # 2) YAML 语法错误
    sandbox.monitors_path.write_text("targets: [\n  - name: 坏\n", encoding="utf-8")
    at2 = _run_app()
    _assert_clean(at2)
    texts2 = _all_texts(at2)
    assert any("不是合法的 YAML" in text for text in texts2)
    assert _metrics(at2)["监控目标数"] == "0"
    # 侧边栏与页脚仍正常渲染
    assert any(str(sandbox.db_path) in text for text in texts2)
    assert any("数据存储于本地 SQLite" in text for text in texts2)


def test_app_sandbox_never_touches_project_database(sandbox: Sandbox) -> None:
    """测试隔离自检：写入的临时库位于 tmp_path，项目 data/monitor.db 未被创建/修改。"""

    _seed_record(
        "隔离目标",
        url="https://example.com/iso",
        title="隔离记录",
        summary="摘要",
        created_at="2026-12-16T02:00:00+08:00",
        content_hash="hash-iso",
    )
    at = _run_app()
    _assert_clean(at)

    assert sandbox.db_path.exists()
    assert config.DB_PATH == sandbox.db_path
    assert _metrics(at)["历史记录数"] == "1"
    # 项目真实数据库路径不指向临时目录之外（本测试全程只读写 tmp_path）
    assert config.DB_PATH.is_relative_to(sandbox.root)
    assert config.MONITORS_FILE.is_relative_to(sandbox.root)
    assert config.ENV_FILE.is_relative_to(sandbox.root)
