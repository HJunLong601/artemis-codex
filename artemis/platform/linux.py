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

"""Linux Platform Implementation (XDG Base Directory Specification & POSIX Process Model)."""

import os
from pathlib import Path
import shutil
import signal
import tempfile
import time

from artemis.platform.user_paths import UserDataPaths
from artemis.platform.base import IPlatform, IPlatformPaths, IPlatformProcess, OSType


class LinuxPlatformPaths(UserDataPaths):
    """Linux 平台沿用统一的 ~/.artemis 数据目录规则。"""


class LinuxPlatformProcess(IPlatformProcess):
    """Linux process management using POSIX signals and process groups."""

    @property
    def path_separator(self) -> str:
        return ":"

    def terminate_process_tree(self, pid: int, timeout_seconds: float = 3.0) -> bool:
        try:
            import psutil

            parent = psutil.Process(pid)
            children = parent.children(recursive=True)
            for child in children:
                try:
                    child.send_signal(signal.SIGTERM)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass

            parent.send_signal(signal.SIGTERM)

            # Avoid calling wait_procs on direct children of the current process.
            # In POSIX, psutil.Process.wait() on a child of os.getpid() invokes
            # os.waitpid(), which reaps the zombie and prevents asyncio / uvloop
            # event loops from detecting that the child exited, causing proc.wait()
            # to hang indefinitely.
            current_pid = os.getpid()
            external_procs = [
                p
                for p in children + [parent]
                if p.pid != current_pid and getattr(p, "ppid", lambda: None)() != current_pid
            ]
            direct_children = [
                p for p in children + [parent] if getattr(p, "ppid", lambda: None)() == current_pid
            ]

            if external_procs:
                gone, alive = psutil.wait_procs(external_procs, timeout=timeout_seconds)
                for p in alive:
                    try:
                        p.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass

            deadline = time.time() + timeout_seconds
            for p in direct_children:
                while time.time() < deadline:
                    try:
                        if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                            break
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        break
                    time.sleep(0.05)
                else:
                    try:
                        p.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass

            return True
        except Exception:
            try:
                os.kill(pid, signal.SIGKILL)
                return True
            except OSError:
                return False

    def setup_utf8_io(self) -> None:
        pass


class LinuxPlatform(IPlatform):
    """Linux Platform Adapter."""

    def __init__(self):
        self._paths = LinuxPlatformPaths()
        self._process = LinuxPlatformProcess()

    @property
    def os_type(self) -> OSType:
        return OSType.LINUX

    @property
    def paths(self) -> IPlatformPaths:
        return self._paths

    @property
    def process(self) -> IPlatformProcess:
        return self._process

    def get_package_manager_name(self) -> str | None:
        for pm in ("apt-get", "dnf", "pacman", "zypper"):
            if shutil.which(pm):
                return pm
        return None

    def get_install_command(self, tool_name: str) -> str:
        pm = self.get_package_manager_name()
        pkg_map = {
            "adb": {"apt-get": "adb", "dnf": "android-tools", "pacman": "android-tools"},
            "ffmpeg": {"apt-get": "ffmpeg", "dnf": "ffmpeg", "pacman": "ffmpeg"},
            "scrcpy": {"apt-get": "scrcpy", "dnf": "scrcpy", "pacman": "scrcpy"},
        }
        pkg = pkg_map.get(tool_name, {}).get(pm, tool_name)
        if pm == "apt-get":
            return f"sudo apt-get install -y {pkg}"
        elif pm == "dnf":
            return f"sudo dnf install -y {pkg}"
        elif pm == "pacman":
            return f"sudo pacman -S --noconfirm {pkg}"
        return f"Install {tool_name} using your system package manager."
