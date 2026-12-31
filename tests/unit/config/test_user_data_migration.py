"""通过真实文件、SQLite/WAL 和旧路径链接验证统一用户目录迁移。"""

from contextlib import closing
import os
import logging
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys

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


@pytest.mark.parametrize("direct_first", [True, False])
def test_checkout_startup_ignores_pytest_databases_and_tool_caches(
    tmp_path, monkeypatch, direct_first
):
    """历史 scratch 既可能单独发现，也可能随源码发现。两种顺序都只处理运行文件。"""
    checkout, root = tmp_path / "checkout", tmp_path / ".artemis"
    (checkout / "artemis").mkdir(parents=True)
    (checkout / "pyproject.toml").touch()
    (checkout / "config").mkdir()
    (checkout / "config/artemis.jsonc").write_text("template")
    scratch = checkout / "scratch"
    test_db = scratch / "pytest-speed-full-1/test_verdict0/artemis.db"
    _database(test_db, "CREATE TABLE sessions(session_id TEXT)", [("test",)])
    (scratch / "keep.py").write_text("pass")
    (scratch / "mcp_stderr.log").write_text("old")
    (scratch / "mcp_launch_debug.log").write_text("launch")
    cache = checkout / ".cache"
    _database(cache / "visual_locations.sqlite3", "CREATE TABLE locations(id TEXT PRIMARY KEY)", [])
    (cache / "uv-install").mkdir()
    (cache / "uv-install/tool").write_text("keep")
    (root / "logs/mcp").mkdir(parents=True)
    (root / "logs/mcp/mcp_stderr.log").write_text("current")
    (root / "artemis.jsonc").write_text("custom")
    sources = [scratch, cache, checkout]
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        migration, "legacy_sources", lambda *_: sources if direct_first else sources[::-1]
    )
    migration.ensure_user_data(root, checkout)
    assert (root / "logs/mcp/mcp_launch_debug.log").read_text() == "launch"
    assert (root / "logs/mcp/mcp_stderr.log").read_text() == "current"
    assert (root / ".cache/visual_locations.sqlite3").is_file()
    assert (root / "artemis.jsonc").read_text() == "custom"
    assert not scratch.is_symlink() and not cache.is_symlink()
    assert test_db.exists() and not test_db.is_symlink()
    assert (scratch / "keep.py").read_text() == "pass"
    assert (cache / "uv-install/tool").read_text() == "keep"
    assert not list(root.rglob("artemis.db"))
    assert not list(root.rglob("keep.py"))
    assert not list(root.rglob("uv-install"))
    before = set((root / "backups").rglob("*"))
    assert before
    migration.ensure_user_data(root, checkout, retry=True)
    assert set((root / "backups").rglob("*")) == before


def test_repeated_failed_merge_does_not_back_up_until_repair(tmp_path, monkeypatch, caplog):
    """真实库不能安全合并时，保留双方数据，修复旧库后仍能重试。"""
    old, root = tmp_path / "legacy", tmp_path / ".artemis"
    db = old / "traces/data_engine.db"
    schema = "CREATE TABLE sessions(session_id TEXT PRIMARY KEY)"
    _database(root / "traces/data_engine.db", schema, [("current",)])
    _database(db, "CREATE TABLE sessions(session_id TEXT)", [("old",)])
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda *_: [old])
    for _ in range(3):
        migration.ensure_user_data(root, retry=True)
    assert "without primary key" in caplog.text
    assert not list((root / "backups").glob("*"))
    assert not old.is_symlink()
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT * FROM sessions").fetchall() == [("old",)]
        conn.execute("DROP TABLE sessions")
        conn.execute(schema)
        conn.execute("INSERT INTO sessions VALUES ('old')")
    migration.ensure_user_data(root, retry=True)
    assert len(list((root / "backups").glob("migration-*"))) == 1
    with closing(sqlite3.connect(root / "traces/data_engine.db")) as conn:
        assert sorted(conn.execute("SELECT * FROM sessions")) == [("current",), ("old",)]


def test_unavailable_link_support_does_not_merge_or_create_backups(tmp_path, monkeypatch):
    old, root = tmp_path / "legacy", tmp_path / ".artemis"
    old.mkdir()
    (old / "frame.png").write_bytes(b"frame")

    def denied(*args, **kwargs):
        raise PermissionError("link creation denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "symlink_to", denied)
        for _ in range(2):
            with pytest.raises(PermissionError):
                migrate_user_data([old], root)
        assert not list((root / "backups").glob("*"))
        assert not (root / "frame.png").exists()
        assert (old / "frame.png").read_bytes() == b"frame"
    assert migrate_user_data([old], root)["files"] == 1


def test_interrupted_archive_reuses_first_snapshot_and_can_finish(tmp_path, monkeypatch):
    """归档前遇到文件占用，重试不覆盖首次迁移前的数据，也不重复创建备份。"""
    old, root = tmp_path / "legacy", tmp_path / ".artemis"
    schema = "CREATE TABLE sessions(session_id TEXT PRIMARY KEY)"
    _database(old / "data_engine.db", schema, [("old",)])
    _database(root / "data_engine.db", schema, [("current",)])

    def locked(*args, **kwargs):
        raise PermissionError("file in use")

    with monkeypatch.context() as patch:
        patch.setattr(migration.shutil, "move", locked)
        for _ in range(3):
            with pytest.raises(PermissionError, match="file in use"):
                migrate_user_data([old], root)
            assert old.is_dir() and not old.is_symlink()
            assert len(list((root / "backups").iterdir())) == 1
            assert len(list((root / "backups").rglob("data_engine.db"))) == 1

    report = migrate_user_data([old], root)
    backup = Path(report["backup"])
    assert list((root / "backups").iterdir()) == [backup]
    saved = next((backup / "canonical").rglob("data_engine.db"))
    with closing(sqlite3.connect(saved)) as db:
        assert db.execute("SELECT * FROM sessions").fetchall() == [("current",)]
    with closing(sqlite3.connect(root / "data_engine.db")) as db:
        assert sorted(db.execute("SELECT * FROM sessions")) == [("current",), ("old",)]
    assert migrate_user_data([old], root)["files"] == 0
    assert list((root / "backups").iterdir()) == [backup]


def test_startup_reuses_snapshot_when_one_source_already_finished(tmp_path, monkeypatch):
    """第二个来源归档失败后，只重试第二个来源也应保留同一份原始快照。"""
    root, first, second = tmp_path / ".artemis", tmp_path / "first", tmp_path / "second"
    first.mkdir()
    (first / "image.jpg").write_bytes(b"image")
    schema = "CREATE TABLE sessions(session_id TEXT PRIMARY KEY)"
    _database(second / "data_engine.db", schema, [("old",)])
    _database(root / "data_engine.db", schema, [("current",)])
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda *_: [first, second])
    move = migration.shutil.move

    def lock_second(src, dst):
        if Path(src) == second:
            raise PermissionError("busy")
        return move(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(migration.shutil, "move", lock_second)
        migration.ensure_user_data(root)
        assert first.is_symlink() and not second.is_symlink()
        migration.ensure_user_data(root, retry=True)
        assert len(list((root / "backups").iterdir())) == 1
    migration.ensure_user_data(root, retry=True)
    assert second.is_symlink()
    (backup,) = (root / "backups").iterdir()
    assert backup.name.startswith("migration-")
    assert next((backup / "sources").rglob("image.jpg")).read_bytes() == b"image"
    with closing(sqlite3.connect(next((backup / "canonical").rglob("data_engine.db")))) as db:
        assert db.execute("SELECT * FROM sessions").fetchall() == [("current",)]


@pytest.mark.parametrize("name", ["scratch", ".cache"])
def test_explicit_traces_path_takes_precedence_over_directory_name(tmp_path, monkeypatch, name):
    old, root = tmp_path / name, tmp_path / ".artemis"
    _database(
        old / "data_engine.db", "CREATE TABLE sessions(session_id TEXT PRIMARY KEY)", [("a",)]
    )
    monkeypatch.setenv("ARTEMIS_TRACES_DIR", str(old))
    migrate_user_data([old], root)
    assert old.is_symlink() and old.resolve() == (root / "traces").resolve()
    assert (root / "traces/data_engine.db").is_file()


def test_config_template_initializes_only_once_without_backup(tmp_path):
    checkout, root = tmp_path / "checkout", tmp_path / ".artemis"
    (checkout / "artemis").mkdir(parents=True)
    (checkout / "pyproject.toml").touch()
    (checkout / "config").mkdir()
    template = checkout / "config/artemis.jsonc"
    template.write_text("template")
    assert migrate_user_data([checkout], root)["files"] == 1
    assert (root / "artemis.jsonc").read_text() == "template"
    (root / "artemis.jsonc").write_text("custom")
    assert migrate_user_data([checkout, template], root)["files"] == 0
    assert (root / "artemis.jsonc").read_text() == "custom"
    assert not template.is_symlink()
    assert not (root / "backups").exists()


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


def test_relative_traces_requires_artemis_history(tmp_path, monkeypatch):
    """同名项目目录即使有通用 SQLite 文件也不迁移，有 ARTEMIS 会话表后才映射到 traces。"""
    project = tmp_path / "project"
    old = project / "traces"
    root = tmp_path / ".artemis"
    database = old / "data_engine.db"
    _database(database, "CREATE TABLE sessions(id INTEGER PRIMARY KEY)", [])
    monkeypatch.chdir(project)
    monkeypatch.setenv("ARTEMIS_TRACES_DIR", "./traces")
    assert old not in migration.legacy_sources(tmp_path)
    assert not old.is_symlink()
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("DROP TABLE sessions")
        db.execute("CREATE TABLE sessions(session_id TEXT PRIMARY KEY, initial_goal TEXT)")
    assert old in migration.legacy_sources(tmp_path)
    migrate_user_data([old], root)
    assert old.resolve() == (root / "traces").resolve()


@pytest.mark.parametrize("client_dir", [".gemini/jetski", "custom-client"])
def test_shared_client_only_migrates_owned_files(tmp_path, monkeypatch, client_dir):
    """保留客户端配置、外部链接和未登记文件，ARTEMIS 的会话、截图和设置仍能从旧路径读取。"""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    old = tmp_path / client_dir
    root = tmp_path / ".artemis"
    database = old / "traces/data_engine.db"
    _database(
        database,
        "CREATE TABLE sessions(session_id TEXT PRIMARY KEY, initial_goal TEXT)",
        [("session-example", "test")],
    )
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE images(image_name TEXT PRIMARY KEY)")
        db.execute("INSERT INTO images VALUES ('screen-example')")
    for name in ("traces/session-example/step.txt", "traces/images/screen-example.jpg"):
        file = old / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"example")
    (old / "artemis.jsonc").write_text("{}")
    for name in ("mcp_config.json", ".env", "traces/unrelated.log", "traces/images/unrelated.jpg"):
        (old / name).write_text("client only")
    (old / "client-link").symlink_to(old / "mcp_config.json")
    migrate_user_data([old], root)
    assert old.is_dir() and not old.is_symlink()
    assert not (old / "traces").is_symlink()
    assert (old / "client-link").read_text() == "client only"
    for name in ("mcp_config.json", ".env", "traces/unrelated.log", "traces/images/unrelated.jpg"):
        assert (old / name).read_text() == "client only"
        assert not (root / name).exists()
    for name in (
        "artemis.jsonc",
        "traces/data_engine.db",
        "traces/session-example/step.txt",
        "traces/images/screen-example.jpg",
    ):
        assert (old / name).resolve() == (root / name).resolve()
    migrate_user_data([old], root)
    assert len(list((root / "backups").glob("migration-*"))) == 1


@pytest.mark.parametrize("single_file", [True, False])
def test_migration_waits_for_live_task_at_explicit_source(tmp_path, monkeypatch, single_file):
    """自定义库文件和单独 traces 目录中的任务存活时，手动迁移拒绝移动，结束后可重试。"""
    root = tmp_path / ".artemis"
    source = tmp_path / ("history.dat" if single_file else "old-traces")
    database = source if single_file else source / "data_engine.db"
    monkeypatch.setenv("DATA_ENGINE_DB_PATH" if single_file else "ARTEMIS_TRACES_DIR", str(source))
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(60)", "artemis"]
    ) as proc:
        try:
            _database(
                database,
                "CREATE TABLE sessions(session_id TEXT PRIMARY KEY, pid INTEGER, end_time REAL)",
                [("live-example", proc.pid, None)],
            )
            with pytest.raises(BlockingIOError, match="in use"):
                migrate_user_data([source], root)
            assert not source.is_symlink() and database.is_file()
            assert not (root / "traces/data_engine.db").exists()
        finally:
            proc.terminate()
    migrate_user_data([source], root)
    with closing(sqlite3.connect(root / "traces/data_engine.db")) as db:
        assert db.execute("SELECT session_id FROM sessions").fetchone() == ("live-example",)


def test_writer_starts_between_discovery_and_migration_lock(tmp_path, monkeypatch):
    """前置检查后刚启动的任务由锁内复核拦住，重试时原始文件仍可迁移。"""
    root, old = tmp_path / ".artemis", tmp_path / "legacy"
    old.mkdir()
    (old / "example.txt").write_text("example")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda *_: [old])
    writer_states = iter((False, True, False, False))
    monkeypatch.setattr(migration, "_has_live_writer", lambda _: next(writer_states))
    migration.ensure_user_data(root)
    assert not old.is_symlink() and not (root / "example.txt").exists()
    migration.ensure_user_data(root, retry=True)
    assert old.is_symlink() and (root / "example.txt").read_text() == "example"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 文件权限位由 umask 决定")
def test_private_database_permissions_survive_merge_and_backup(tmp_path):
    """普通 umask 下迁入和备份的 SQLite 均保留私密性，归档中的其他文件也有目录保护。"""
    old, root = tmp_path / "legacy", tmp_path / ".artemis"
    name = "cache-exploration.sqlite3"
    schema = "CREATE TABLE exploration_tasks(id TEXT PRIMARY KEY)"
    _database(old / name, schema, [("legacy",)])
    (old / name).chmod(0o600)
    previous_mask = os.umask(0o022)
    try:
        migrate_user_data([old], root)
        other = tmp_path / "other"
        _database(other / name, schema, [("other",)])
        report = migrate_user_data([other], root)
    finally:
        os.umask(previous_mask)
    backup = Path(report["backup"])
    assert stat.S_IMODE((root / name).stat().st_mode) == 0o600
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700
    saved = next((backup / "canonical").rglob(name))
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600


def test_previous_incorrect_root_links_only_warn_once(tmp_path, monkeypatch, caplog):
    """对已确认指向整根的旧链接只提示一次，保留迁移后产生的内容，正常 traces 链接保持静默。"""
    caplog.set_level(logging.WARNING, logger=migration.__name__)
    root = tmp_path / ".artemis"
    root.mkdir()
    (root / "mcp_config.json").write_text("updated after migration")
    client = tmp_path / ".gemini/jetski"
    client.parent.mkdir()
    client.symlink_to(root, target_is_directory=True)
    traces = tmp_path / "project/traces"
    traces.parent.mkdir()
    traces.symlink_to(root, target_is_directory=True)
    monkeypatch.chdir(traces.parent)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("ARTEMIS_TRACES_DIR", "./traces")
    # 本用例只检查两个曾被旧版本重定向的入口，隔离其他测试或安装留下的运行目录。
    monkeypatch.setattr(
        migration,
        "legacy_sources",
        lambda *_: [client, Path(os.environ["ARTEMIS_TRACES_DIR"]).absolute()],
    )
    migration.ensure_user_data(root)
    migration.ensure_user_data(root, retry=True)
    messages = [record.message for record in caplog.records if "migration backup" in record.message]
    assert len(messages) == 1 and str(client) in messages[0] and str(traces) in messages[0]
    assert client.resolve() == root and traces.resolve() == root
    assert (client / "mcp_config.json").read_text() == "updated after migration"
    caplog.clear()
    proper = tmp_path / "other-traces"
    (root / "traces").mkdir()
    proper.symlink_to(root / "traces", target_is_directory=True)
    monkeypatch.setenv("ARTEMIS_TRACES_DIR", str(proper))
    migration.ensure_user_data(root, retry=True)
    assert not caplog.records


@pytest.mark.skipif(os.name != "posix", reason="仅 POSIX 使用用户/组/其他用户权限位")
def test_startup_protects_only_the_owned_real_user_directory(tmp_path, monkeypatch):
    """旧真实用户根收紧到仅属主可访问；更严模式不被放宽，管理员配置的外部软链接保持原状。"""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(migration, "legacy_sources", lambda *_: [])
    root = tmp_path / ".artemis"
    root.mkdir()
    root.chmod(0o755)
    migration.ensure_user_data(root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    root.chmod(0o500)
    try:
        migration.ensure_user_data(root, retry=True)
        assert stat.S_IMODE(root.stat().st_mode) == 0o500
    finally:
        root.chmod(0o700)
    root.rmdir()
    other = tmp_path / "external"
    other.mkdir()
    other.chmod(0o755)
    root.symlink_to(other, target_is_directory=True)
    migration.ensure_user_data(root, retry=True)
    assert stat.S_IMODE(other.stat().st_mode) == 0o755


def test_shared_wal_defers_open_connection_and_recovers_after_crash(tmp_path, monkeypatch):
    """宿主独立任务库有活动 WAL 连接时保持原位，崩溃留下的已提交事务进入归档和合并库。"""
    root = tmp_path / ".artemis"
    client = tmp_path / ".gemini/jetski"
    old = client / "traces/data_engine.db"
    task_table = "CREATE TABLE sessions(session_id TEXT PRIMARY KEY, initial_goal TEXT)"
    _database(root / "traces/data_engine.db", task_table, [("current", "test")])
    _database(old, task_table, [])
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with closing(sqlite3.connect(old)) as keeper:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("INSERT INTO sessions VALUES ('first','test')")
        keeper.commit()
        with pytest.raises(BlockingIOError):
            migrate_user_data([client], root)
        assert not old.is_symlink()
    # 单独进程提交后直接退出，不让正常连接关闭顺手 checkpoint，以留下真实旧 WAL。
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import os, sqlite3, sys\n"
            "db = sqlite3.connect(sys.argv[1])\n"
            "db.execute(\"INSERT INTO sessions VALUES ('second','test')\")\n"
            "db.commit()\nos._exit(0)",
            str(old),
        ],
        check=True,
    )
    assert Path(str(old) + "-wal").stat().st_size > 0
    report = migrate_user_data([client], root)
    assert old.is_symlink() and not Path(str(old) + "-wal").exists()
    assert not Path(str(old) + "-shm").exists()
    with closing(sqlite3.connect(old)) as aliased, aliased:
        aliased.execute("INSERT INTO sessions VALUES ('after','test')")
    with closing(sqlite3.connect(root / "traces/data_engine.db")) as db:
        assert {r[0] for r in db.execute("SELECT session_id FROM sessions")} == {
            "after",
            "current",
            "first",
            "second",
        }
    archived = next((Path(report["backup"]) / "sources").rglob("data_engine.db"))
    with closing(sqlite3.connect(archived)) as db:
        assert {r[0] for r in db.execute("SELECT session_id FROM sessions")} == {"first", "second"}
