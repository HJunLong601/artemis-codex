"""The setup connection probe owns the device and cleans up failed sessions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from artemis.context import DevicePlatform
from artemis.controllers import controller_factory
from artemis.core.diagnostics import ios_device_smoke as smoke
from artemis.runtime import DeviceDescriptor, DeviceKind, DeviceState
from artemis.runtime.device_lock import DeviceBusyError


@pytest.fixture
def environment(monkeypatch):
    phone = DeviceDescriptor(
        platform=DevicePlatform.IOS,
        device_id="PHONE-1",
        name="iPhone",
        state=DeviceState.READY,
        kind=DeviceKind.PHYSICAL,
        provider="devicectl",
    )
    monkeypatch.setenv("ARTEMIS_IOS_PHYSICAL_DRIVER", "appium")
    monkeypatch.setattr(smoke.device_registry, "select_device_async", AsyncMock(return_value=phone))
    lock = Mock()
    monkeypatch.setattr(smoke.DeviceExecutionLock, "for_device", Mock(return_value=lock))
    controller = SimpleNamespace(
        driver=SimpleNamespace(
            connect=AsyncMock(),
            get_screen_data=AsyncMock(
                return_value=SimpleNamespace(screenshot_bytes=b"X" * 1024, ui_elements=[{}])
            ),
        ),
        cleanup=AsyncMock(),
    )
    factory = Mock(return_value=controller)
    monkeypatch.setattr(controller_factory, "get_controller", factory)
    return lock, controller, factory


@pytest.mark.asyncio
async def test_setup_probe_cleans_session_and_releases_device(environment):
    lock, controller, _ = environment
    result = await smoke.smoke_test_ios("PHONE-1")
    assert result["ok"]
    assert result["screenshot_bytes"] == 1024
    lock.acquire.assert_called_once_with(blocking=False)
    controller.cleanup.assert_awaited_once()
    lock.release.assert_called_once()


@pytest.mark.asyncio
async def test_failed_wda_connect_still_cleans_up_and_releases_device(environment):
    lock, controller, _ = environment
    controller.driver.connect.side_effect = RuntimeError("WDA signing failed")
    with pytest.raises(RuntimeError, match="signing"):
        await smoke.smoke_test_ios("PHONE-1")
    controller.cleanup.assert_awaited_once()
    lock.release.assert_called_once()


@pytest.mark.asyncio
async def test_busy_device_is_never_connected(environment):
    lock, controller, factory = environment
    lock.acquire.side_effect = DeviceBusyError("busy")
    with pytest.raises(DeviceBusyError):
        await smoke.smoke_test_ios("PHONE-1")
    factory.assert_not_called()
    controller.driver.connect.assert_not_awaited()
