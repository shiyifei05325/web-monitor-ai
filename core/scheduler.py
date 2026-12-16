"""抓取流水线与 APScheduler 定时调度。

单条流水线：抓取 -> 解析 -> 哈希去重 -> AI 摘要 -> 入库 -> 多渠道推送。
任何一个目标的异常都会被隔离，不会影响其他目标或常驻调度进程。
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import partial
from typing import Any, Mapping, Sequence

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

import config
from config import ConfigError, MonitorTarget
from core import fetcher, notifier, parser, storage, summarizer

logger = logging.getLogger(__name__)

# 运行结果状态常量，UI 与测试统一引用，避免魔法字符串散落。
STATUS_UPDATED = "updated"
STATUS_DUPLICATE = "duplicate"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

STATUS_LABELS: dict[str, str] = {
    STATUS_UPDATED: "已更新",
    STATUS_DUPLICATE: "内容未变化",
    STATUS_SKIPPED: "已跳过",
    STATUS_FAILED: "失败",
}


@dataclass
class RunResult:
    """一次抓取流水线的结构化结果，供 CLI 展示、UI 展示与测试断言。"""

    target_name: str
    url: str
    status: str
    title: str = ""
    summary: str = ""
    content_hash: str = ""
    record_id: int | None = None
    notify: dict[str, notifier.ChannelResult] = field(default_factory=dict)
    duration_ms: int = 0
    error: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        """没有发生异常即视为流程正常完成（去重、跳过也算正常）。"""

        return self.status in {STATUS_UPDATED, STATUS_DUPLICATE, STATUS_SKIPPED}

    def to_dict(self) -> dict[str, Any]:
        """转成可序列化字典，方便 Streamlit session_state 与日志使用。"""

        return asdict(self)


def _shorten(text: str, limit: int = 80) -> str:
    """压缩日志中的长文本，避免刷屏。"""

    compact = " ".join(str(text).split())
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "..."


def _elapsed_ms(started: float) -> int:
    """计算从 started 到现在的毫秒数。"""

    return max(0, int((time.perf_counter() - started) * 1000))


def resolve_notify_channels(target: MonitorTarget) -> list[str]:
    """解析目标实际要尝试的推送渠道。

    - ``notify is None``：使用 ``.env`` 中当前已配置的全部渠道；
    - 显式列表：按列表发送（未配置的渠道由 notifier 记为 skipped）。
    """

    if target.notify is None:
        return config.settings.configured_channels()
    return [channel for channel in target.notify if channel in config.SUPPORTED_CHANNELS]


def _coerce_target(target: MonitorTarget | Mapping[str, Any] | str) -> MonitorTarget:
    """允许 run_once 接收目标对象、字典或目标名称，便于手工调用与测试。"""

    if isinstance(target, MonitorTarget):
        return target
    if isinstance(target, str):
        for candidate in config.load_monitors():
            if candidate.name == target:
                return candidate
        raise ConfigError(f"未找到监控目标：{target}")
    if isinstance(target, Mapping):
        return MonitorTarget.from_dict(target)
    raise TypeError(f"不支持的监控目标类型：{type(target).__name__}")


def _failed_result(
    target: MonitorTarget,
    started: float,
    error: str,
    *,
    title: str = "",
    summary: str = "",
    content_hash: str = "",
    notify: dict[str, notifier.ChannelResult] | None = None,
) -> RunResult:
    """构造失败结果并记录日志。"""

    message = str(error).strip() or "未知错误"
    logger.error("目标「%s」处理失败：%s", target.name, message)
    return RunResult(
        target_name=target.name,
        url=target.url,
        status=STATUS_FAILED,
        title=title,
        summary=summary,
        content_hash=content_hash,
        notify=notify or {},
        duration_ms=_elapsed_ms(started),
        error=message,
    )


def _run_target(target: MonitorTarget, started: float) -> RunResult:
    """执行单个目标的完整流水线；调用方负责最外层异常兜底。"""

    logger.info("开始抓取目标「%s」：%s", target.name, target.url)

    # 1) 抓取网页：网络、超时、非 200 等错误统一转为 FetchError 子类。
    try:
        html = fetcher.fetch(target.url, headers=target.headers or None)
    except fetcher.FetchError as exc:
        # 抓取失败属于可预期的运行期错误，错误消息已包含 URL、状态码/重试信息；
        # 这里不打印整段堆栈，避免常驻日志被单次 404 刷屏。
        return _failed_result(target, started, f"抓取失败：{exc}")
    if not html or not html.strip():
        return _failed_result(target, started, "抓取失败：返回的 HTML 为空")
    logger.info("目标「%s」抓取成功，HTML 长度 %s 字符", target.name, len(html))

    # 2) 解析标题与正文：parser 对选择器失效、页面结构异常做了优雅降级。
    try:
        parsed = parser.parse(
            html,
            target.url,
            target.title_selector,
            target.content_selector,
        )
    except Exception as exc:  # parser 约定不抛异常，这里仍做防御性隔离
        logger.exception("目标「%s」解析异常", target.name)
        return _failed_result(target, started, f"解析失败：{exc}")

    title = str(parsed.get("title") or "").strip() or target.name
    content = str(parsed.get("content") or "").strip()
    logger.info(
        "目标「%s」解析完成：标题=%s，正文 %s 字符",
        target.name,
        _shorten(title),
        len(content),
    )
    if not content:
        logger.warning("目标「%s」未提取到有效正文，跳过摘要与推送", target.name)
        return RunResult(
            target_name=target.name,
            url=target.url,
            status=STATUS_SKIPPED,
            title=title,
            duration_ms=_elapsed_ms(started),
            detail="未提取到有效正文，可能是选择器失效或页面为空",
        )

    # 3) 计算内容哈希并去重：只有真正变化的内容才进入摘要与推送。
    try:
        content_hash = storage.compute_content_hash(title, content)
        if storage.is_seen(target.url, content_hash):
            logger.info("目标「%s」内容未变化（hash=%s），跳过摘要与推送", target.name, content_hash[:12])
            return RunResult(
                target_name=target.name,
                url=target.url,
                status=STATUS_DUPLICATE,
                title=title,
                content_hash=content_hash,
                duration_ms=_elapsed_ms(started),
                detail="内容哈希已存在，未重复推送",
            )
    except Exception as exc:
        logger.exception("目标「%s」哈希去重异常", target.name)
        return _failed_result(target, started, f"去重失败：{exc}", title=title)

    # 4) 生成中文摘要：接口异常时 summarizer 内部重试并降级，不会中断流程。
    try:
        summary = summarizer.summarize(title, content, target.url)
    except Exception:  # summarizer 约定不抛异常，这里仍兜底
        logger.exception("目标「%s」摘要生成异常，启用降级摘要", target.name)
        summary = summarizer.build_fallback_summary(title, content, target.url)
    summary = str(summary).strip()
    if not summary:
        summary = summarizer.build_fallback_summary(title, content, target.url)
    logger.info("目标「%s」摘要完成，长度 %s 字符", target.name, len(summary))

    # 5) 入库：唯一约束 (url, content_hash) 保证并发场景下也不会重复。
    try:
        record_id = storage.save_record(
            target.name,
            target.url,
            content_hash,
            title,
            summary,
        )
    except Exception as exc:
        logger.exception("目标「%s」保存记录失败", target.name)
        return _failed_result(
            target,
            started,
            f"入库失败：{exc}",
            title=title,
            summary=summary,
            content_hash=content_hash,
        )
    if record_id is None:
        # 极小概率的并发竞态：另一个线程/进程刚插入了相同内容。
        logger.info("目标「%s」在保存阶段检测到重复内容，跳过推送", target.name)
        return RunResult(
            target_name=target.name,
            url=target.url,
            status=STATUS_DUPLICATE,
            title=title,
            summary=summary,
            content_hash=content_hash,
            duration_ms=_elapsed_ms(started),
            detail="并发写入时检测到内容已存在，未重复推送",
        )
    logger.info("目标「%s」新记录已入库，id=%s", target.name, record_id)

    # 6) 推送：逐个渠道独立执行，失败只影响该渠道。
    channels = resolve_notify_channels(target)
    report: dict[str, notifier.ChannelResult] = {}
    if channels:
        try:
            message = notifier.format_notification(
                target.name, title, summary, target.url
            )
            report = notifier.send(message, channels, subject=title)
        except Exception as exc:  # notifier 约定不抛异常，这里仍兜底
            logger.exception("目标「%s」推送阶段异常", target.name)
            report = {
                channel: notifier.ChannelResult(
                    channel=channel, status="failed", detail=str(exc)
                )
                for channel in channels
            }
        sent = [name for name, item in report.items() if item.status == "sent"]
        failed = [name for name, item in report.items() if item.status == "failed"]
        skipped = [name for name, item in report.items() if item.status == "skipped"]
        logger.info(
            "目标「%s」推送完成：成功=%s，失败=%s，跳过=%s",
            target.name,
            sent or "无",
            failed or "无",
            skipped or "无",
        )
    else:
        logger.info(
            "目标「%s」未配置或未启用推送渠道，已入库但跳过推送", target.name
        )

    # 推送结果只影响结果说明，不改变“新内容已入库”这一事实。
    if not report:
        detail = "新内容已入库，未启用推送"
    elif any(item.status == "sent" for item in report.values()):
        detail = "新内容已入库并推送"
    else:
        detail = "新内容已入库，但没有渠道推送成功（未配置或发送失败）"

    return RunResult(
        target_name=target.name,
        url=target.url,
        status=STATUS_UPDATED,
        title=title,
        summary=summary,
        content_hash=content_hash,
        record_id=record_id,
        notify=report,
        duration_ms=_elapsed_ms(started),
        detail=detail,
    )


def run_once(target: MonitorTarget | Mapping[str, Any] | str) -> RunResult:
    """立即执行一个目标，返回结构化结果；任何异常都不会向外抛出。"""

    started = time.perf_counter()
    try:
        resolved = _coerce_target(target)
    except Exception as exc:
        logger.exception("监控目标参数无效，无法执行")
        name = target.name if isinstance(target, MonitorTarget) else str(target)
        url = target.url if isinstance(target, MonitorTarget) else ""
        return RunResult(
            target_name=name,
            url=url,
            status=STATUS_FAILED,
            duration_ms=_elapsed_ms(started),
            error=f"监控目标配置无效：{exc}",
        )

    try:
        storage.init_db()
        return _run_target(resolved, started)
    except Exception as exc:
        # 最外层兜底：确保调度线程与 Streamlit 永远不会因为单条任务崩溃。
        logger.exception("目标「%s」出现未预期异常", resolved.name)
        return _failed_result(
            resolved,
            started,
            f"未预期异常：{type(exc).__name__}: {exc}",
        )


def run_all_once(
    targets: Sequence[MonitorTarget] | None = None,
    *,
    include_disabled: bool = False,
) -> list[RunResult]:
    """顺序执行所有目标一次；默认只运行启用中的目标。

    顺序执行便于在日志和命令行输出中保持稳定顺序；单个目标失败不会中断
    后续目标。
    """

    if targets is None:
        targets = config.load_monitors()
    results: list[RunResult] = []
    for target in targets:
        if not target.enabled and not include_disabled:
            logger.info("目标「%s」已暂停，跳过本次执行", target.name)
            continue
        results.append(run_once(target))
    return results


class MonitorScheduler:
    """APScheduler 封装：为每个启用目标注册独立的 IntervalTrigger 任务。"""

    def __init__(
        self,
        targets: Sequence[MonitorTarget] | None = None,
        *,
        run_on_startup: bool | None = None,
        scheduler: BlockingScheduler | None = None,
    ) -> None:
        self.targets: list[MonitorTarget] = (
            list(targets) if targets is not None else config.load_monitors()
        )
        self.run_on_startup = (
            config.settings.run_on_startup
            if run_on_startup is None
            else bool(run_on_startup)
        )
        self._scheduler = scheduler
        self._registered = False
        # 防止传入重名目标导致 job id 冲突；配置加载时已去重，这里再校验一次。
        names = [target.name for target in self.targets]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ConfigError(f"监控目标名称重复，无法注册调度任务：{', '.join(duplicates)}")

    @property
    def scheduler(self) -> BlockingScheduler:
        """懒加载 APScheduler 实例，方便测试注入。"""

        if self._scheduler is None:
            options: dict[str, Any] = {}
            if config.settings.timezone:
                options["timezone"] = config.settings.timezone
            try:
                self._scheduler = BlockingScheduler(**options)
            except Exception as exc:
                raise ConfigError(
                    f"创建调度器失败，请检查 TIMEZONE 配置（{config.settings.timezone!r}）：{exc}"
                ) from exc
        return self._scheduler

    def register_jobs(self) -> None:
        """按目标间隔注册任务；原任务会被替换，重复调用是安全的。"""

        if self._registered:
            return
        scheduler = self.scheduler
        enabled_targets = [target for target in self.targets if target.enabled]
        for target in self.targets:
            if not target.enabled:
                logger.info("目标「%s」已暂停，不注册定时任务", target.name)
        for target in enabled_targets:
            interval_minutes = float(target.interval_minutes)
            # 误触发宽限：至少 60 秒，最多 1 小时；避免机器休眠后补跑大量任务。
            grace_seconds = max(60, min(3600, int(interval_minutes * 60)))
            options: dict[str, Any] = {
                "trigger": IntervalTrigger(minutes=interval_minutes),
                "id": f"monitor:{target.name}",
                "name": f"monitor:{target.name}",
                "func": partial(self._run_scheduled, target),
                "replace_existing": True,
                "max_instances": 1,
                "coalesce": True,
                "misfire_grace_time": grace_seconds,
            }
            if self.run_on_startup:
                # 启动后立即执行一次，之后按 IntervalTrigger 的间隔运行。
                options["next_run_time"] = datetime.now(scheduler.timezone)
            scheduler.add_job(**options)
            logger.info(
                "已注册目标「%s」：间隔 %.2f 分钟，启动即执行=%s",
                target.name,
                interval_minutes,
                self.run_on_startup,
            )
        self._registered = True
        if not enabled_targets:
            logger.warning("没有启用的监控目标，调度器不会执行任何任务")

    def _run_scheduled(self, target: MonitorTarget) -> None:
        """APScheduler 回调：执行单目标并对结果做摘要日志。"""

        try:
            result = run_once(target)
            if result.status == STATUS_UPDATED:
                logger.info(
                    "定时任务「%s」完成：新内容已入库（%s ms）",
                    target.name,
                    result.duration_ms,
                )
            elif result.status == STATUS_FAILED:
                logger.error("定时任务「%s」失败：%s", target.name, result.error)
            else:
                logger.info(
                    "定时任务「%s」结束：%s（%s）",
                    target.name,
                    STATUS_LABELS.get(result.status, result.status),
                    result.detail or result.error,
                )
        except Exception:
            # 理论上 run_once 已经兜底；这里再隔离一次，保证 APScheduler
            # 线程不会因未捕获异常而打出难以追踪的堆栈。
            logger.exception("定时任务「%s」出现未捕获异常", target.name)

    def start(self) -> None:
        """启动阻塞式调度器，常驻运行直到 Ctrl+C。"""

        self.register_jobs()
        scheduler = self.scheduler
        if not scheduler.get_jobs():
            raise ConfigError(
                "没有启用的监控目标，无法启动常驻调度。请先在 monitors.yaml 中启用至少一个目标。"
            )
        logger.info(
            "调度器启动：共 %s 个任务；按 Ctrl+C 退出",
            len(scheduler.get_jobs()),
        )
        try:
            scheduler.start()
        finally:
            if getattr(scheduler, "running", False):
                try:
                    scheduler.shutdown(wait=False)
                except Exception:
                    logger.exception("关闭调度器时出现异常")

    def shutdown(self) -> None:
        """主动关闭调度器（主要供测试与嵌入式调用）。"""

        if self._scheduler is not None and getattr(self._scheduler, "running", False):
            self._scheduler.shutdown(wait=False)
