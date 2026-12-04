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

"""Windows Platform Implementation (KnownFolders/AppData, Win32 Process Tree & UTF-8 Injection)."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from artemis.platform.user_paths import UserDataPaths
from artemis.platform.base import IPlatform, IPlatformPaths, IPlatformProcess, OSType


class WindowsPlatformPaths(UserDataPaths):
    """Windows 平台沿用统一的 ~/.artemis 数据目录规则。"""


class WindowsPlatformProcess(IPlatformProcess):
    """Windows process management with tree termination and UTF-8 console streams."""

    @property
    def path_separator(self) -> str:
        return ";"

    def terminate_process_tree(self, pid: int, timeout_seconds: float = 3.0) -> bool:
        # 1. Try taskkill /F /T /PID on Windows (fastest and cleanest for process trees)
        try:
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=timeout_seconds,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            # taskkill missing, not runnable, or timed out; try psutil below.
            pass

        # 2. Fallback to psutil
        try:
            import psutil

            parent = psutil.Process(pid)
            children = parent.children(recursive=True)
            for child in children:
                try:
                    child.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            parent.kill()
            return True
        except Exception:
            return False

    def setup_utf8_io(self) -> None:
        """Configures Windows stdout/stderr to UTF-8 mode to prevent encoding crashes."""
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                # Stream is detached/closed or does not support reconfigure.
                pass
        if hasattr(sys.stderr, "reconfigure"):
            try:
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                # Stream is detached/closed or does not support reconfigure.
                pass
        os.environ["PYTHONUTF8"] = "1"


class WindowsPlatform(IPlatform):
    """Windows Platform Adapter."""

    def __init__(self):
        self._paths = WindowsPlatformPaths()
        self._process = WindowsPlatformProcess()

    @property
    def os_type(self) -> OSType:
        return OSType.WINDOWS

    @property
    def paths(self) -> IPlatformPaths:
        return self._paths

    @property
    def process(self) -> IPlatformProcess:
        return self._process

    def get_package_manager_name(self) -> str | None:
        for pm in ("winget", "choco", "scoop"):
            if shutil.which(pm):
                return pm
        return None

    def get_install_command(self, tool_name: str) -> str:
        pm = self.get_package_manager_name() or "winget"
        pkg_map = {
            "adb": {
                "winget": "winget install Google.PlatformTools",
                "choco": "choco install adb",
                "scoop": "scoop install adb",
            },
            "ffmpeg": {
                "winget": "winget install Gyan.FFmpeg",
                "choco": "choco install ffmpeg",
                "scoop": "scoop install ffmpeg",
            },
            "scrcpy": {
                "winget": "winget install Genymobile.scrcpy",
                "choco": "choco install scrcpy",
                "scoop": "scoop install scrcpy",
            },
        }
        if tool_name in pkg_map and pm in pkg_map[tool_name]:
            return pkg_map[tool_name][pm]
        return f"winget install {tool_name} (or download official installer)"
