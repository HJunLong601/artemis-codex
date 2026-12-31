"""将历史用户目录及显式指定的源码运行数据合并到唯一用户目录。

用法：python -m artemis.platform.migration --source <旧目录>。
须先停止任务和后台；本模块不会终止进程，也不扫描无关工程。
"""

import argparse
import logging
import os
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import stat
import sysconfig
import time
import tempfile
import threading
from uuid import uuid4

# 每个进程、用户目录与源码目录组合只检查一次，避免每次缓存查询都扫描历史目录。
_CHECKED: set[tuple[Path, Path | None]] = set()
# 全部调用都在初始化锁内；同一危险旧链接每进程只提醒一次，包括显式 retry。
_WARNED_ROOT_LINKS: set[Path] = set()
# 同进程线程必须等待初始化结束；跨进程由迁移数据库的独占事务串行。
_INITIALIZING = threading.RLock()
# 任务、缓存及探索库历来使用的后缀；自定义文件名按标准目标后缀识别。
_DATABASE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_MCP_LOGS = (
    "mcp_stderr.log",
    "mcp_stderr.log.old",
    "mcp_launch_debug.log",
    "mcp_launch_debug.log.old",
)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _runtime_entries(folder: Path, root: Path) -> list[tuple[Path, Path]]:
    """scratch 和 .cache 还存有测试库、用户脚本和工具链，只接管已知运行文件。"""
    if _is_link(folder):
        return []
    if folder.name == "scratch":
        target, names = root / "logs/mcp", _MCP_LOGS
    else:
        target, names = root / ".cache", ("visual_locations.sqlite3",)
    return [
        (folder / name, target / name)
        for name in names
        if (folder / name).is_file() and not _is_link(folder / name)
    ]


def _has_checkout_data(checkout: Path, root: Path) -> bool:
    """不要因为源码目录还留着脚本、工具缓存或模板就反复发起迁移。"""
    return any(
        (checkout / name).exists() and not _is_link(checkout / name)
        for name in (
            "traces",
            ".env",
            "app-projects.json",
            "cache-exploration.sqlite3",
            ".artemis_env",
        )
    ) or any(_runtime_entries(checkout / folder, root) for folder in ("scratch", ".cache"))


def _has_session_table(path: Path) -> bool:
    """用旧任务库的主键确认相对 traces 目录归属；无库、外部链接或无法核实时保留原地。"""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        if not Path(str(path) + "-wal").exists():
            # 没有待合并的 WAL，仅检查主文件头和表结构；不在未知工程产生 WAL/SHM。
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            columns = {row[1]: row[5] for row in db.execute("PRAGMA table_info(sessions)")}
            return bool(columns.get("session_id") and "initial_goal" in columns)
    except sqlite3.Error:
        return False


def legacy_sources(home: Path, checkout: Path | None = None) -> list[Path]:
    """列出已知旧目录及当前源码目录，不递归扫描用户主目录或无关项目。

    home 为当前用户主目录；checkout 为当前 ARTEMIS 源码根目录或 None。
    旧版本显式指定的目录仍会被识别为迁移来源，但不会继续作为新数据目录。
    """
    candidates = [
        home / "Library/Application Support/artemis",
        home / "Library/Caches/artemis",
        home / "Library/Logs/artemis",
        home / ".gemini/jetski",
        Path(os.getenv("XDG_CONFIG_HOME") or str(home / ".config")) / "artemis",
        Path(os.getenv("XDG_DATA_HOME") or str(home / ".local/share")) / "artemis",
        Path(os.getenv("XDG_CACHE_HOME") or str(home / ".cache")) / "artemis",
        Path(os.getenv("APPDATA") or str(home / "AppData/Roaming")) / "Artemis",
        Path(os.getenv("LOCALAPPDATA") or str(home / "AppData/Local")) / "Artemis",
        Path(tempfile.gettempdir()) / "artemis",
    ]
    for name in (
        "ARTEMIS_APP_DIR",
        "ANTIGRAVITY_APP_DIR",
        "ARTEMIS_TRACES_DIR",
        "ARTEMIS_VISUAL_LOCATION_CACHE_PATH",
        "ARTEMIS_ARTEMIS_JSONC",
        "DATA_ENGINE_DB_PATH",
    ):
        if value := os.getenv(name):
            # 旧 init 默认写 ./traces，调用者切换工程后，同名目录可能属于其他应用。
            path = Path(value).expanduser()
            if name == "ARTEMIS_TRACES_DIR" and not path.is_absolute():
                if not _has_session_table(path / "data_engine.db"):
                    continue
            candidates.insert(0, path)
    if os.getenv("ARTEMIS_CONFIG_DIR"):
        candidates[:0] = [
            Path(os.environ["ARTEMIS_CONFIG_DIR"]).expanduser() / name
            for name in ("artemis.jsonc", "llm-config.override.jsonc", "llm-config.json")
        ]
    # 早期安装包也曾把运行数据写入 site-packages；只识别 ARTEMIS 的已知产物。
    for package_root in (Path(__file__).resolve().parents[2], Path(sysconfig.get_path("purelib"))):
        for relative, sentinel in (
            ("scratch", "mcp_stderr.log"),
            ("traces", "data_engine.db"),
            (".cache", "visual_locations.sqlite3"),
        ):
            if (package_root / relative / sentinel).is_file() and not _is_link(
                package_root / relative / sentinel
            ):
                candidates.append(package_root / relative)
    if checkout is not None:
        candidates.append(checkout)
    return list(dict.fromkeys(path.absolute() for path in candidates))


def _has_live_writer(roots: list[Path]) -> bool:
    """检测旧后台或任务是否仍活着；权限不足按活跃处理，禁止边写边迁移。

    roots 仅包含已知 ARTEMIS 数据根目录；PID 限定为保存的 ARTEMIS
    启动命令，避免历史 PID 被其他程序复用后永久阻止迁移。
    """
    import psutil

    pids = set()
    for root in roots:
        info = root / ".artemis_server.json"
        if info.is_file():
            try:
                pids.add(int(json.loads(info.read_text())["pid"]))
            except (OSError, ValueError, KeyError, TypeError):
                pass
    # 来源可以是用户根、单独的 traces 目录或自定义文件名的任务库。
    databases = {
        path
        for source in roots
        for path in (
            (source,)
            if source.is_file()
            else (source / "data_engine.db", source / "traces/data_engine.db")
        )
    }
    for path in databases:
        if path.is_file():
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
                    if "pid" in columns:
                        pids.update(
                            row[0]
                            for row in db.execute(
                                "SELECT pid FROM sessions WHERE end_time IS NULL AND pid IS NOT NULL"
                            )
                        )
            except sqlite3.Error as error:
                if getattr(error, "sqlite_errorcode", 0) in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    return True
                # 无法读取的库由正式迁移报告损坏，不猜测它正在被使用。
                pass
    for pid in pids:
        if pid == os.getpid():
            continue
        try:
            process = psutil.Process(pid)
            command = " ".join(process.cmdline()).lower()
            if (
                process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE
                and any(
                    token in command
                    for token in ("artemis", "apps.admin_console.server", "mcp_server")
                )
            ):
                return True
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            return True
    return False


def ensure_user_data(root: Path, checkout: Path | None = None, *, retry: bool = False) -> None:
    """首次初始化时静默迁移已知历史目录，CLI、MCP 和后台共用此入口。

    root 必须为当前用户的 ~/.artemis；测试的虚拟根目录不触碰真实历史数据。
    retry 仅重新检查，不能越过活跃进程保护。迁移出错只记录原因并保留来源，
    下次启动重试；不改读旧根目录，不弹交互窗口，不终止用户任务。
    """
    with _INITIALIZING:
        if root.resolve() != (Path.home() / ".artemis").resolve():
            return
        key = (root.resolve(), checkout)
        if key in _CHECKED and not retry:
            return
        _CHECKED.add(key)
        if os.name == "posix" and root == Path.home() / ".artemis":
            # 旧版常按 umask 建成 0755。只收紧当前用户自己的真实根目录，保留更严格的原权限。
            try:
                info = root.lstat()
                if (
                    stat.S_ISDIR(info.st_mode)
                    and info.st_uid == os.getuid()
                    and info.st_mode & 0o077
                ):
                    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        opened = os.fstat(fd)
                        if os.path.samestat(info, opened):
                            os.fchmod(fd, stat.S_IMODE(opened.st_mode) & ~0o077)
                    finally:
                        os.close(fd)
            except FileNotFoundError:
                pass  # 未创建的目录由迁移或平台路径入口以 0700 建立。
            except OSError as error:
                logging.getLogger(__name__).warning(
                    "Cannot protect ARTEMIS user directory: %s", error
                )
                return
        # 旧版可能把宿主目录或项目 traces 错链到整个用户根。后来写入的文件无法按来源拆分。
        old_paths = [Path.home() / ".gemini/jetski"]
        if checkout:
            old_paths.append(checkout / "traces")
        if traces := os.getenv("ARTEMIS_TRACES_DIR"):
            old_paths.append(Path(traces).expanduser().absolute())
        incorrect_links = {
            old
            for old in old_paths
            if old not in _WARNED_ROOT_LINKS
            and old.is_symlink()
            and old.resolve() == root.resolve()
        }
        if incorrect_links:
            logging.getLogger(__name__).warning(
                "Legacy paths link to the entire ARTEMIS user directory (%s); compare the "
                "migration backup with current files before restoring them manually.",
                ", ".join(str(old) for old in sorted(incorrect_links)),
            )
            _WARNED_ROOT_LINKS.update(incorrect_links)
        sources = legacy_sources(Path.home(), checkout)
        pending = [
            path
            for path in sources
            if path.exists()
            and not _is_link(path)
            and not path.resolve().is_relative_to(root.resolve())
            and not root.resolve().is_relative_to(path.resolve())
        ]
        # 源码模板不是用户数据。只有实际运行产物存在，才需要迁移当前 checkout。
        if checkout is not None and checkout in pending and not _has_checkout_data(checkout, root):
            pending.remove(checkout)
        if not pending or _has_live_writer([root, *pending]):
            return
        try:
            report = migrate_user_data(pending, root, automatic=True)
            logging.getLogger(__name__).info(
                "ARTEMIS data migration completed: %s files", report["files"]
            )
        except (OSError, sqlite3.Error, ValueError) as error:
            logging.getLogger(__name__).warning(
                "ARTEMIS data migration deferred; original data retained: %s", error
            )


def _quote(name: str) -> str:
    """引用 SQLite 表名或列名；双引号转义避免文件中的标识符改变 SQL 结构。"""
    return '"' + name.replace('"', '""') + '"'


def _prepare_private_database(path: Path) -> None:
    """在 SQLite 写入首个字节前创建仅当前用户可读写的文件；已有库只收紧权限。"""
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            path.chmod(mode & 0o600)


def _finish_standalone_wal(path: Path) -> None:
    """归档独立库文件前合并 WAL；仍有连接持有副文件时延后，避免旧入口恢复过时的事务。"""
    wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")
    if not wal.exists() and not shm.exists():
        return
    # 只打开已存在的旧库。SQLite 自己负责截断 WAL 并在最后一个连接关闭时清理副文件。
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        busy = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    if busy or wal.exists() or shm.exists():
        raise BlockingIOError("ARTEMIS database is still in use")


def _shared_client_entries(source: Path, root: Path) -> list[tuple[Path, Path]]:
    """从共享客户端目录选出 ARTEMIS 的配置和任务资料；保留客户端目录及其余文件。"""
    names = [
        "artemis.jsonc",
        ".artemis_env",
        "app-projects.json",
        "cache-exploration.sqlite3",
        ".cache/visual_locations.sqlite3",
    ]
    # 通用 .env 也可能属于宿主，只识别 ARTEMIS 初始化程序生成的文件头。
    env = source / ".env"
    if env.is_file() and not env.is_symlink():
        with env.open("rb") as handle:
            if b"ARTEMIS Environment Configuration (Generated by 'artemis init')" in handle.read(
                1024
            ):
                names.append(".env")
    # traces 也可被宿主使用。只迁移任务库及库内登记的会话目录与旧截图。
    traces = source / "traces"
    database = traces / "data_engine.db"
    if not traces.is_symlink() and _has_session_table(database):
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for (session,) in db.execute("SELECT session_id FROM sessions"):
                if (
                    isinstance(session, str)
                    and session not in ("", ".", "..")
                    and Path(session).name == session
                ):
                    names.append(f"traces/{session}")
            if any(row[1] == "image_name" for row in db.execute("PRAGMA table_info(images)")):
                for (image,) in db.execute("SELECT image_name FROM images"):
                    if isinstance(image, str) and Path(image).name == image and image:
                        names.append(f"traces/images/{image}.jpg")
        # 最后重定向库，前面的文件即使迁移中断也能根据原库继续查找。
        names.append("traces/data_engine.db")
    return [
        (source / name, root / name)
        for name in names
        if (source / name).exists()
        and not (source / name).is_symlink()
        and (source / name).resolve().is_relative_to(source.resolve())
    ]


def _table_keys(table: str, info: list) -> list[str]:
    keys = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
    if not keys:
        raise ValueError(f"Cannot safely merge table without primary key: {table}")
    return keys


def _preflight_database(source: Path, target: Path) -> None:
    """在写入备份和同目录其他文件前识别损坏的库和不能按主键合并的表。"""
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        tables = old.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if not target.exists():
            return
        with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)) as new:
            if not new.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                return  # 空库仍允许通过 SQLite backup 完整复制。
        for (table,) in tables:
            if not table.startswith(("sqlite_", "migration_")):
                _table_keys(table, old.execute(f"PRAGMA table_info({_quote(table)})").fetchall())


def _merge_database(source: Path, target: Path) -> None:
    """按主键合并数据库并事务提交；source 只读，target 可新增列和表。

    相同主键保留较新记录，累计值不重复相加；无主键的表拒绝迁移。
    SQLite 备份 API 处理 WAL 中尚未合入主文件的数据，失败时回滚本库。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    _prepare_private_database(target)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        with closing(sqlite3.connect(target)) as new:
            if not new.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                old.backup(new)
                return
            old.row_factory = sqlite3.Row
            new.row_factory = sqlite3.Row
            with new:
                new.execute("BEGIN IMMEDIATE")
                tables = old.execute(
                    "SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                for table, ddl in tables:
                    if table.startswith("migration_"):
                        continue
                    if not new.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone():
                        new.execute(ddl)
                    info = old.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
                    keys = _table_keys(table, info)
                    present = {row[1] for row in new.execute(f"PRAGMA table_info({_quote(table)})")}
                    for column in info:
                        if column[1] not in present:
                            declaration = column[2] or "BLOB"
                            if column[4] is not None:
                                declaration += " DEFAULT " + str(column[4])
                            new.execute(
                                f"ALTER TABLE {_quote(table)} ADD COLUMN {_quote(column[1])} {declaration}"
                            )
                    for row in old.execute(f"SELECT * FROM {_quote(table)}"):
                        incoming = dict(row)
                        where = " AND ".join(f"{_quote(key)} IS ?" for key in keys)
                        current = new.execute(
                            f"SELECT * FROM {_quote(table)} WHERE {where}",
                            [incoming[key] for key in keys],
                        ).fetchone()
                        if table == "cache_metrics":
                            _merge_metric(new, incoming, dict(current) if current else None)
                            continue
                        if current:
                            current = dict(current)
                            if "AUTOINCREMENT" in ddl.upper() and incoming != current:
                                # 自增编号并非跨库业务身份，按其余字段去重后重新分配编号。
                                values = {
                                    key: value for key, value in incoming.items() if key not in keys
                                }
                                equal = " AND ".join(f"{_quote(key)} IS ?" for key in values)
                                if new.execute(
                                    f"SELECT 1 FROM {_quote(table)} WHERE {equal}",
                                    list(values.values()),
                                ).fetchone():
                                    continue
                                incoming = values
                            else:
                                stamp = next(
                                    (
                                        key
                                        for key in (
                                            "updated_at",
                                            "last_seen",
                                            "last_used",
                                            "end_time",
                                            "timestamp",
                                            "created_at",
                                        )
                                        if key in incoming
                                    ),
                                    None,
                                )
                                newer = stamp and (incoming[stamp] or 0) > (current.get(stamp) or 0)
                                incoming = {
                                    key: value
                                    if newer or current.get(key) is None
                                    else current[key]
                                    for key, value in incoming.items()
                                }
                                for key in (
                                    "hits",
                                    "recency",
                                    "epoch",
                                    "count",
                                    "occurrences",
                                    "failures",
                                ):
                                    if key in incoming:
                                        incoming[key] = max(row[key] or 0, current.get(key) or 0)
                                assignments = ",".join(f"{_quote(key)}=?" for key in incoming)
                                new.execute(
                                    f"UPDATE {_quote(table)} SET {assignments} WHERE {where}",
                                    [*incoming.values(), *[incoming[key] for key in keys]],
                                )
                                continue
                        names = ",".join(map(_quote, incoming))
                        placeholders = ",".join("?" for _ in incoming)
                        new.execute(
                            f"INSERT INTO {_quote(table)} ({names}) VALUES ({placeholders})",
                            list(incoming.values()),
                        )
                if new.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError(f"Merged database failed integrity check: {target.name}")


def _merge_metric(db: sqlite3.Connection, incoming: dict, current: dict | None) -> None:
    """按指标起始时间识别历史快照；相同来源取最大值，不同来源相加。

    内部来源表使重复迁移保持幂等，正常运行新增的计数会作为当前增量保留。
    db 为迁移事务连接；incoming/current 是同一设备、App、指标的记录。
    """
    db.execute("""CREATE TABLE IF NOT EXISTS migration_metric_origins(
        device_key TEXT, application TEXT, metric TEXT, since REAL,
        count INTEGER, total_ms REAL,
        PRIMARY KEY(device_key,application,metric,since))""")
    identity = [incoming[key] for key in ("device_key", "application", "metric")]
    known = db.execute(
        "SELECT COALESCE(SUM(count),0),COALESCE(SUM(total_ms),0) FROM migration_metric_origins WHERE device_key=? AND application=? AND metric=?",
        identity,
    ).fetchone()
    if current and current["count"] > known[0]:
        # 初次记录当前库，或保留上次迁移后产生的新统计，不覆盖线上增量。
        db.execute(
            """INSERT INTO migration_metric_origins VALUES (?,?,?,?,?,?)
            ON CONFLICT(device_key,application,metric,since) DO UPDATE SET
            count=count+excluded.count,total_ms=total_ms+excluded.total_ms""",
            [
                *identity,
                current["since"],
                current["count"] - known[0],
                max(0, current["total_ms"] - known[1]),
            ],
        )
    db.execute(
        """INSERT INTO migration_metric_origins VALUES (?,?,?,?,?,?)
        ON CONFLICT(device_key,application,metric,since) DO UPDATE SET
        count=MAX(count,excluded.count),total_ms=MAX(total_ms,excluded.total_ms)""",
        [*identity, incoming["since"], incoming["count"], incoming["total_ms"]],
    )
    count, total, since = db.execute(
        "SELECT SUM(count),SUM(total_ms),MIN(since) FROM migration_metric_origins WHERE device_key=? AND application=? AND metric=?",
        identity,
    ).fetchone()
    db.execute(
        """INSERT INTO cache_metrics VALUES (?,?,?,?,?,?)
        ON CONFLICT(device_key,application,metric) DO UPDATE SET
        count=excluded.count,total_ms=excluded.total_ms,since=excluded.since""",
        [*identity, count, total, since],
    )


def _merge_file(source: Path, target: Path, backup: Path) -> None:
    """合并单个运行文件；备份被改写目标，冲突原文随旧目录归档保留。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    is_db = source.suffix in _DATABASE_SUFFIXES or target.suffix in _DATABASE_SUFFIXES
    if target.exists() and target.is_file():
        saved = backup / hashlib.sha256(str(target).encode()).hexdigest() / target.name
        if not saved.exists():
            saved.parent.mkdir(parents=True, exist_ok=True)
            # 重试只复用已完整落盘的原始快照，不把中断的复制当作有效备份。
            temporary = saved.with_name(".snapshot-" + uuid4().hex[:8])
            try:
                if is_db:
                    _prepare_private_database(temporary)
                    with (
                        closing(sqlite3.connect(target)) as db,
                        closing(sqlite3.connect(temporary)) as copy,
                    ):
                        db.backup(copy)
                else:
                    shutil.copy2(target, temporary)
                temporary.replace(saved)
            finally:
                temporary.unlink(missing_ok=True)
    if is_db:
        _merge_database(source, target)
    elif not target.exists():
        # 先写同目录临时文件，复制中断不会留下被下次迁移误认为完整的目标。
        temporary = target.with_name(target.name + ".migration-" + uuid4().hex[:8])
        try:
            shutil.copy2(source, temporary)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    elif source.name == "app-projects.json":
        old = json.loads(source.read_text())
        current = json.loads(target.read_text())

        # 同一包名和源码目录即为同一组；旧版本重新生成 UUID 时也不能重复绑定。
        def identity(group):
            """按源码位置识别绑定，展示名称和 UUID 不参与去重。"""
            return (
                group["package"],
                str(Path(group["project_dir"]).expanduser().resolve()),
                tuple(
                    sorted(
                        str(Path(path).expanduser().resolve())
                        for path in group.get("additional_dirs", [])
                    )
                ),
            )

        known = {identity(group) for group in current.get("groups", [])}
        ids = {group["id"] for group in current.get("groups", [])}
        for group in old.get("groups", []):
            key = identity(group)
            if key not in known and group["id"] not in ids:
                current.setdefault("groups", []).append(group)
                known.add(key)
                ids.add(group["id"])
        current["app_names"] = {**old.get("app_names", {}), **current.get("app_names", {})}
        temporary = target.with_name(target.name + ".migration-" + uuid4().hex[:8])
        try:
            temporary.write_text(
                json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    elif source.name == ".env":
        from dotenv import dotenv_values, set_key

        current = dotenv_values(target)
        for key, value in dotenv_values(source).items():
            if key not in current and value is not None:
                set_key(target, key, value)


def migrate_user_data(sources: list[Path], root: Path, *, automatic: bool = False) -> dict:
    """合并 sources 中的旧运行数据到 root；锁内仍有任务写入时抛出 BlockingIOError。

    源码目录只迁移运行产物，不移动源码和版本化模板。成功后旧运行目录
    改为链接，原文件归档在 root/backups 下；失败不删除来源，重复执行跳过
    已指向目标的链接。跨平台无链接权限时保留原目录并抛错，不能假报成功。
    automatic 表示启动时自动发现的来源。已经迁完的入口会从下次发现结果中消失。
    """
    root = root.expanduser().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    completed = (
        root / "backups" / ("migration-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
    )
    report = {"root": str(root), "backup": str(completed), "sources": [], "files": 0}
    # SQLite 的独占事务提供跨平台进程锁；另一个迁移进程不得同时改目录。
    with closing(sqlite3.connect(root / ".migration.sqlite3", timeout=300)) as lock:
        lock.execute("CREATE TABLE IF NOT EXISTS lock(id INTEGER PRIMARY KEY)")
        lock.commit()
        lock.execute("BEGIN EXCLUSIVE")
        # 启动检查与获得锁之间可能已有任务开始；手动迁移也必须经过同一检查。
        sources = [source.expanduser().absolute() for source in sources]
        if _has_live_writer([root, *sources]):
            raise BlockingIOError("ARTEMIS data is in use")
        # 启动重试时来源可能变少，不能用当前清单标识这批工作。手动批次按来源隔离。
        batch = "startup"
        if not automatic:
            paths = "\0".join(sorted({os.path.normcase(path) for path in sources}))
            batch = hashlib.sha256(os.fsencode(paths)).hexdigest()[:16]
        backup = completed.parent / ("pending-" + batch)
        if _is_link(backup):
            raise ValueError("Unexpected link in migration staging path")
        for source in sources:
            if not source.exists() or source.resolve() == root or _is_link(source):
                continue
            if source.resolve().is_relative_to(root):
                continue
            if root.is_relative_to(source):
                raise ValueError("Migration source and destination must not contain each other")
            checkout = (source / "pyproject.toml").is_file() and (source / "artemis").is_dir()
            if source.resolve() == (Path.home() / ".gemini/jetski").resolve() or (
                not checkout and (source / "mcp_config.json").is_file()
            ):
                entries = _shared_client_entries(source, root)
            elif checkout:
                entries = [
                    (source / name, root / name)
                    for name in (
                        ".env",
                        "traces",
                        "app-projects.json",
                        "cache-exploration.sqlite3",
                        ".artemis_env",
                        ".artemis_ipc_port",
                        ".artemis_server.json",
                        ".pause",
                    )
                ]
                for folder in ("scratch", ".cache"):
                    entries.extend(_runtime_entries(source / folder, root))
                # 版本化模板只复制初始用户配置，不移动或替换源码文件。
                entries.extend(
                    (source / "config" / name, root / name)
                    for name in (
                        "artemis.jsonc",
                        "llm-config.jsonc",
                        "llm-config.override.jsonc",
                        "llm-config.json",
                    )
                )
            elif source.is_file():
                explicit = {
                    name: Path(value).expanduser().absolute()
                    for name in (
                        "ARTEMIS_VISUAL_LOCATION_CACHE_PATH",
                        "ARTEMIS_ARTEMIS_JSONC",
                        "DATA_ENGINE_DB_PATH",
                    )
                    if (value := os.getenv(name))
                }
                if source == explicit.get("ARTEMIS_VISUAL_LOCATION_CACHE_PATH"):
                    target = root / ".cache/visual_locations.sqlite3"
                elif source == explicit.get("ARTEMIS_ARTEMIS_JSONC"):
                    target = root / "artemis.jsonc"
                elif source == explicit.get("DATA_ENGINE_DB_PATH"):
                    target = root / "traces/data_engine.db"
                elif source.suffix in _DATABASE_SUFFIXES:
                    target = root / (
                        ".cache/visual_locations.sqlite3"
                        if "visual" in source.name
                        else "traces/data_engine.db"
                    )
                else:
                    target = root / source.name
                entries = [(source, target)]
            elif (value := os.getenv("ARTEMIS_TRACES_DIR")) and source == Path(
                value
            ).expanduser().absolute():
                entries = [(source, root / "traces")]
            elif source.name in ("scratch", ".cache"):
                entries = _runtime_entries(source, root)
            elif source.name == "traces" and (source / "data_engine.db").is_file():
                entries = [(source, root / "traces")]
            elif source == Path(tempfile.gettempdir()).resolve() / "artemis":
                entries = [(source, root / "tmp")]
            elif source.parent.name in ("Caches", "Logs"):
                entries = [
                    (source, root / (".cache" if source.parent.name == "Caches" else "logs"))
                ]
            else:
                entries = [(source, root)]
            # 整目录归档会一起保留副文件；共享目录拆出的独立库要先确认副文件已由 SQLite 收妥。
            standalone_databases = {
                old
                for old, new in entries
                if old.is_file()
                and not _is_link(old)
                and (old.suffix in _DATABASE_SUFFIXES or new.suffix in _DATABASE_SUFFIXES)
            }
            for old in standalone_databases:
                _finish_standalone_wal(old)
            for old, new in entries:
                if not old.exists() or _is_link(old) or old.resolve().is_relative_to(root):
                    continue
                # 源码模板只用于首次初始化。重复发现时不备份已存在的用户配置。
                if (
                    old.parent.name == "config"
                    and (old.parent.parent / "pyproject.toml").is_file()
                    and (old.parent.parent / "artemis").is_dir()
                ):
                    if not new.exists():
                        _merge_file(old, new, backup / "canonical")
                        report["files"] += 1
                    continue
                archived = (
                    backup
                    / "sources"
                    / hashlib.sha256(str(old).encode()).hexdigest()[:12]
                    / old.name
                )
                if archived.exists() or _is_link(archived):
                    # 跨卷移动中断时两边都可能有独有内容，不能覆盖或嵌套复制。
                    raise FileExistsError(f"Inspect interrupted migration archive: {archived}")
                # 查询和命令行启动会反复重试。链接权限、数据库结构都要先检查。
                new.parent.mkdir(parents=True, exist_ok=True)
                probe = old.with_name(old.name + ".migration-link-" + uuid4().hex[:8])
                probe.symlink_to(new, target_is_directory=old.is_dir())
                probe.unlink()
                files = old.rglob("*") if old.is_dir() else [old]
                pairs = []
                for file in files:
                    if not file.is_file() or _is_link(file) or file.name.endswith(("-wal", "-shm")):
                        continue
                    relative = file.relative_to(old) if old.is_dir() else Path()
                    if file.name in (
                        ".artemis_server.json",
                        ".artemis_ipc_port",
                        ".pause",
                        ".antigravity_ls_address",
                    ):
                        continue
                    target = new / relative if old.is_dir() else new
                    if file.suffix in _DATABASE_SUFFIXES or target.suffix in _DATABASE_SUFFIXES:
                        _preflight_database(file, target)
                    pairs.append((file, target))
                # 归档可包含凭据、截图、旧目录名；先保护父目录。
                backup.mkdir(mode=0o700, parents=True, exist_ok=True)
                for file, target in pairs:
                    _merge_file(file, target, backup / "canonical")
                    report["files"] += 1
                archived.parent.mkdir(parents=True, exist_ok=True)
                # 只读合并也会为 WAL 库重新创建空副文件；切换旧入口前须由 SQLite 再次收尾。
                if old in standalone_databases:
                    _finish_standalone_wal(old)
                shutil.move(str(old), str(archived))
                try:
                    old.symlink_to(new, target_is_directory=archived.is_dir())
                except OSError:
                    shutil.move(str(archived), str(old))
                    raise
            if entries:
                report["sources"].append(str(source))
        if backup.exists():
            (backup / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            backup.rename(completed)
        lock.commit()
    return report


def main() -> None:
    """命令行迁移入口；--source 可重复，只处理明确列出的历史目录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        action="append",
        required=True,
        help="旧用户目录或 ARTEMIS 源码目录，可重复",
    )
    args = parser.parse_args()
    from artemis.config.paths import get_app_dir

    print(json.dumps(migrate_user_data(args.source, get_app_dir()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
