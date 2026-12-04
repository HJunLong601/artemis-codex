# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Centralized workspace, configuration, temporary files, and directory management."""

import os
from pathlib import Path
import sys

from artemis.config.constants import (
    DATA_ENGINE_DB_FILENAME,
    ENV_ANTIGRAVITY_APP_DIR,
    ENV_ARTEMIS_APP_DIR,
    ENV_ARTEMIS_TRACES_DIR,
    ENV_ARTEMIS_USE_USER_DIR,
    IMAGES_DIRNAME,
    IPC_PORT_FILENAME,
    LS_ADDRESS_FILENAME,
    PAUSE_FILENAME,
    REPLAY_DIRNAME,
    SERVER_INFO_FILENAME,
    TEST_DATA_DIRNAME,
    TEST_OUTPUTS_DIRNAME,
)
from artemis.platform import platform
from artemis.resources import get_bundled_config_path

# Project root directory (3 levels up from artemis/config/paths.py)
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
CONFIG_DIR = platform.paths.config_dir


def is_frozen_bundle() -> bool:
    """Check if running inside a PyInstaller / Nuitka standalone compiled binary."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def is_source_checkout() -> bool:
    """Return whether ``ROOT_DIR`` is an Artemis source checkout.

    Installed wheels also contain an ``artemis`` directory, so the repository
    metadata file is the important discriminator.  Runtime code must not treat
    a wheel's ``site-packages`` directory as writable application state.
    """
    return (ROOT_DIR / "pyproject.toml").is_file() and (ROOT_DIR / "artemis").is_dir()


def _use_user_app_dir() -> bool:
    """兼容旧调用方；所有安装和运行方式现在均使用用户数据目录。"""
    return True


def get_app_dir() -> Path:
    """返回当前用户唯一的 ~/.artemis，不随源码、wheel 或工作目录变化。"""
    from artemis.platform.migration import ensure_user_data

    root = platform.paths.resolve_app_dir()
    ensure_user_data(root, ROOT_DIR if is_source_checkout() else None)
    return root


def get_env_file() -> Path:
    """返回唯一可写凭据文件 ~/.artemis/.env，不读取工程内的私有配置。"""
    return get_app_dir() / ".env"


def get_default_traces_path() -> Path:
    """返回并创建 ~/.artemis/traces，所有任务和后台共用同一历史库。"""
    traces_dir = get_app_dir() / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    return traces_dir


def get_traces_dir() -> Path:
    """Alias for get_default_traces_path."""
    return get_default_traces_path()


def get_temp_dir(subfolder: str | None = None) -> Path:
    """Returns a unified temporary directory for ARTEMIS runtime operations (e.g., screenshots, recordings).

    Args:
        subfolder: Optional subfolder name under the temp directory.

    Returns:
        Path object pointing to the initialized temporary directory.
    """
    return platform.paths.temp_dir(subfolder)


def get_data_engine_db_path() -> Path:
    """Returns the unified SQLite database path for ARTEMIS DataEngine."""
    return get_default_traces_path() / DATA_ENGINE_DB_FILENAME


def get_ipc_port_file() -> Path:
    """返回唯一 IPC 端口文件，源码运行也不会在工程目录另写副本。"""
    return get_app_dir() / IPC_PORT_FILENAME


def get_ls_address_file() -> Path:
    """返回用户数据根目录中的语言服务地址文件。"""
    return get_app_dir() / LS_ADDRESS_FILENAME


def get_server_info_file() -> Path:
    """返回用户数据根目录中的后台进程信息文件。"""
    return get_app_dir() / SERVER_INFO_FILENAME


def get_config_path(filename: str, default_bundled_path: Path | None = None) -> Path:
    """读取唯一用户配置；filename 是单个文件名，禁止越出用户目录。

    已有用户配置时始终读取它；首次使用可读取只读发行模板，保存时写入用户目录。
    default_bundled_path 是无发行包资源时的只读模板；缺少模板抛出
    FileNotFoundError，不再从项目目录或操作系统历史目录读取可写配置。
    """
    if Path(filename).name != filename or filename in (".", ".."):
        raise ValueError("Configuration filename must not contain directories")
    target = get_app_dir() / filename
    if target.exists():
        return target
    template = get_bundled_config_path(filename)
    if template is None:
        template = default_bundled_path or (ROOT_DIR / "config" / filename)
    if not template.is_file():
        raise FileNotFoundError(f"No default template for ARTEMIS configuration: {filename}")
    return template


GLOBAL_APP_DIR = get_app_dir()
GLOBAL_JETSKI_DIR = GLOBAL_APP_DIR  # Backward-compatibility alias


def get_pause_file() -> Path:
    """Returns the central pause signal file path."""
    return get_app_dir() / PAUSE_FILENAME


def get_replay_dir() -> Path:
    """Returns the central step replay directory."""
    replay_dir = get_default_traces_path() / REPLAY_DIRNAME
    replay_dir.mkdir(parents=True, exist_ok=True)
    return replay_dir


def get_test_data_dir() -> Path:
    """Returns the test replay data directory."""
    d = get_replay_dir() / TEST_DATA_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_test_outputs_dir() -> Path:
    """Returns the test replay outputs directory."""
    d = get_replay_dir() / TEST_OUTPUTS_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_images_dir() -> Path:
    """Returns the traces images directory."""
    d = get_default_traces_path() / IMAGES_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


# Module-level convenience constants & backward-compatible aliases
WORKSPACE_ROOT = ROOT_DIR
TRACES_PATH = get_default_traces_path()
DB_PATH = get_data_engine_db_path()
PAUSE_FILE = get_pause_file()
REPLAY_BASE_DIR = get_replay_dir()
TEST_DATA_DIR = get_test_data_dir()
TEST_OUTPUTS_DIR = get_test_outputs_dir()
IMAGES_DIR = get_images_dir()
