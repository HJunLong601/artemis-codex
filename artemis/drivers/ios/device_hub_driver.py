"""Physical iOS control through Xcode Device Hub and CoreDevice, without WDA.

Device Hub exposes no device accessibility hierarchy or public touch API. This
driver matches a fresh device screenshot against the selected Device Hub window
before every pointer action, then posts a macOS pointer event through a small
bundled Swift bridge. A low-confidence match fails closed instead of clicking
an unrelated desktop location.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import sys
import tempfile
from typing import Literal

import cv2
import numpy as np

from artemis.config.paths import get_temp_dir
from artemis.drivers.base import (
    BaseDeviceDriver,
    KeyCode,
    ScreenData,
    SwipeDirection,
    UnsupportedOperationError,
)


class DeviceHubError(RuntimeError):
    """Device Hub could not safely observe or address the selected phone."""


def locate_screen(phone_png: bytes, window_png: bytes) -> tuple[float, float, float, float]:
    """Return the phone screen rectangle in window-image pixels.

    Match the central half of the live phone image at several Device Hub zoom
    levels. Keeping the bezel out of the template makes orientation and window
    resizing independent of hard-coded offsets.
    """
    phone = cv2.imdecode(np.frombuffer(phone_png, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    window = cv2.imdecode(np.frombuffer(window_png, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if phone is None or window is None:
        raise DeviceHubError("Device Hub calibration requires valid PNG screenshots")
    phone_h, phone_w = phone.shape
    window_h, window_w = window.shape
    if phone_h < 100 or phone_w < 100:
        raise DeviceHubError("iPhone screenshot is too small for calibration")

    # Normalize CPU cost across Retina and standard displays.
    downscale = min(1.0, 1100.0 / max(window_w, window_h))
    if downscale < 1.0:
        window = cv2.resize(window, None, fx=downscale, fy=downscale)
    search_h, search_w = window.shape
    crop_x, crop_y = phone_w // 4, phone_h // 4
    central = phone[crop_y : phone_h - crop_y, crop_x : phone_w - crop_x]
    if float(central.std()) < 8.0:
        raise DeviceHubError("iPhone screen lacks enough detail for safe Device Hub calibration")
    max_scale = min(search_w / phone_w, search_h / phone_h)
    best: tuple[float, float, float, float] | None = None
    best_score = -1.0
    best_factor = 0.0

    def try_factor(factor: float) -> None:
        nonlocal best, best_score, best_factor
        scale = max_scale * float(factor)
        template = cv2.resize(central, None, fx=scale, fy=scale)
        if (
            min(template.shape) < 24
            or template.shape[0] >= search_h
            or template.shape[1] >= search_w
        ):
            return
        scores = cv2.matchTemplate(window, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, point = cv2.minMaxLoc(scores)
        if score > best_score:
            best_score = score
            best_factor = factor
            best = (
                (point[0] - crop_x * scale) / downscale,
                (point[1] - crop_y * scale) / downscale,
                phone_w * scale / downscale,
                phone_h * scale / downscale,
            )

    for factor in np.linspace(0.45, 0.98, 28):
        try_factor(float(factor))
    for factor in np.linspace(max(0.4, best_factor - 0.025), min(1.0, best_factor + 0.025), 25):
        try_factor(float(factor))
    if best is None or best_score < 0.72:
        raise DeviceHubError(
            "Device Hub screen could not be matched to the selected iPhone "
            "(open View Screen, unlock the phone, and grant Screen Recording permission)"
        )
    x, y, width, height = best
    if x < -4 or y < -4 or x + width > window_w + 4 or y + height > window_h + 4:
        raise DeviceHubError("Device Hub calibration would target outside its window")
    return best


class IosDeviceHubDriver(BaseDeviceDriver):
    """Drive a visible physical iPhone through Xcode 27 Device Hub."""

    def __init__(
        self,
        device_id: str,
        *,
        device_name: str,
        width: int = 1179,
        height: int = 2556,
        settle_delay: float = 0.3,
    ) -> None:
        self._device_id = device_id
        self._device_name = device_name
        self._width = width
        self._height = height
        self._settle_delay = settle_delay
        self._bridge: Path | None = None
        self._recording_output_path: Path | None = None
        self._recording_process: asyncio.subprocess.Process | None = None

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def screen_size(self) -> tuple[int, int]:
        return (self._width, self._height)

    async def _command(
        self, *args: str, timeout: float = 30.0, environment: dict[str, str] | None = None
    ) -> str:
        """执行有截止时间的桥接命令；args 为原样参数，timeout 单位秒，environment 可覆盖子进程环境。

        成功返回标准输出；失败转成 DeviceHubError。超时或协程取消时先发
        SIGTERM，让桥接器释放鼠标，再等待最多三秒后强制回收；回收完成前
        不向调用者传播取消，保证桌面锁不会先于旧操作释放。
        """
        # 子进程只通过管道返回结果，不通过 shell 解析参数。
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
        )
        # 独立读取任务在调用协程被取消时继续排空输出，避免遗留活跃桥接器。
        communication = asyncio.create_task(process.communicate())
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout=timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:

            async def reap():
                """通知子进程退出并排空管道；宽限三秒后 kill，始终等待进程真正终止。"""
                if process.returncode is None:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(asyncio.shield(communication), timeout=3)
                except TimeoutError:
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    await communication

            # 连续取消不能中断回收，否则下个设备会和残留进程争用鼠标。
            cleanup = asyncio.create_task(reap())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise DeviceHubError(f"Command timed out: {Path(args[0]).name}") from exc
        if process.returncode != 0:
            # 限制错误长度，避免把完整工具输出带入任务状态。
            error = stderr.decode(errors="replace").strip()
            raise DeviceHubError(error[:600] or f"{Path(args[0]).name} failed")
        return stdout.decode(errors="replace").strip()

    @asynccontextmanager
    async def _desktop_operation(self):
        """跨设备/进程串行化同一用户桌面的前置、校准和手势，最多等锁 60 秒。

        使用内核 flock，不创建第二套设备任务状态；等待时可取消，异常和
        取消时关闭文件释放锁。锁文件保持原位，避免删除后产生不同 inode。
        只保护 Device Hub 操作，无法阻止用户手动切窗；桥接器仍须实时复核。
        """
        import fcntl

        # 编译不改变桌面状态，放到互斥区外，避免首次编译占用鼠标操作窗口。
        await self._ensure_bridge()
        # 所有手机与所有驱动实例使用同一路径，不能按 device_id 分锁。
        lock_path = get_temp_dir("device-hub-bridge") / "desktop.lock"
        with lock_path.open("a+b") as lock:
            # monotonic 时钟不会被系统校时影响；单位为秒。
            deadline = asyncio.get_running_loop().time() + 60
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise DeviceHubError(
                            "Device Hub desktop is busy; no pointer action was sent"
                        )
                    await asyncio.sleep(0.03)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    async def _ensure_bridge(self) -> Path:
        if self._bridge is not None and self._bridge.exists():
            return self._bridge
        source = Path(__file__).with_name("device_hub_bridge.swift")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
        directory = get_temp_dir("device-hub-bridge")
        binary = directory / f"artemis-device-hub-{digest}"
        if not binary.exists():
            if shutil.which("xcrun") is None:
                raise DeviceHubError("Device Hub requires full Xcode and xcrun")
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
                candidate = Path(temporary.name)
            try:
                build_environment = os.environ.copy()
                build_environment["SWIFT_MODULE_CACHE_PATH"] = str(
                    get_temp_dir("device-hub-swift-cache")
                )
                build_environment["CLANG_MODULE_CACHE_PATH"] = str(
                    get_temp_dir("device-hub-clang-cache")
                )
                await self._command(
                    "xcrun",
                    "swiftc",
                    str(source),
                    "-o",
                    str(candidate),
                    timeout=90.0,
                    environment=build_environment,
                )
                candidate.chmod(0o700)
                candidate.replace(binary)
            finally:
                candidate.unlink(missing_ok=True)
        self._bridge = binary
        return binary

    async def _window(self) -> dict[str, float | int]:
        """在已持有桌面锁时恢复并获取目标窗口；返回点坐标与编号，失败不继续校准。"""
        bridge = await self._ensure_bridge()
        raw = await self._command(str(bridge), "prepare", self._device_name)
        try:
            result = json.loads(raw)
            if not all(key in result for key in ("x", "y", "width", "height", "windowID")):
                raise ValueError("missing window geometry")
            return result
        except (ValueError, TypeError) as exc:
            raise DeviceHubError("Device Hub returned invalid window geometry") from exc

    async def _phone_screenshot(self) -> bytes:
        with tempfile.TemporaryDirectory(dir=get_temp_dir("device-hub-captures")) as directory:
            output = Path(directory) / "phone.png"
            await self._command(
                "xcrun",
                "devicectl",
                "device",
                "capture",
                "screenshot",
                "--device",
                self._device_id,
                "--destination",
                str(output),
                "--quiet",
                timeout=40.0,
            )
            screenshot = output.read_bytes()
        if not screenshot.startswith(b"\x89PNG\r\n\x1a\n"):
            raise DeviceHubError("CoreDevice did not return a PNG screenshot")
        self._width, self._height = struct.unpack(">II", screenshot[16:24])
        return screenshot

    async def _calibrate(self) -> tuple[dict[str, float | int], tuple[float, float, float, float]]:
        """锁内先恢复窗口，再取两张新截图校准；返回窗口点坐标和屏幕在截图内的像素矩形。

        恢复失败、截图失败或匹配不足会抛错，不发送输入。调用方持有桌面锁，
        手势桥接器还会核对窗口 ID 与位置，拒绝校准后用户切窗产生的旧坐标。
        """
        window = await self._window()
        phone = await self._phone_screenshot()
        with tempfile.TemporaryDirectory(dir=get_temp_dir("device-hub-captures")) as directory:
            output = Path(directory) / "window.png"
            await self._command(
                "screencapture",
                "-x",
                "-o",
                "-l",
                str(window["windowID"]),
                str(output),
                timeout=20.0,
            )
            window_png = output.read_bytes()
        image = cv2.imdecode(np.frombuffer(window_png, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise DeviceHubError("Screen Recording permission or Device Hub capture is unavailable")
        window["image_width"] = image.shape[1]
        window["image_height"] = image.shape[0]
        return window, locate_screen(phone, window_png)

    @staticmethod
    def _host_point(
        window: dict[str, float | int],
        rect: tuple[float, float, float, float],
        x: int,
        y: int,
        phone_width: int,
        phone_height: int,
    ) -> tuple[float, float]:
        if not (0 <= x < phone_width and 0 <= y < phone_height):
            raise ValueError("Touch coordinate lies outside the iPhone screen")
        rx, ry, rw, rh = rect
        return (
            float(window["x"])
            + (rx + x * rw / phone_width) * float(window["width"]) / float(window["image_width"]),
            float(window["y"])
            + (ry + y * rh / phone_height)
            * float(window["height"])
            / float(window["image_height"]),
        )

    async def connect(self) -> None:
        """在 macOS 上串行恢复所选投屏窗口并校准；不点击手机，失败保留原始异常。"""
        if sys.platform != "darwin":
            raise DeviceHubError("Device Hub is available only on macOS")
        async with self._desktop_operation():
            await self._calibrate()

    async def disconnect(self) -> None:
        if self._recording_process is not None:
            await self.stop_video_recording()

    async def get_screen_data(self, skip_settling: bool = False) -> ScreenData:
        if not skip_settling and self._settle_delay > 0:
            await asyncio.sleep(self._settle_delay)
        screenshot = await self._phone_screenshot()
        return ScreenData(
            screenshot_bytes=screenshot,
            screenshot_base64=base64.b64encode(screenshot).decode("ascii"),
            ui_hierarchy_xml=None,
            ui_elements=[],
            width=self._width,
            height=self._height,
            platform="ios",
        )

    async def tap(
        self, x: int, y: int, duration_ms: int = 100, times: int = 1, delay_ms: int = 100
    ) -> bool:
        """点击手机像素坐标 x/y；duration_ms、delay_ms 单位毫秒，times 为连续点击次数。

        同一组点击持有桌面锁；每次都先恢复并重新校准，失败或取消后停止后续点击。
        成功返回 True。窗口校验/设备错误上抛，锁在所有桥接子进程结束后释放。
        """
        async with self._desktop_operation():
            for index in range(max(1, times)):
                window, rect = await self._calibrate()
                host_x, host_y = self._host_point(window, rect, x, y, self._width, self._height)
                bridge = await self._ensure_bridge()
                await self._command(
                    str(bridge),
                    "tap",
                    self._device_name,
                    str(host_x),
                    str(host_y),
                    str(max(duration_ms, 0) / 1000),
                    str(window["windowID"]),
                    str(window["x"]),
                    str(window["y"]),
                    str(window["width"]),
                    str(window["height"]),
                )
                if index < times - 1:
                    await asyncio.sleep(max(delay_ms, 0) / 1000)
            return True

    async def long_press(self, x: int, y: int, duration_ms: int = 1000) -> bool:
        return await self.tap(x, y, duration_ms=duration_ms)

    async def swipe(
        self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int = 800
    ) -> bool:
        """按手机像素坐标执行拖动，duration_ms 为持续毫秒；恢复、校准和完整手势共用桌面锁。

        成功返回 True；切窗、遮挡、截图校准失败或取消时终止并回收桥接进程后释放锁。
        """
        async with self._desktop_operation():
            window, rect = await self._calibrate()
            start = self._host_point(window, rect, start_x, start_y, self._width, self._height)
            end = self._host_point(window, rect, end_x, end_y, self._width, self._height)
            bridge = await self._ensure_bridge()
            await self._command(
                str(bridge),
                "drag",
                self._device_name,
                str(start[0]),
                str(start[1]),
                str(end[0]),
                str(end[1]),
                str(max(duration_ms, 0) / 1000),
                str(window["windowID"]),
                str(window["x"]),
                str(window["y"]),
                str(window["width"]),
                str(window["height"]),
            )
            return True

    async def swipe_direction(
        self,
        direction: SwipeDirection | Literal["up", "down", "left", "right"],
        duration_ms: int = 800,
    ) -> bool:
        name = direction.value if isinstance(direction, SwipeDirection) else str(direction)
        x, y = self._width // 2, self._height // 2
        points = {
            "up": (x, int(self._height * 0.75), x, int(self._height * 0.25)),
            "down": (x, int(self._height * 0.25), x, int(self._height * 0.75)),
            "left": (int(self._width * 0.75), y, int(self._width * 0.25), y),
            "right": (int(self._width * 0.25), y, int(self._width * 0.75), y),
        }
        return await self.swipe(*points[name], duration_ms=duration_ms) if name in points else False

    async def input_text(self, text: str, clear_existing: bool = True) -> bool:
        del text, clear_existing
        raise UnsupportedOperationError(
            "Device Hub text input is not yet verified; choose Appium for text entry"
        )

    async def press_key(self, key: KeyCode | str | int) -> bool:
        name = key.value if isinstance(key, KeyCode) else str(key).lower()
        if name == KeyCode.HOME.value:
            return await self.swipe(
                self._width // 2,
                int(self._height * 0.96),
                self._width // 2,
                int(self._height * 0.4),
                duration_ms=400,
            )
        raise UnsupportedOperationError(f"Device Hub key '{name}' is not supported")

    async def launch_app(self, package_name: str) -> bool:
        await self._command(
            "xcrun",
            "devicectl",
            "device",
            "process",
            "launch",
            "--quiet",
            "--device",
            self._device_id,
            package_name,
            timeout=40.0,
        )
        return True

    async def stop_app(self, package_name: str) -> bool:
        del package_name
        raise UnsupportedOperationError("CoreDevice needs a PID to terminate an app")

    async def get_current_package(self) -> str | None:
        return None

    async def execute_shell(self, command: str, timeout_seconds: float = 15.0) -> str:
        del command, timeout_seconds
        raise UnsupportedOperationError("iOS does not provide an arbitrary device shell")

    async def start_video_recording(self, output_dir: Path | None = None) -> None:
        if self._recording_process is not None:
            return
        directory = output_dir or get_temp_dir("recordings")
        directory.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(
            char if char.isalnum() or char in "-_" else "_" for char in self._device_id
        )
        output = directory / f"ios-{safe_id}-device-hub.mp4"
        output.unlink(missing_ok=True)
        process = await asyncio.create_subprocess_exec(
            "xcrun",
            "devicectl",
            "device",
            "capture",
            "screen-record",
            "--device",
            self._device_id,
            "--destination",
            str(output),
            "--quiet",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=1.0)
        except TimeoutError:
            self._recording_process = process
            self._recording_output_path = output
            return
        stderr = await process.stderr.read() if process.stderr else b""
        raise DeviceHubError(stderr.decode(errors="replace")[:400] or "screen recording failed")

    async def stop_video_recording(self) -> str | None:
        process, output = self._recording_process, self._recording_output_path
        self._recording_process = None
        self._recording_output_path = None
        if process is None or output is None:
            return None
        if process.returncode is None:
            process.send_signal(signal.SIGINT)
            try:
                await asyncio.wait_for(process.wait(), timeout=15.0)
            except TimeoutError:
                process.kill()
                await process.wait()
        return str(output) if output.exists() and output.stat().st_size > 0 else None
