"""验证 Device Hub 恢复/校准/输入契约及真实文件锁；不操作用户桌面或手机。"""

import asyncio
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from artemis.drivers.ios import device_hub_driver as hub

# Device Hub 本身只在 macOS 使用；Unix 文件锁契约可在 Linux CI 运行，Windows 不具备 fcntl。
pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Device Hub requires Unix desktop locking"
)


@pytest.fixture
def drivers(tmp_path, monkeypatch):
    """构造两个虚构手机驱动，共享临时桌面锁；仅替换编译边界，不改锁实现。"""
    # 所有测试锁和截图都留在 pytest 临时目录。
    monkeypatch.setattr(hub, "get_temp_dir", lambda *args: tmp_path)
    # 每个驱动持有不同设备身份，但桌面操作必须互斥。
    result = [
        hub.IosDeviceHubDriver(f"fixture-{index}", device_name=f"Fixture {index}")
        for index in range(2)
    ]
    for driver in result:
        driver._ensure_bridge = AsyncMock(return_value=tmp_path / "fixture-bridge")
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["tap", "swipe", "connect"])
async def test_restore_precedes_fresh_capture_and_pointer(drivers, tmp_path, monkeypatch, action):
    """各入口先准备窗口再取新截图；输入携带本次恢复后的编号及几何，连接只校准不输入。"""
    # 使用实际 _calibrate 和坐标转换，隔离原生 API 与设备截图边界。
    driver = drivers[0]
    events = []
    # 窗口元数据刻意与截图像素 2:1，覆盖 Retina 点坐标转换。
    window = {"x": 100, "y": 80, "width": 200, "height": 400, "windowID": 42}
    # 固定 PNG 仅满足图像解码；图像匹配算法由原有校准测试单独覆盖。
    ok, encoded = cv2.imencode(".png", np.full((800, 400), 70, dtype=np.uint8))
    assert ok

    async def command(*args, **kwargs):
        """模拟 prepare 和截图工具输出；捕获最终输入参数，禁止把 window 只读查询当作恢复。"""
        import json

        if args[0] == "screencapture":
            events.append("capture")
            Path(args[-1]).write_bytes(encoded.tobytes())
            return ""
        events.append(args[1])
        if args[1] == "prepare":
            return json.dumps(window)
        assert args[1] in ("tap", "drag")
        assert args[-5:] == ("42", "100", "80", "200", "400")
        return "ok"

    async def phone():
        """每次校准都记录新的手机截图请求，不读取缓存截图。"""
        events.append("phone")
        driver._width, driver._height = 100, 200
        return encoded.tobytes()

    driver._command = AsyncMock(side_effect=command)
    driver._phone_screenshot = AsyncMock(side_effect=phone)
    monkeypatch.setattr(hub, "locate_screen", lambda *args: (0, 0, 400, 800))
    monkeypatch.setattr(hub.sys, "platform", "darwin")
    if action == "connect":
        await driver.connect()
        assert events == ["prepare", "phone", "capture"]
    elif action == "tap":
        await driver.tap(50, 100, times=2, delay_ms=0)
        assert events == ["prepare", "phone", "capture", "tap"] * 2
        # 新窗口中心为 (200,280) 点，不是旧截图坐标或手机像素坐标。
        assert driver._command.call_args.args[3:5] == ("200.0", "280.0")
    else:
        await driver.swipe(50, 120, 50, 80)
        assert events == ["prepare", "phone", "capture", "drag"]


@pytest.mark.asyncio
async def test_restore_failure_sends_no_phone_or_pointer_requests(drivers):
    """恢复超时/隐藏状态无法解除时停止流程，既不继续截图也不发送点击，并释放桌面锁。"""
    # 失败来自桥接器；驱动只传播错误，不自动重试已不可信窗口。
    driver, next_driver = drivers
    driver._command = AsyncMock(side_effect=hub.DeviceHubError("window restore timed out"))
    driver._phone_screenshot = AsyncMock()
    with pytest.raises(hub.DeviceHubError, match="restore"):
        await driver.tap(10, 10)
    driver._phone_screenshot.assert_not_awaited()
    assert driver._command.await_count == 1
    async with asyncio.timeout(2):
        async with next_driver._desktop_operation():
            pass


@pytest.mark.asyncio
async def test_changed_window_after_calibration_is_not_retried(drivers):
    """校准后桥接器拒绝目标窗口时不重新前置重试，避免使用旧坐标点击另一扇窗。"""
    # 已完成校准的像素数据只用于本次操作。
    driver = drivers[0]
    driver._calibrate = AsyncMock(
        return_value=(
            {
                "x": 0,
                "y": 0,
                "width": 200,
                "height": 400,
                "windowID": 10,
                "image_width": 200,
                "image_height": 400,
            },
            (0, 0, 200, 400),
        )
    )
    driver._command = AsyncMock(
        side_effect=hub.DeviceHubError("window changed since screen calibration")
    )
    with pytest.raises(hub.DeviceHubError, match="window changed"):
        await driver.tap(10, 10, times=2)
    assert driver._calibrate.await_count == 1
    assert driver._command.await_count == 1


@pytest.mark.asyncio
async def test_two_device_operations_cannot_overlap(drivers):
    """不同设备的恢复、校准和输入共用同一文件锁，第二次操作只能在第一次结束后进入。"""
    # 事件控制交错次序，不依赖设备或模型耗时。
    entered, release, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def first():
        """第一台设备在锁内模拟等待校准；释放事件到达后才结束。"""
        async with drivers[0]._desktop_operation():
            entered.set()
            await release.wait()

    async def second():
        """第二台设备只有实际获得锁才能标记进入。"""
        async with drivers[1]._desktop_operation():
            second_entered.set()

    # 测试任务统一在 finally 回收，失败不泄露占锁协程。
    a = asyncio.create_task(first())
    await entered.wait()
    b = asyncio.create_task(second())
    try:
        await asyncio.sleep(0.08)
        assert not second_entered.is_set()
        release.set()
        await asyncio.wait_for(asyncio.gather(a, b), 2)
        assert second_entered.is_set()
    finally:
        release.set()
        await asyncio.gather(a, b, return_exceptions=True)


@pytest.mark.asyncio
async def test_external_process_lock_and_cancelled_waiter(drivers, tmp_path):
    """另一个进程持锁时驱动必须等待；取消等待者不能删锁或解开别人的锁，进程释放后才能继续。"""
    # 真实独立进程持有同一路径 flock，避免仅验证同一事件循环的互斥。
    script = "import fcntl,sys; f=open(sys.argv[1],'a+b'); fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read(1)"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(tmp_path / "desktop.lock"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    entered = asyncio.Event()

    async def operation():
        """只有内核允许取得锁才记录成功；取消时文件句柄由上下文管理器关闭。"""
        async with drivers[0]._desktop_operation():
            entered.set()

    waiter = None
    try:
        assert await asyncio.wait_for(process.stdout.readline(), 2) == b"ready\n"
        waiter = asyncio.create_task(operation())
        await asyncio.sleep(0.08)
        assert not entered.is_set()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert process.returncode is None
        process.stdin.write(b"x")
        await process.stdin.drain()
        await asyncio.wait_for(process.wait(), 2)
        await asyncio.wait_for(operation(), 2)
        assert entered.is_set()
    finally:
        if waiter and not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        if process.returncode is None:
            process.kill()
        await process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_command_reaps_child_before_releasing_desktop(drivers, tmp_path, cancel):
    """取消或超时必须先等待子进程响应终止信号，再释放桌面锁；避免旧手势与下一次操作并发。"""
    # 子进程收到 SIGTERM 后短暂模拟鼠标释放，并留下结束标记。
    ready, stopped = tmp_path / "ready", tmp_path / "stopped"
    script = """import pathlib,signal,sys,time
ready,stopped=map(pathlib.Path,sys.argv[1:])
def stop(*args):
 time.sleep(.1)
 stopped.write_text('released')
 sys.exit(0)
signal.signal(signal.SIGTERM,stop)
ready.write_text('ready')
time.sleep(30)
"""

    async def operation():
        """真实执行 _command，调用结束前必须持有桌面锁，超时上限为 0.5 或 10 秒。"""
        async with drivers[0]._desktop_operation():
            await drivers[0]._command(
                sys.executable,
                "-c",
                script,
                str(ready),
                str(stopped),
                timeout=10 if cancel else 0.5,
            )

    task = asyncio.create_task(operation())
    try:
        async with asyncio.timeout(3):
            while not ready.exists():
                await asyncio.sleep(0.01)
        if cancel:
            task.cancel()
            # 回收期间再次取消也必须等子进程释放标记完成，不能提前交出桌面锁。
            await asyncio.sleep(0.03)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else hub.DeviceHubError):
            await asyncio.wait_for(task, 3)
        assert stopped.read_text() == "released"
        async with asyncio.timeout(2):
            async with drivers[1]._desktop_operation():
                pass
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="Swift AppKit bridge requires macOS")
def test_native_geometry_and_runloop_contract(tmp_path):
    """编译生产 Swift 声明，验证跨窗口/移动/缩放拒绝及真实 RunLoop 等待时长；不调用桌面 API。"""
    import shutil
    import subprocess

    # 缺 Xcode 的平台明确跳过，不能把未编译报告为通过。
    compiler = shutil.which("xcrun")
    if compiler is None:
        pytest.skip("Xcode toolchain unavailable")
    # 仅复用入口前的生产声明；测试入口不调用 AX、鼠标、NSWorkspace 或真实设备。
    declarations = (
        Path(hub.__file__)
        .with_name("device_hub_bridge.swift")
        .read_text()
        .split("let args = CommandLine.arguments", 1)[0]
    )
    source = tmp_path / "native-contract.swift"
    source.write_text(
        declarations
        + """
let baseline = HubWindow(x: -200, y: 50, width: 300, height: 600, windowID: 7)
precondition(sameWindow(baseline, baseline))
precondition(!sameWindow(baseline, HubWindow(x: -200, y: 50, width: 300, height: 600, windowID: 8)))
precondition(!sameWindow(baseline, HubWindow(x: -197, y: 50, width: 300, height: 600, windowID: 7)))
precondition(!sameWindow(baseline, HubWindow(x: -200, y: 50, width: 303, height: 600, windowID: 7)))
let start = ProcessInfo.processInfo.systemUptime
waitForEvents(0.04)
precondition(ProcessInfo.processInfo.systemUptime - start >= 0.035)
print("native-contract-ok")
"""
    )
    # 编译输出和模块缓存仅位于该测试临时目录。
    binary = tmp_path / "native-contract"
    subprocess.run(
        [
            compiler,
            "swiftc",
            str(source),
            "-module-cache-path",
            str(tmp_path / "modules"),
            "-o",
            str(binary),
        ],
        check=True,
        capture_output=True,
        timeout=90,
    )
    assert (
        subprocess.check_output([str(binary)], text=True, timeout=5).strip() == "native-contract-ok"
    )
