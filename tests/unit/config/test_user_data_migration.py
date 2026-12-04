"""通过真实文件、SQLite/WAL 和旧路径链接验证统一用户目录迁移。"""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from artemis.platform.migration import _merge_database, migrate_user_data
from artemis.platform import migration


def _database(path, table, rows):
    """创建测试数据库；table 是明确的建表语句，rows 是待写入的测试记录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(table)
        name = table.split()[2].split("(", 1)[0]
        if rows:
            db.executemany(f"INSERT INTO {name} VALUES ({','.join('?' for _ in rows[0])})", rows)


def test_migration_preserves_tasks_files_config_and_old_paths(tmp_path):
    """不同任务合并，当前配置优先；旧绝对路径仍能读到统一目录中的文件。"""
    root, old = tmp_path / ".artemis", tmp_path / "old-data"
    schema = "CREATE TABLE sessions(session_id TEXT PRIMARY KEY, end_time REAL)"
    _database(root / "traces/data_engine.db", schema, [("current", 2)])
    _database(old / "traces/data_engine.db", schema, [("historical", 1)])
    (old / "traces/frame.png").write_bytes(b"image")
    (root / "artemis.jsonc").write_text("current")
    (old / "artemis.jsonc").write_text("old")
    report = migrate_user_data([old], root)
    assert old.is_symlink() and old.resolve() == root
    assert (old / "traces/frame.png").read_bytes() == b"image"
    assert (root / "artemis.jsonc").read_text() == "current"
    with closing(sqlite3.connect(root / "traces/data_engine.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert list(Path(report["backup"]).rglob("artemis.jsonc"))
    assert migrate_user_data([old], root)["files"] == 0


def test_checkout_migration_moves_only_runtime_data(tmp_path):
    """源码和版本化配置保持原位，运行文件迁入统一目录且旧入口变成链接。"""
    old, root = tmp_path / "checkout", tmp_path / ".artemis"
    (old / "artemis").mkdir(parents=True)
    (old / "config").mkdir()
    (old / "pyproject.toml").write_text("[project]")
    (old / "config/artemis.jsonc").write_text("template")
    (old / ".env").write_text("TEST_TOKEN=old\n")
    (old / "scratch").mkdir()
    (old / "scratch/mcp_stderr.log").write_text("diagnostics")
    migrate_user_data([old], root)
    assert not old.is_symlink()
    assert (old / "config/artemis.jsonc").read_text() == "template"
    assert (old / ".env").is_symlink()
    assert (root / "logs/mcp/mcp_stderr.log").read_text() == "diagnostics"


def test_metrics_deduplicate_snapshots_and_keep_independent_periods(tmp_path):
    """同起点的快照取最大计数，不同周期相加，重复迁移不会膨胀统计。"""
    schema = "CREATE TABLE cache_metrics(device_key TEXT,application TEXT,metric TEXT,count INTEGER,total_ms REAL,since REAL,PRIMARY KEY(device_key,application,metric))"
    root, first, second = [tmp_path / name for name in ("root.db", "first.db", "second.db")]
    _database(root, schema, [("device", "example.app", "lookup_batches", 3, 30, 200)])
    _database(first, schema, [("device", "example.app", "lookup_batches", 2, 20, 100)])
    _database(second, schema, [("device", "example.app", "lookup_batches", 5, 50, 100)])
    _merge_database(first, root)
    _merge_database(second, root)
    _merge_database(first, root)
    _merge_database(second, root)
    with closing(sqlite3.connect(root)) as db:
        assert db.execute("SELECT count,total_ms FROM cache_metrics").fetchone() == (8, 80)


def test_live_wal_rows_are_included(tmp_path):
    """SQLite 备份读取已提交 WAL，不遗漏尚未 checkpoint 的任务记录。"""
    old, root = tmp_path / "old.db", tmp_path / "new.db"
    with closing(sqlite3.connect(old)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sessions(session_id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO sessions VALUES ('wal-session')")
        db.commit()
        assert Path(str(old) + "-wal").exists()
        _merge_database(old, root)
    with closing(sqlite3.connect(root)) as db:
        assert db.execute("SELECT session_id FROM sessions").fetchone()[0] == "wal-session"


def test_invalid_database_keeps_source_and_destination(tmp_path):
    """来源损坏时上抛错误，现有目标和来源原文均保留。"""
    old, root = tmp_path / "old-data", tmp_path / ".artemis"
    _database(
        root / "traces/data_engine.db",
        "CREATE TABLE sessions(session_id TEXT PRIMARY KEY)",
        [("safe",)],
    )
    (old / "traces").mkdir(parents=True)
    (old / "traces/data_engine.db").write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        migrate_user_data([old], root)
    assert not old.is_symlink()
    with closing(sqlite3.connect(root / "traces/data_engine.db")) as db:
        assert db.execute("SELECT session_id FROM sessions").fetchone()[0] == "safe"


def test_credentials_keep_current_values_and_add_missing_keys(tmp_path):
    """迁移凭据不覆盖当前值，仅补齐缺失项；测试只用虚构键值。"""
    old, root = tmp_path / "old", tmp_path / ".artemis"
    old.mkdir()
    root.mkdir()
    (root / ".env").write_text("EXAMPLE_TOKEN=current\n")
    (old / ".env").write_text("EXAMPLE_TOKEN=old\nOTHER_EXAMPLE=value\n")
    migrate_user_data([old], root)
    from dotenv import dotenv_values

    assert dotenv_values(root / ".env") == {"EXAMPLE_TOKEN": "current", "OTHER_EXAMPLE": "value"}


def test_source_binding_deduplicates_same_directory_with_different_ids(tmp_path):
    """历史配置重建 UUID 后仍只保留一组源码绑定，避免自动选择因重复组失效。"""
    import json

    old, root = tmp_path / "old", tmp_path / ".artemis"
    old.mkdir()
    root.mkdir()
    group = {
        "id": "current",
        "package": "example.app",
        "name": "current",
        "project_dir": str(tmp_path / "project"),
        "additional_dirs": [],
    }
    (root / "app-projects.json").write_text(json.dumps({"groups": [group]}))
    (old / "app-projects.json").write_text(json.dumps({"groups": [{**group, "id": "old"}]}))
    migrate_user_data([old], root)
    assert json.loads((root / "app-projects.json").read_text())["groups"] == [group]


def test_startup_silently_migrates_and_skips_completed_sources(tmp_path, monkeypatch, capsys):
    """公共初始化入口自动检测历史目录，迁移成功后重复启动没有重复导入或标准输出。"""
    old, root = tmp_path / "old", tmp_path / ".artemis"
    old.mkdir()
    (old / ".env").write_text("EXAMPLE=value\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda home, checkout: [old])
    migration.ensure_user_data(root)
    assert old.is_symlink() and (root / ".env").exists()
    migration.ensure_user_data(root, retry=True)
    assert len(list((root / "backups").glob("migration-*"))) == 1
    assert capsys.readouterr().out == ""


def test_startup_defers_live_writer_then_retries_after_stop(tmp_path, monkeypatch):
    """旧任务仍存活时不移动文件，安全重启后重试可完成迁移。"""
    old, root = tmp_path / "old", tmp_path / ".artemis"
    old.mkdir()
    (old / ".env").write_text("EXAMPLE=value\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda home, checkout: [old])
    monkeypatch.setattr(migration, "_has_live_writer", lambda roots: True)
    migration.ensure_user_data(root)
    assert not old.is_symlink() and not root.exists()
    monkeypatch.setattr(migration, "_has_live_writer", lambda roots: False)
    migration.ensure_user_data(root, retry=True)
    assert old.is_symlink()


def test_startup_failure_keeps_data_and_reports_in_log(tmp_path, monkeypatch, caplog):
    """静默迁移遇到损坏数据库时保留来源，在日志说明失败且不退回旧目录。"""
    old, root = tmp_path / "old", tmp_path / ".artemis"
    (old / "traces").mkdir(parents=True)
    (old / "traces/data_engine.db").write_bytes(b"corrupt")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda home, checkout: [old])
    migration.ensure_user_data(root)
    assert not old.is_symlink()
    assert (old / "traces/data_engine.db").read_bytes() == b"corrupt"
    assert "original data retained" in caplog.text


def test_explicit_legacy_config_and_cache_names_are_migrated(tmp_path, monkeypatch):
    """旧环境变量可指向任意文件名，迁移后分别落到标准配置与缓存路径。"""
    root = tmp_path / ".artemis"
    config = tmp_path / "custom-models.jsonc"
    cache = tmp_path / "positions.dat"
    config.write_text('{"default": {"provider": "example"}}')
    _database(cache, "CREATE TABLE locations(key TEXT PRIMARY KEY)", [("old",)])
    monkeypatch.setenv("ARTEMIS_ARTEMIS_JSONC", str(config))
    monkeypatch.setenv("ARTEMIS_VISUAL_LOCATION_CACHE_PATH", str(cache))
    sources = migration.legacy_sources(tmp_path)
    assert config in sources and cache in sources
    migrate_user_data([config, cache], root)
    assert (root / "artemis.jsonc").read_text() == config.read_text()
    with closing(sqlite3.connect(root / ".cache/visual_locations.sqlite3")) as db:
        assert db.execute("SELECT key FROM locations").fetchone()[0] == "old"
