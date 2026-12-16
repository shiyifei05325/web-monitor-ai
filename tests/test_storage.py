"""core.storage 的离线单元测试。

覆盖：内容哈希稳定性、建表/索引/WAL 与幂等初始化、去重与重复保存返回 None、
列表排序与目标过滤、count_records、list_targets 分组统计、动态默认库路径、
并发写入唯一性，以及上下文管理器的 commit / rollback / close 行为。
所有数据库文件都位于 pytest 临时目录，不会写入项目的 data/ 目录。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core import storage
from core.storage import (
    compute_content_hash,
    count_records,
    init_db,
    is_seen,
    list_records,
    list_targets,
    save_record,
)

# ---------------------------------------------------------------------------
# fixtures 与辅助工具
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_default_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 config.DB_PATH 指向临时目录，防止测试误写仓库的 data/monitor.db。"""
    default_path = tmp_path / "default_monitor.db"
    monkeypatch.setattr(storage.config, "DB_PATH", default_path)
    return default_path


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """每个测试使用独立的临时数据库文件。"""
    return tmp_path / "monitor.db"


def _seed(db_path: Path, rows: list[tuple[str, str, str, str, str, str]]) -> list[int]:
    """按 (target, url, title, content, summary, created_at) 批量写入，返回自增 id 列表。"""
    ids: list[int] = []
    for target_name, url, title, content, summary, created_at in rows:
        record_id = save_record(
            target_name,
            url,
            compute_content_hash(title, content),
            title,
            summary,
            created_at=created_at,
            db_path=db_path,
        )
        assert record_id is not None, f"测试数据写入失败：{url}"
        ids.append(record_id)
    return ids


class _TrackedConnection:
    """包装真实 sqlite3.Connection，记录 commit / rollback / close 与执行过的 SQL。"""

    def __init__(self, real: sqlite3.Connection, timeout: Any) -> None:
        self.real = real
        self.timeout = timeout
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.statements: list[str] = []

    @property
    def row_factory(self) -> Any:
        """storage._connect 会在连接上设置 row_factory，这里转发给真实连接。"""
        return self.real.row_factory

    @row_factory.setter
    def row_factory(self, value: Any) -> None:
        self.real.row_factory = value

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        self.statements.append(sql)
        return self.real.execute(sql, *args, **kwargs)

    def commit(self) -> None:
        self.commits += 1
        self.real.commit()

    def rollback(self) -> None:
        self.rollbacks += 1
        self.real.rollback()

    def close(self) -> None:
        self.closed = True
        self.real.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


@pytest.fixture
def tracked_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> list[_TrackedConnection]:
    """拦截 storage 使用的 sqlite3.connect，按创建顺序记录包装后的连接。"""
    real_connect = sqlite3.connect
    created: list[_TrackedConnection] = []

    def fake_connect(database: Any, timeout: Any = None, **kwargs: Any) -> _TrackedConnection:
        real = real_connect(database, timeout=timeout, **kwargs)
        tracked = _TrackedConnection(real, timeout)
        created.append(tracked)
        return tracked

    monkeypatch.setattr(storage.sqlite3, "connect", fake_connect)
    return created


# ---------------------------------------------------------------------------
# 内容哈希
# ---------------------------------------------------------------------------


def test_compute_content_hash_algorithm_is_stable_and_whitespace_insensitive() -> None:
    """哈希算法固定为 sha256(normalize(title) + "\\n" + normalize(content))。"""
    title = "示例标题"
    content = "第一段内容。\n第二段内容。"
    expected = hashlib.sha256(f"{title}\n第一段内容。 第二段内容。".encode()).hexdigest()

    digest = compute_content_hash(title, content)

    assert digest == expected
    assert re.fullmatch(r"[0-9a-f]{64}", digest)

    # 连续空白（空格、换行、制表符、全角空格、不换行空格）统一为单个空格，哈希不变
    assert compute_content_hash("  示例标题  ", "\n 第一段内容。\n\n\t第二段内容。  ") == digest
    assert compute_content_hash("示例标题", "第一段内容。\u3000第二段内容。") == digest
    assert compute_content_hash("示例标题", "第一段内容。\xa0第二段内容。") == digest

    # 标题或正文变化都会改变哈希
    assert compute_content_hash(title, content + "更新") != digest
    assert compute_content_hash(title + "更新", content) != digest
    assert compute_content_hash("示例标题", "第一段内容。\n第三段内容。") != digest

    # 标题与正文交换、或空白归一化后的拼接边界不同，都不会碰撞
    assert compute_content_hash("a b", "c") != compute_content_hash("a", "b c")
    assert compute_content_hash("a", "b") != compute_content_hash("b", "a")

    # 空输入同样稳定：normalize 后为 "\\n"
    assert compute_content_hash("", "") == hashlib.sha256(b"\n").hexdigest()
    assert compute_content_hash(None, None) == hashlib.sha256(b"\n").hexdigest()  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 建表、索引与 WAL
# ---------------------------------------------------------------------------


def test_init_db_creates_schema_indexes_and_wal(tmp_path: Path) -> None:
    """init_db 自动建目录、幂等建表；表结构、唯一约束、索引与 WAL 均符合约定。"""
    nested = tmp_path / "nested" / "dir" / "monitor.db"
    assert not nested.exists()

    init_db(nested)  # 自动创建父目录与数据库
    init_db(nested)  # 幂等：重复调用不报错
    assert nested.exists()

    conn = sqlite3.connect(nested)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        columns = conn.execute("PRAGMA table_info(records)").fetchall()
        # table_info 列：(cid, name, type, notnull, dflt_value, pk)
        assert [(col[1], col[2], col[3], col[5]) for col in columns] == [
            ("id", "INTEGER", 0, 1),
            ("target_name", "TEXT", 1, 0),
            ("url", "TEXT", 1, 0),
            ("content_hash", "TEXT", 1, 0),
            ("title", "TEXT", 1, 0),
            ("summary", "TEXT", 1, 0),
            ("created_at", "TEXT", 1, 0),
        ]
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='records'"
        ).fetchone()[0]
        assert "AUTOINCREMENT" in table_sql
        assert re.search(r"UNIQUE\s*\(\s*url\s*,\s*content_hash\s*\)", table_sql) is not None

        # 普通索引：created_at 与 target_name
        indexes = {
            row[1]: row for row in conn.execute("PRAGMA index_list(records)").fetchall()
        }
        assert "idx_records_created_at" in indexes
        assert "idx_records_target_name" in indexes
        for index_name, column_name in [
            ("idx_records_created_at", "created_at"),
            ("idx_records_target_name", "target_name"),
        ]:
            info = conn.execute(f"PRAGMA index_info('{index_name}')").fetchall()
            assert [row[2] for row in info] == [column_name]

        # 唯一索引对应 (url, content_hash)
        unique_indexes = [
            row[1] for row in conn.execute("PRAGMA index_list(records)").fetchall() if row[2] == 1
        ]
        assert len(unique_indexes) == 1
        unique_columns = [
            row[2]
            for row in conn.execute(f"PRAGMA index_info('{unique_indexes[0]}')").fetchall()
        ]
        assert unique_columns == ["url", "content_hash"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 去重与写入
# ---------------------------------------------------------------------------


def test_is_seen_auto_initialises_and_save_record_deduplicates(db_path: Path) -> None:
    """公开函数自动建库；相同 (url, content_hash) 重复保存返回 None，不新增记录。"""
    assert not db_path.exists()
    content_hash = compute_content_hash("标题", "正文")

    # 未显式调用 init_db，is_seen 会自动建库
    assert is_seen("https://example.com/a", content_hash, db_path=db_path) is False
    assert db_path.exists()

    first_id = save_record(
        "目标A", "https://example.com/a", content_hash, "标题", "摘要内容", db_path=db_path
    )
    assert isinstance(first_id, int)
    assert first_id > 0
    assert is_seen("https://example.com/a", content_hash, db_path=db_path) is True
    assert is_seen("https://example.com/a", "0" * 64, db_path=db_path) is False
    assert is_seen("https://example.com/other", content_hash, db_path=db_path) is False

    # 相同 (url, content_hash) 重复保存：返回 None，记录数不增加
    duplicate_id = save_record(
        "目标A", "https://example.com/a", content_hash, "标题", "摘要内容", db_path=db_path
    )
    assert duplicate_id is None
    assert count_records(db_path=db_path) == 1

    # 相同内容哈希、不同 URL：各自独立入库
    second_id = save_record(
        "目标B", "https://example.com/b", content_hash, "标题", "摘要内容", db_path=db_path
    )
    assert second_id is not None
    assert second_id != first_id

    # 相同 URL、不同内容哈希（页面内容更新）：作为新记录入库
    updated_hash = compute_content_hash("标题", "更新后的正文")
    third_id = save_record(
        "目标A", "https://example.com/a", updated_hash, "标题", "新摘要", db_path=db_path
    )
    assert third_id is not None
    assert third_id not in {first_id, second_id}
    assert is_seen("https://example.com/a", updated_hash, db_path=db_path) is True
    assert is_seen("https://example.com/a", content_hash, db_path=db_path) is True
    assert count_records(db_path=db_path) == 3


def test_save_record_created_at_defaults_to_local_iso8601_and_accepts_explicit(
    db_path: Path,
) -> None:
    """created_at 缺省为带本地时区偏移、精确到秒的 ISO 8601；显式传入时原样保存。"""
    before = datetime.now().astimezone() - timedelta(seconds=2)
    first_id = save_record(
        "目标A",
        "https://example.com/a",
        compute_content_hash("t", "c1"),
        "t",
        "s",
        db_path=db_path,
    )
    after = datetime.now().astimezone() + timedelta(seconds=2)

    rows = list_records(db_path=db_path)
    assert rows[0]["id"] == first_id
    created_at = rows[0]["created_at"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", created_at)

    parsed = datetime.fromisoformat(created_at)
    assert parsed.tzinfo is not None
    assert before <= parsed <= after
    assert parsed.utcoffset() == datetime.now().astimezone().utcoffset()

    explicit = "2026-01-02T03:04:05+08:00"
    second_id = save_record(
        "目标A",
        "https://example.com/b",
        compute_content_hash("t", "c2"),
        "t",
        "s",
        created_at=explicit,
        db_path=db_path,
    )
    assert second_id is not None
    rows = list_records(target_name="目标A", db_path=db_path)
    assert rows[0]["id"] == second_id
    assert rows[0]["created_at"] == explicit


# ---------------------------------------------------------------------------
# 列表查询、计数与目标统计
# ---------------------------------------------------------------------------


def test_list_records_orders_filters_and_limits(db_path: Path) -> None:
    """list_records 按 id 倒序、支持 limit 与 target_name 过滤，字段完整。"""
    ids = _seed(
        db_path,
        [
            ("A", "https://example.com/a1", "标题A1", "正文A1", "摘要A1", "2026-01-01T10:00:00+08:00"),
            ("A", "https://example.com/a2", "标题A2", "正文A2", "摘要A2", "2026-01-01T10:01:00+08:00"),
            ("B", "https://example.com/b1", "标题B1", "正文B1", "摘要B1", "2026-01-01T10:02:00+08:00"),
            ("A", "https://example.com/a3", "标题A3", "正文A3", "摘要A3", "2026-01-01T10:03:00+08:00"),
        ],
    )

    all_rows = list_records(db_path=db_path)
    assert [row["id"] for row in all_rows] == sorted(ids, reverse=True)
    assert set(all_rows[0].keys()) == {
        "id",
        "target_name",
        "url",
        "content_hash",
        "title",
        "summary",
        "created_at",
    }
    assert len(all_rows[0]) == 7
    assert all_rows[0]["url"] == "https://example.com/a3"
    assert all_rows[0]["target_name"] == "A"
    assert all_rows[0]["title"] == "标题A3"
    assert all_rows[0]["summary"] == "摘要A3"
    assert all_rows[0]["created_at"] == "2026-01-01T10:03:00+08:00"
    assert all_rows[0]["content_hash"] == compute_content_hash("标题A3", "正文A3")
    assert all(isinstance(row["id"], int) for row in all_rows)

    # limit：取最新的前 N 条
    assert [row["id"] for row in list_records(limit=2, db_path=db_path)] == ids[::-1][:2]
    assert [row["id"] for row in list_records(limit=10, db_path=db_path)] == ids[::-1]

    # 按目标过滤，并保持 id 倒序
    a_rows = list_records(target_name="A", db_path=db_path)
    assert [row["id"] for row in a_rows] == [ids[3], ids[1], ids[0]]
    assert all(row["target_name"] == "A" for row in a_rows)
    assert [row["id"] for row in list_records(limit=1, target_name="B", db_path=db_path)] == [ids[2]]
    assert list_records(target_name="不存在的目标", db_path=db_path) == []

    # limit 边界
    assert list_records(limit=0, db_path=db_path) == []
    assert list_records(limit=-5, db_path=db_path) == []

    # db_path 同时支持 str 与 Path
    assert [row["id"] for row in list_records(limit=1, db_path=str(db_path))] == [ids[-1]]

    # count_records：全部 / 按目标 / 不存在目标
    assert count_records(db_path=db_path) == 4
    assert count_records(target_name="A", db_path=db_path) == 3
    assert count_records(target_name="B", db_path=db_path) == 1
    assert count_records(target_name="不存在的目标", db_path=db_path) == 0


def test_list_targets_groups_and_aggregates(db_path: Path) -> None:
    """list_targets 按目标分组：记录数正确、最近抓取时间取最大值、按名称升序。"""
    _seed(
        db_path,
        [
            ("A", "https://example.com/a1", "标题A1", "正文A1", "摘要A1", "2026-01-01T10:00:00+08:00"),
            ("B", "https://example.com/b1", "标题B1", "正文B1", "摘要B1", "2026-01-01T09:00:00+08:00"),
            ("A", "https://example.com/a2", "标题A2", "正文A2", "摘要A2", "2026-01-01T10:05:00+08:00"),
            ("B", "https://example.com/b2", "标题B2", "正文B2", "摘要B2", "2026-01-01T09:30:00+08:00"),
        ],
    )

    # 重复保存（唯一键冲突）不应重复计数或影响最近时间
    duplicate = save_record(
        "A",
        "https://example.com/a1",
        compute_content_hash("标题A1", "正文A1"),
        "标题A1",
        "摘要A1",
        created_at="2026-01-01T23:59:59+08:00",
        db_path=db_path,
    )
    assert duplicate is None

    targets = list_targets(db_path=db_path)

    assert [item["target_name"] for item in targets] == ["A", "B"]
    assert targets[0] == {
        "target_name": "A",
        "record_count": 2,
        "last_captured_at": "2026-01-01T10:05:00+08:00",
    }
    assert targets[1] == {
        "target_name": "B",
        "record_count": 2,
        "last_captured_at": "2026-01-01T09:30:00+08:00",
    }
    assert all(
        set(item.keys()) == {"target_name", "record_count", "last_captured_at"} for item in targets
    )
    assert all(isinstance(item["record_count"], int) for item in targets)


def test_empty_database_queries_auto_initialise(db_path: Path) -> None:
    """空库查询返回空结果，同时验证各公开函数会自动建库。"""
    assert not db_path.exists()
    assert list_records(db_path=db_path) == []
    assert db_path.exists()
    assert list_targets(db_path=db_path) == []
    assert count_records(db_path=db_path) == 0
    assert is_seen("https://example.com/none", "0" * 64, db_path=db_path) is False


# ---------------------------------------------------------------------------
# 默认数据库路径：动态读取 config.DB_PATH
# ---------------------------------------------------------------------------


def test_default_db_path_is_read_dynamically_from_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_default_db: Path,
) -> None:
    """未传 db_path 时每次调用动态读取 config.DB_PATH；切换后立即生效，不缓存旧路径。"""
    first = _isolated_default_db
    assert not first.exists()
    content_hash = compute_content_hash("t", "c")

    first_id = save_record("默认库目标", "https://example.com/default", content_hash, "t", "s")
    assert first_id is not None
    assert first.exists()
    assert [row["id"] for row in list_records()] == [first_id]
    assert count_records() == 1
    assert is_seen("https://example.com/default", content_hash) is True
    targets = list_targets()
    assert len(targets) == 1
    assert targets[0]["target_name"] == "默认库目标"
    assert targets[0]["record_count"] == 1
    assert targets[0]["last_captured_at"] == list_records()[0]["created_at"]

    # 切换 config.DB_PATH 到新文件：下一次调用立即使用新库
    second = tmp_path / "second.db"
    monkeypatch.setattr(storage.config, "DB_PATH", second)
    assert count_records() == 0
    assert second.exists()
    assert list_records() == []
    assert list_targets() == []
    assert is_seen("https://example.com/default", content_hash) is False

    # DB_PATH 也可以是字符串
    third = tmp_path / "third.db"
    monkeypatch.setattr(storage.config, "DB_PATH", str(third))
    init_db()
    assert third.exists()
    assert save_record("T", "https://example.com/x", "hash-x", "t", "s") is not None
    assert count_records() == 1


# ---------------------------------------------------------------------------
# 并发安全与上下文管理器
# ---------------------------------------------------------------------------


def test_concurrent_duplicate_save_only_one_record_succeeds(db_path: Path) -> None:
    """多线程同时保存同一 (url, content_hash)：只有一条成功，其余返回 None。"""
    init_db(db_path)
    content_hash = compute_content_hash("并发标题", "并发正文")
    worker_count = 4
    barrier = threading.Barrier(worker_count)

    def worker(index: int) -> int | None:
        barrier.wait(timeout=10)
        return save_record(
            "并发目标",
            "https://example.com/race",
            content_hash,
            "并发标题",
            f"摘要-{index}",
            db_path=db_path,
        )

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        results = list(executor.map(worker, range(worker_count)))

    saved_ids = [record_id for record_id in results if record_id is not None]
    assert len(saved_ids) == 1
    assert results.count(None) == worker_count - 1
    assert count_records(db_path=db_path) == 1
    rows = list_records(db_path=db_path)
    assert len(rows) == 1
    assert rows[0]["url"] == "https://example.com/race"
    assert rows[0]["content_hash"] == content_hash


def test_connection_context_commits_and_closes_on_success(
    db_path: Path, tracked_connections: list[_TrackedConnection]
) -> None:
    """成功路径：每次连接都 commit 并 close；连接参数为 timeout=30、WAL、busy_timeout。"""
    content_hash = compute_content_hash("标题", "正文")
    record_id = save_record(
        "目标A", "https://example.com/ctx", content_hash, "标题", "摘要", db_path=db_path
    )
    assert record_id is not None

    # 一次 save_record 使用两条连接：init_db 一条 + INSERT 一条
    assert len(tracked_connections) == 2
    assert all(conn.closed for conn in tracked_connections)
    assert all(conn.timeout == 30 for conn in tracked_connections)
    assert all(conn.commits == 1 for conn in tracked_connections)
    assert all(conn.rollbacks == 0 for conn in tracked_connections)

    init_statements = tracked_connections[0].statements
    assert any("PRAGMA journal_mode=WAL" in sql for sql in init_statements)
    assert any("PRAGMA busy_timeout=30000" in sql for sql in init_statements)
    assert any("CREATE TABLE IF NOT EXISTS records" in sql for sql in init_statements)

    # 数据已持久化：通过新的独立连接可以查回
    assert count_records(db_path=db_path) == 1
    assert is_seen("https://example.com/ctx", content_hash, db_path=db_path) is True


def test_connection_context_rolls_back_and_closes_on_error(
    db_path: Path, tracked_connections: list[_TrackedConnection]
) -> None:
    """异常路径：回滚事务并关闭连接，未提交的写入不会落库。"""
    init_db(db_path)
    tracked_connections.clear()

    with (
        pytest.raises(RuntimeError, match="boom"),
        storage._connect(db_path) as conn,
    ):
        conn.execute(
            "INSERT INTO records "
            "(target_name, url, content_hash, title, summary, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "目标A",
                "https://example.com/rollback",
                "hash-rollback",
                "标题",
                "摘要",
                "2026-01-01T00:00:00+08:00",
            ),
        )
        raise RuntimeError("boom")

    assert len(tracked_connections) == 1
    conn = tracked_connections[0]
    assert conn.closed is True
    assert conn.rollbacks == 1
    assert conn.commits == 0

    # 回滚生效：记录未落库
    assert count_records(db_path=db_path) == 0
    assert is_seen("https://example.com/rollback", "hash-rollback", db_path=db_path) is False
