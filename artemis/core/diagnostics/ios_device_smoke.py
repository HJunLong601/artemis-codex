"""An explicitly requested iOS connection check with per-device ownership."""

import time

from artemis.context import ArtemisContext, DeviceContext, DevicePlatform
from artemis.runtime import DeviceExecutionLock, DeviceKind, device_registry
from artemis.core.diagnostics.ios_signing import signing_configuration


async def smoke_test_ios(device_id: str) -> dict:
    from artemis.controllers.controller_factory import get_controller

    descriptor = await device_registry.select_device_async(DevicePlatform.IOS, device_id)
    lock = DeviceExecutionLock.for_device(
        descriptor, "iOS setup connection check", ingress="diagnostics"
    )
    lock.acquire(blocking=False)
    started = time.monotonic()
    controller = None
    try:
        configuration = signing_configuration()
        context = ArtemisContext(
            device=DeviceContext(
                mobile_platform=DevicePlatform.IOS,
                device_id=descriptor.device_id,
                device_kind=descriptor.kind.value,
                device_name=descriptor.name,
                device_width=1179,
                device_height=2556,
            )
        )
        controller = get_controller(context)
        await controller.driver.connect()
        screen = await controller.driver.get_screen_data(skip_settling=True)
        device_hub = (
            descriptor.kind == DeviceKind.PHYSICAL and configuration["driver"] == "device-hub"
        )
        return {
            "ok": len(screen.screenshot_bytes) > 512 and (device_hub or bool(screen.ui_elements)),
            "platform": "ios",
            "serial": descriptor.device_id,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "screenshot_bytes": len(screen.screenshot_bytes),
            "element_count": len(screen.ui_elements),
            "configuration": configuration,
            "error": None,
            "fix": [],
        }
    finally:
        try:
            if controller:
                await controller.cleanup()
        finally:
            lock.release()
