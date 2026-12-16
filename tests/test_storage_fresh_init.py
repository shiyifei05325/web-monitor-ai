"""回归测试：全新数据库被并发首次初始化/写入时不应出现 database is locked。

SQLite 在全新数据库上执行 ``PRAGMA journal_mode=WAL`` 时的锁等待不受
``busy_timeout`` 控制；本项目通过进程内初始化锁 + WAL 切换重试 + 降级解决。
这些用例模拟多个线程同时首次使用同一个数据库文件的场景。
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core import storage


def _read_journal_mode(db_path: Path) -> str:
    """读取数据库当前的日志模式。"""

    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute("PRAGMA journal_mode").fetchone()
    return str(row[0]).lower() if row else ""


def test_parallel_init_db_on_fresh_database(tmp_path: Path) -> None:
    """8 个线程同时初始化全新数据库，不应抛 database is locked。"""

    for round_index in range(8):
        db_path = tmp_path / f"init-{round_index}.db"
        workers = 8
        barrier = threading.Barrier(workers)
        errors: list[BaseException] = []

        def init_worker(_: int) -> None:
            try:
                barrier.wait(timeout=10)
                storage.init_db(db_path=db_path)
            except BaseException as exc:  # 记录后统一断言，避免线程异常被吞
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(init_worker, range(workers)))

        assert errors == [], f"第 {round_index} 轮初始化失败：{errors!r}"
        assert storage.count_records(db_path=db_path) == 0
        assert _read_journal_mode(db_path) == "wal"


def test_parallel_save_on_fresh_database_only_one_succeeds(tmp_path: Path) -> None:
    """8 个线程同时首次写同一内容：全部正常返回，且唯一约束只放行一条。"""

    content_hash = storage.compute_content_hash("并发标题", "并发正文")
    for round_index in range(12):
        db_path = tmp_path / f"save-{round_index}.db"
        workers = 8
        barrier = threading.Barrier(workers)
        results: list[int | None] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def save_worker(index: int) -> None:
            try:
                barrier.wait(timeout=10)
                record_id = storage.save_record(
                    target_name="并发目标",
                    url="https://example.com/page",
                    content_hash=content_hash,
                    title="并发标题",
                    summary=f"并发摘要 {index}",
                    db_path=db_path,
                )
            except BaseException as exc:
                with lock:
                    errors.append(exc)
                return
            with lock:
                results.append(record_id)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(save_worker, range(workers)))

        assert errors == [], f"第 {round_index} 轮写入失败：{errors!r}"
        assert len(results) == workers
        assert len([item for item in results if item is not None]) == 1
        assert storage.count_records(db_path=db_path) == 1
        records = storage.list_records(db_path=db_path)
        assert records[0]["content_hash"] == content_hash
        assert _read_journal_mode(db_path) == "wal"


def test_sequential_uses_still_work_on_existing_wal_database(tmp_path: Path) -> None:
    """已存在的 WAL 数据库在反复读写时保持正常，且不会重复建表。"""

    db_path = tmp_path / "existing.db"
    storage.init_db(db_path=db_path)
    first = storage.save_record(
        "目标", "https://example.com/1", "hash-1", "标题一", "摘要一", db_path=db_path
    )
    second = storage.save_record(
        "目标", "https://example.com/2", "hash-2", "标题二", "摘要二", db_path=db_path
    )
    duplicate = storage.save_record(
        "目标", "https://example.com/1", "hash-1", "标题一", "摘要一", db_path=db_path
    )

    assert first is not None
    assert second is not None
    assert duplicate is None
    assert storage.count_records(db_path=db_path) == 2
    assert _read_journal_mode(db_path) == "wal"
