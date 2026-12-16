"""SQLite 存储与内容哈希去重模块。

对外提供：
- ``compute_content_hash(title, content) -> str``：基于标题与正文纯文本计算 SHA-256，URL 不参与；
- ``init_db(db_path=None) -> None``：幂等建表与建索引；
- ``is_seen(url, content_hash, db_path=None) -> bool``：判断 ``(url, content_hash)`` 是否已入库；
- ``save_record(...) -> int | None``：写入记录，命中唯一约束时返回 ``None``（并发安全）；
- ``list_records(limit=100, target_name=None, db_path=None) -> list[dict]``：按 id 倒序列出记录；
- ``count_records(target_name=None, db_path=None) -> int``：统计记录总数（供界面指标等场景使用）；
- ``list_targets(db_path=None) -> list[dict]``：按目标分组统计记录数与最近抓取时间。

约定与实现要点：
- 默认数据库路径每次调用时动态读取 ``config.DB_PATH``，不会在模块导入时固定；
- 每个公开函数都会先执行幂等的 ``init_db``，因此可以脱离调度流程独立调用；
- 数据库连接统一由 ``_connect`` 上下文管理器管理：成功提交、异常回滚、无论如何关闭；
- 连接启用 WAL 日志模式、30 秒忙等待（``busy_timeout``）与 30 秒连接超时，降低并发写入
  时的锁冲突；
- ``db_path`` 应是文件路径；SQLite 的 ``:memory:`` 在每个函数独立建连的模型下无法跨调用
  共享数据，仅适用于单次调用的临时场景。
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import config

logger = logging.getLogger(__name__)

# 建表与索引语句；全部使用 IF NOT EXISTS，保证 init_db 幂等。
_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_name TEXT NOT NULL,
        url TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        title TEXT NOT NULL,
        summary TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (url, content_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_records_created_at ON records (created_at)",
    "CREATE INDEX IF NOT EXISTS idx_records_target_name ON records (target_name)",
)

# list_records 返回的字段顺序（与表定义一致）
_RECORD_COLUMNS = "id, target_name, url, content_hash, title, summary, created_at"

# 连接级参数
_CONNECT_TIMEOUT_SECONDS = 30.0
_BUSY_TIMEOUT_MS = 30_000
# 同一进程内的多个线程首次初始化新数据库时串行化，避免同时争抢 WAL 切换锁。
_INIT_LOCK = threading.Lock()
# WAL 切换失败时的重试次数与退避基数（秒）。PRAGMA journal_mode 的锁等待
# 不受 busy_timeout 控制，因此这里需要显式重试。
_WAL_MAX_ATTEMPTS = 6
_WAL_RETRY_BASE_SECONDS = 0.05


# ---------------------------------------------------------------------------
# 内容哈希
# ---------------------------------------------------------------------------


def _normalize_whitespace(value: Any) -> str:
    """把任意文本的连续空白（含换行、制表符、全角空格）压缩为单个空格并去掉首尾空白。"""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def compute_content_hash(title: str, content: str) -> str:
    """计算内容哈希，用于判断页面内容是否真正更新。

    算法：先分别把标题与正文的连续空白统一为单个空格并去掉首尾空白，再用换行符
    拼接后计算 UTF-8 编码的 SHA-256 十六进制摘要：
    ``sha256(f"{normalize(title)}\\n{normalize(content)}")``。

    - URL 不参与哈希：去重键是 ``(url, content_hash)``，同一 URL 内容变化才算更新，
      不同 URL 即使内容相同也各自独立入库；
    - 空白差异（换行、缩进、多余空格）不会导致误判为“内容更新”；
    - 标题与正文的顺序固定，交换两者会得到不同哈希；换行分隔符保证
      ``("a b", "c")`` 与 ``("a", "b c")`` 不会碰撞。

    Args:
        title: 页面标题。
        content: 页面正文纯文本。

    Returns:
        64 位小写十六进制 SHA-256 摘要。
    """
    normalized = f"{_normalize_whitespace(title)}\n{_normalize_whitespace(content)}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 连接与初始化
# ---------------------------------------------------------------------------


def _as_text(value: Any) -> str:
    """把入库字段统一转换为字符串，避免 ``None`` 触发 NOT NULL 约束错误。"""
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _resolve_db_path(db_path: str | Path | None) -> Path:
    """解析数据库路径：显式传入优先，否则动态读取 ``config.DB_PATH``。"""
    if db_path is None:
        return Path(config.DB_PATH)
    return Path(db_path)


def _now_iso() -> str:
    """返回带本地时区偏移的 ISO 8601 时间字符串（精确到秒）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _enable_wal(conn: sqlite3.Connection) -> bool:
    """尝试把连接切到 WAL 日志模式；被短暂锁住时重试，最终失败则降级。

    SQLite 在全新数据库上切换 ``journal_mode=WAL`` 时，如果另一个连接正好持有
    写锁，会直接抛出 ``database is locked``，``busy_timeout`` 对该 PRAGMA 不生效。
    多线程/多进程同时首次启动时因此可能偶发失败。这里做短重试；如果持续被占用，
    则记录警告并返回 ``False``，让流程继续以默认回滚日志模式运行，而不是让
    整个目标或调度任务失败。WAL 是持久化设置，一旦有连接成功切换，后续连接
    只需读取当前模式即可快速返回。
    """

    for attempt in range(_WAL_MAX_ATTEMPTS):
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            current = str(row[0]).lower() if row and row[0] is not None else ""
            if current == "wal":
                return True

            row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            mode = str(row[0]).lower() if row and row[0] is not None else ""
            if mode == "wal":
                return True
            # 内存数据库等场景无法使用 WAL，属于预期结果，不视为错误。
            logger.debug("当前数据库不支持或未启用 WAL，使用日志模式：%r", mode)
            return False
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            if attempt + 1 >= _WAL_MAX_ATTEMPTS:
                logger.warning(
                    "数据库暂时被其他连接占用，未能切换 WAL；"
                    "本次使用默认日志模式继续（不影响读写正确性）：%s",
                    exc,
                )
                return False
            time.sleep(_WAL_RETRY_BASE_SECONDS * (2**attempt))
    return False


@contextmanager
def _connect(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """打开数据库连接，并保证提交 / 回滚 / 关闭一定执行。

    - 正常退出：``commit`` 后 ``close``；
    - 代码块内抛出异常（含 ``commit`` 自身失败）：``rollback`` 后 ``close`` 并继续抛出；
    - 自动创建数据库文件所在目录；启用 WAL、``busy_timeout=30000``（毫秒）与
      ``timeout=30``（秒）。
    """
    path = _resolve_db_path(db_path)
    path_text = str(path)
    if path_text != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(path_text, timeout=_CONNECT_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        # 先设置忙等待，再尝试 WAL；WAL 切换本身不遵循 busy_timeout，
        # 由 _enable_wal 做有限重试与降级。
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        # WAL 允许读写并发，配合 busy_timeout 可显著降低多线程写入时的锁冲突。
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except sqlite3.Error as exc:  # pragma: no cover - 回滚失败时仍要关闭连接
            logger.warning("回滚数据库事务失败（%s）：%s", path_text, exc)
        raise
    finally:
        try:
            conn.close()
        except sqlite3.Error as exc:  # pragma: no cover - 关闭失败不应覆盖主异常
            logger.warning("关闭数据库连接失败（%s）：%s", path_text, exc)


def init_db(db_path: str | Path | None = None) -> None:
    """初始化数据库：幂等创建 ``records`` 表及索引。

    Args:
        db_path: 数据库文件路径；``None`` 时使用 ``config.DB_PATH``。
    """
    # 同一进程内串行化首次建库，降低全新数据库同时切换 WAL 的竞争；
    # 跨进程的短暂锁竞争由 _enable_wal 的重试与 busy_timeout 兜底。
    with _INIT_LOCK:
        with _connect(db_path) as conn:
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)


# ---------------------------------------------------------------------------
# 写入与查询
# ---------------------------------------------------------------------------


def is_seen(
    url: str, content_hash: str, db_path: str | Path | None = None
) -> bool:
    """判断 ``(url, content_hash)`` 是否已经入库（即该 URL 的该内容是否已处理过）。"""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM records WHERE url = ? AND content_hash = ? LIMIT 1",
            (_as_text(url), _as_text(content_hash)),
        ).fetchone()
    return row is not None


def save_record(
    target_name: str,
    url: str,
    content_hash: str,
    title: str,
    summary: str,
    created_at: str | None = None,
    db_path: str | Path | None = None,
) -> int | None:
    """保存一条抓取记录。

    依赖唯一约束 ``(url, content_hash)`` 实现去重：如果相同 URL 与内容哈希的记录已存在，
    返回 ``None`` 而不抛异常。冲突判断由数据库唯一约束完成，因此多线程/多进程并发写入
    时也只有一条记录能成功落库。

    Args:
        target_name: 监控目标名称。
        url: 页面地址。
        content_hash: ``compute_content_hash`` 计算出的内容哈希。
        title: 页面标题。
        summary: 中文摘要（或降级摘要）。
        created_at: 抓取时间；``None`` 时自动生成带本地时区偏移的 ISO 8601 时间。
        db_path: 数据库文件路径；``None`` 时使用 ``config.DB_PATH``。

    Returns:
        成功时返回新记录的自增 id；命中 ``(url, content_hash)`` 唯一约束时返回 ``None``。
    """
    init_db(db_path)
    created_value = _now_iso() if created_at is None else _as_text(created_at)
    values = (
        _as_text(target_name),
        _as_text(url),
        _as_text(content_hash),
        _as_text(title),
        _as_text(summary),
        created_value,
    )
    with _connect(db_path) as conn:
        try:
            cursor = conn.execute(
                "INSERT INTO records "
                "(target_name, url, content_hash, title, summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                values,
            )
        except sqlite3.IntegrityError as exc:
            # 命中 (url, content_hash) 唯一约束：视为重复记录，返回 None。
            # 这里只记录 URL 与原因，不打印摘要或正文，避免日志泄露页面内容。
            logger.info("记录已存在，跳过保存（url=%s）：%s", _as_text(url), exc)
            return None
        record_id = cursor.lastrowid
    if record_id is None:
        logger.warning("记录已写入但未获取到自增 id（url=%s）", _as_text(url))
        return None
    return int(record_id)


def list_records(
    limit: int = 100,
    target_name: str | None = None,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """按 id 倒序（最新在前）列出抓取记录。

    Args:
        limit: 最多返回条数；``<= 0`` 时返回空列表。
        target_name: 仅返回指定目标的记录；``None`` 表示不过滤。
        db_path: 数据库文件路径；``None`` 时使用 ``config.DB_PATH``。

    Returns:
        字典列表，字段为 ``id``、``target_name``、``url``、``content_hash``、``title``、
        ``summary``、``created_at``。
    """
    init_db(db_path)
    limit_value = 100 if limit is None else int(limit)
    if limit_value <= 0:
        return []

    sql = f"SELECT {_RECORD_COLUMNS} FROM records"
    params: list[Any] = []
    if target_name is not None:
        sql += " WHERE target_name = ?"
        params.append(_as_text(target_name))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit_value)

    with _connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def count_records(
    target_name: str | None = None,
    db_path: str | Path | None = None,
) -> int:
    """统计抓取记录总数。

    Args:
        target_name: 仅统计指定目标；``None`` 表示统计全部记录。
        db_path: 数据库文件路径；``None`` 时使用 ``config.DB_PATH``。

    Returns:
        满足条件的记录条数（无记录时为 0）。
    """
    init_db(db_path)
    sql = "SELECT COUNT(*) AS total FROM records"
    params: list[Any] = []
    if target_name is not None:
        sql += " WHERE target_name = ?"
        params.append(_as_text(target_name))

    with _connect(db_path) as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["total"]) if row is not None else 0


def list_targets(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """按监控目标分组统计抓取情况。

    Args:
        db_path: 数据库文件路径；``None`` 时使用 ``config.DB_PATH``。

    Returns:
        字典列表，按 ``target_name`` 升序排列；每个字典包含：
        - ``target_name``：目标名称；
        - ``record_count``：该目标已入库的记录数；
        - ``last_captured_at``：该目标最近一次记录的 ``created_at``（记录中最大时间字符串）。
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT target_name, COUNT(*) AS record_count, "
            "MAX(created_at) AS last_captured_at "
            "FROM records GROUP BY target_name ORDER BY target_name ASC"
        ).fetchall()
    return [
        {
            "target_name": row["target_name"],
            "record_count": int(row["record_count"]),
            "last_captured_at": row["last_captured_at"],
        }
        for row in rows
    ]
