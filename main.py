"""程序入口：初始化数据库与配置，运行一次或启动常驻调度。

常用命令：
    python main.py                # 常驻调度（默认启动后立即执行一轮）
    python main.py --once         # 立即执行一轮所有启用目标后退出
    python main.py --check        # 只做配置与数据库自检，不抓取
    python main.py --once --target "Python 官方招聘"
"""

from __future__ import annotations

import argparse
import logging
from typing import Sequence

import config
from config import ConfigError, MonitorTarget
from core import storage
from core.scheduler import (
    STATUS_LABELS,
    MonitorScheduler,
    run_all_once,
)

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""

    parser = argparse.ArgumentParser(
        prog="python main.py",
        description="网页监控 + AI 摘要推送：定时抓取网页、哈希去重、生成中文摘要并多渠道推送。",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="立即执行一轮所有启用目标后退出（适合配合 Windows 任务计划程序）。",
    )
    parser.add_argument(
        "--target",
        metavar="NAME",
        default=None,
        help="只处理指定名称的监控目标；与 --once 同用时，即使是暂停状态也会执行一次。",
    )
    parser.add_argument(
        "--skip-startup-run",
        action="store_true",
        help="常驻模式下启动时先不抓取，等第一个间隔到期再运行（默认启动即执行一轮）。",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查配置、监控目标和数据库是否可用，不抓取、不推送。",
    )
    return parser


def _select_targets(all_targets: Sequence[MonitorTarget], name: str | None) -> list[MonitorTarget]:
    """按 --target 过滤目标；不存在时给出可读的错误列表。"""

    if not name:
        return list(all_targets)
    selected = [target for target in all_targets if target.name == name]
    if selected:
        return selected
    available = "、".join(target.name for target in all_targets) or "（无）"
    raise ConfigError(f"未找到监控目标「{name}」。当前可用目标：{available}")


def _print_config_summary(targets: Sequence[MonitorTarget]) -> None:
    """打印不含密钥的配置摘要与监控目标清单。"""

    current = config.settings
    enabled = sum(1 for target in targets if target.enabled)
    configured_channels = current.configured_channels()
    print("=" * 74)
    print("网页监控 + AI 摘要推送")
    print("=" * 74)
    print(f"项目目录   : {config.BASE_DIR}")
    print(f"数据库     : {config.DB_PATH}")
    print(f"日志文件   : {current.log_path}")
    print(
        "大模型     : "
        + (
            f"{current.llm_model} @ {current.llm_base_url}（Key 已配置）"
            if current.llm_configured
            else "未完整配置，将使用正文摘录降级"
        )
    )
    print(
        "推送渠道   : "
        + (
            "、".join(config.CHANNEL_LABELS.get(name, name) for name in configured_channels)
            if configured_channels
            else "未配置（仅写入数据库）"
        )
    )
    print(f"监控目标   : 共 {len(targets)} 个，启用 {enabled} 个，暂停 {len(targets) - enabled} 个")
    for target in targets:
        if target.notify is None:
            notify_text = "跟随全局配置"
        elif target.notify:
            notify_text = "、".join(target.notify)
        else:
            notify_text = "不推送"
        state = "启用" if target.enabled else "暂停"
        print(
            f"  - [{state}] {target.name} | 每 {target.interval_minutes} 分钟 | "
            f"通知：{notify_text} | {target.url}"
        )
    print("-" * 74)

    problems = current.check()
    if problems:
        print("配置检查：以下关键配置缺失，程序将以降级模式运行：")
        for item in problems:
            print(f"  - {item}")
        print("  提示：未配置大模型时使用正文前 200 字作为降级摘要；")
        print("        未配置推送渠道时只抓取、去重、入库，不发送通知。")
        print("        复制 .env.example 为 .env 并填写后即可启用完整功能。")
    else:
        print("配置检查：通过（大模型与至少一个推送渠道均已配置）。")
    print("=" * 74)


def _print_results(results: Sequence[object]) -> None:
    """以人类可读格式打印一轮运行结果。"""

    if not results:
        print("没有执行任何目标。")
        return
    print("-" * 74)
    print("本轮执行结果：")
    for result in results:
        # 这里的 duck typing 避免为了打印而引入额外类型依赖。
        status = getattr(result, "status", "failed")
        label = STATUS_LABELS.get(status, status)
        target_name = getattr(result, "target_name", "未知目标")
        title = getattr(result, "title", "")
        error = getattr(result, "error", "")
        detail = getattr(result, "detail", "")
        record_id = getattr(result, "record_id", None)
        report = getattr(result, "notify", {}) or {}
        duration = getattr(result, "duration_ms", 0)

        line = f"[{label}] {target_name}"
        if title:
            line += f" | {title}"
        if duration:
            line += f"（{duration} ms）"
        print(line)
        if error:
            print(f"    错误：{error}")
        elif detail:
            print(f"    说明：{detail}")
        if record_id is not None:
            print(f"    记录 ID：{record_id}")
        if report:
            channel_text = "，".join(
                f"{channel}={getattr(item, 'status', 'failed')}"
                for channel, item in report.items()
            )
            print(f"    推送：{channel_text}")
    print("-" * 74)


def _summarize_results(results: Sequence[object]) -> str:
    """生成结果计数摘要文本。"""

    counts = {status: 0 for status in STATUS_LABELS}
    for result in results:
        status = getattr(result, "status", "failed")
        counts[status] = counts.get(status, 0) + 1
    parts = [
        f"{STATUS_LABELS.get(status, status)} {count} 个"
        for status, count in counts.items()
        if count
    ]
    return "，".join(parts) if parts else "无结果"


def main(argv: Sequence[str] | None = None) -> int:
    """主函数，返回进程退出码（0 表示正常完成，1 表示配置/启动失败）。"""

    parser = build_parser()
    args = parser.parse_args(argv)

    # 日志初始化本身可能因日志目录不可写而降级，但不应阻塞主流程。
    try:
        config.setup_logging()
    except Exception:  # pragma: no cover - 极端环境下的日志兜底
        logging.basicConfig(level=logging.INFO)
        logger.exception("日志初始化失败，已回退到基础控制台日志")

    # 1) 初始化数据库：失败属于不可恢复的启动错误，给出明确提示并退出。
    try:
        storage.init_db()
    except Exception as exc:
        logger.exception("数据库初始化失败")
        print(f"[错误] 数据库初始化失败：{exc}")
        print(f"请检查目录是否可写：{config.DATA_DIR}")
        return 1

    # 2) 读取监控目标：YAML 语法错误、文件缺失都给出明确提示。
    try:
        all_targets = config.load_monitors()
        targets = _select_targets(all_targets, args.target)
    except ConfigError as exc:
        logger.error("读取监控配置失败：%s", exc)
        print(f"[错误] {exc}")
        return 1
    except Exception as exc:
        logger.exception("读取监控配置时出现未预期异常")
        print(f"[错误] 读取监控配置失败：{exc}")
        return 1

    try:
        _print_config_summary(targets)
    except Exception:  # 摘要打印失败不应阻断运行
        logger.exception("打印配置摘要失败")

    if args.check:
        print("[检查] 配置、监控目标与数据库均已通过基础检查，未执行抓取。")
        logger.info("--check 自检完成")
        return 0

    if not targets:
        print("[错误] 没有可用的监控目标。请在 monitors.yaml 的 targets 下至少配置一个目标。")
        logger.error("没有可用的监控目标")
        return 1

    # 3) --once：执行一轮后退出。显式指定 --target 时允许手动触发暂停目标。
    if args.once:
        runnable = targets if args.target else [t for t in targets if t.enabled]
        if not runnable:
            print("[错误] 没有启用的监控目标。请启用至少一个目标，或使用 --target 指定。")
            logger.error("--once 没有启用的监控目标")
            return 1
        print(f"开始执行一轮抓取（{len(runnable)} 个目标）...")
        results = run_all_once(
            runnable,
            include_disabled=bool(args.target),
        )
        _print_results(results)
        print(f"本轮完成：{_summarize_results(results)}")
        logger.info("--once 运行结束：%s", _summarize_results(results))
        # 单个目标失败属于运行时错误，已被隔离并记录；进程仍正常退出，
        # 便于任务计划程序按固定频率继续巡检。
        return 0

    # 4) 常驻调度。
    if args.skip_startup_run:
        print("常驻调度启动后不会立即抓取，将在各自间隔到期后首次运行。")
    else:
        print("常驻调度启动后会立即执行一轮，之后按各目标间隔运行。")

    enabled_count = sum(1 for target in targets if target.enabled)
    if enabled_count == 0:
        print("[错误] 没有启用的监控目标，无法启动常驻调度。请在 monitors.yaml 中启用至少一个目标。")
        logger.error("没有启用的监控目标，常驻调度未启动")
        return 1

    try:
        scheduler = MonitorScheduler(
            targets,
            run_on_startup=not args.skip_startup_run,
        )
    except Exception as exc:
        logger.exception("创建调度器失败")
        print(f"[错误] 创建调度器失败：{exc}")
        return 1

    try:
        scheduler.start()
    except KeyboardInterrupt:
        print("\n收到退出信号，调度器已停止。")
        logger.info("收到 KeyboardInterrupt，调度器已停止")
        return 0
    except ConfigError as exc:
        logger.error("启动调度器失败：%s", exc)
        print(f"[错误] {exc}")
        return 1
    except Exception as exc:
        logger.exception("调度器运行期间发生未预期异常")
        print(f"[错误] 调度器运行失败：{exc}")
        print("请查看日志文件排查：", config.settings.log_path)
        return 1

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        # 极早期（调度器启动前）收到 Ctrl+C 时的兜底。
        print("\n已退出。")
        raise SystemExit(0)
