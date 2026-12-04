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

"""Unit tests for Platform Abstraction Layer (PAL)."""

import pytest

from artemis.platform import (
    DarwinPlatform,
    LinuxPlatform,
    OSType,
    WindowsPlatform,
    get_platform,
)


def test_platform_singleton():
    """Verify global platform singleton is initialized and conforms to protocol."""
    p = get_platform()
    assert p is not None
    assert p.os_type in (OSType.LINUX, OSType.MACOS, OSType.WINDOWS)
    assert p.paths.config_dir is not None
    assert p.paths.data_dir is not None
    assert p.paths.temp_dir() is not None
    assert p.process.path_separator in (":", ";")


@pytest.mark.parametrize("factory", [LinuxPlatform, DarwinPlatform, WindowsPlatform])
def test_platform_paths_share_one_user_directory(tmp_path, monkeypatch, factory):
    """所有平台忽略历史系统目录和启动方式，配置、缓存、日志都位于 ~/.artemis。"""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "old-xdg"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "old-appdata"))
    instance = factory()
    instance.paths._home = tmp_path / "home"
    root = tmp_path / "home" / ".artemis"
    assert instance.paths.data_dir == root
    assert instance.paths.config_dir == root
    assert instance.paths.cache_dir == root / ".cache"
    assert instance.paths.logs_dir == root / "logs"
    assert instance.paths.temp_dir("screenshots") == root / "tmp" / "screenshots"
    assert instance.paths.resolve_app_dir() == root
    with pytest.raises(ValueError):
        instance.paths.temp_dir("../../outside")
