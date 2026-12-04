"""Regressions for Web iOS readiness and platform-specific report caching."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from artemis.context import DevicePlatform
from artemis.core.diagnostics.engine import ReadinessEngine
from artemis.core.diagnostics.probes import ios_probe
from artemis.core.diagnostics.schema import ProbeStatus
from artemis.runtime import DeviceDescriptor, DeviceKind, DeviceState


@pytest.fixture
def ios_environment(monkeypatch):
    tools = {
        "host_supported": True,
        "xcrun_installed": True,
        "device_hub_supported": True,
        "appium_installed": False,
        "xcuitest_driver_installed": False,
        "apple_development_identity_available": False,
    }
    monkeypatch.setattr(ios_probe, "_ios_toolchain_status", lambda: tools)
    monkeypatch.setenv("ARTEMIS_IOS_PHYSICAL_DRIVER", "device-hub")
    phone = DeviceDescriptor(
        platform=DevicePlatform.IOS,
        device_id="PHONE-1",
        name="iPhone",
        kind=DeviceKind.PHYSICAL,
        state=DeviceState.READY,
        provider="devicectl",
    )
    discover = AsyncMock(return_value=[phone])
    monkeypatch.setattr(ios_probe.device_registry, "list_devices_async", discover)
    return tools, phone, discover


@pytest.mark.asyncio
async def test_web_readiness_accepts_device_hub_phone_without_android_tools(ios_environment):
    _, _, discover = ios_environment
    engine = ReadinessEngine()
    engine._probes = {"android_adb": engine._adb_probe}
    engine._adb_probe.probe = AsyncMock()

    report = await engine.run_all(device_platform=DevicePlatform.IOS)

    assert report.overall_ready
    assert report.device_platform == "ios"
    assert report.active_device.serial == "PHONE-1"
    assert report.active_device.platform == "ios"
    assert report.probes[0].metadata["devices"][0]["serial"] == "PHONE-1"
    discover.assert_awaited_once_with(DevicePlatform.IOS)
    engine._adb_probe.probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_readiness_cache_is_scoped_to_platform_and_requested_phone(ios_environment):
    _, _, discover = ios_environment
    engine = ReadinessEngine()
    engine._probes.clear()

    android = await engine.run_all()
    first = await engine.run_all(device_platform=DevicePlatform.IOS)
    cached = await engine.run_all(device_platform=DevicePlatform.IOS)
    missing = await engine.run_all(device_platform=DevicePlatform.IOS, device_serial="MISSING")

    assert android.device_platform == "android"
    assert not android.overall_ready
    assert cached.timestamp == first.timestamp
    assert first.overall_ready
    assert not missing.overall_ready
    assert missing.probes[0].summary == "Requested device missing"
    assert discover.await_count == 2


@pytest.mark.asyncio
async def test_auto_selected_physical_appium_phone_checks_wda_signing(ios_environment, monkeypatch):
    tools, _, _ = ios_environment
    monkeypatch.setenv("ARTEMIS_IOS_PHYSICAL_DRIVER", "appium")
    tools.update(appium_installed=True, xcuitest_driver_installed=True)

    report = await ios_probe.IosDeviceProbe().probe()

    assert report.status == ProbeStatus.FAIL
    assert report.summary == "WebDriverAgent signing unavailable"


@pytest.mark.asyncio
async def test_multiple_iphones_require_an_explicit_selection(ios_environment):
    _, phone, discover = ios_environment
    discover.return_value = [
        phone,
        DeviceDescriptor(
            platform=DevicePlatform.IOS,
            device_id="PHONE-2",
            name="Second iPhone",
            kind=DeviceKind.PHYSICAL,
            state=DeviceState.READY,
            provider="devicectl",
        ),
    ]

    ambiguous = await ios_probe.IosDeviceProbe().probe()
    assert ambiguous.summary == "Device choice required"
    assert ambiguous.status == ProbeStatus.FAIL
    selected = await ios_probe.IosDeviceProbe("PHONE-2").probe()
    assert selected.status == ProbeStatus.PASS
    assert selected.metadata["active_device"]["serial"] == "PHONE-2"


@pytest.mark.asyncio
async def test_console_readiness_endpoint_forwards_ios_target(monkeypatch):
    from apps.admin_console.routers import system

    run = AsyncMock()
    monkeypatch.setattr(system.readiness_engine, "run_all", run)
    await system.get_system_readiness(True, DevicePlatform.IOS, "PHONE-1")
    run.assert_awaited_once_with(
        force_refresh=True, device_platform=DevicePlatform.IOS, device_serial="PHONE-1"
    )


@pytest.mark.asyncio
async def test_ios_timeout_gives_platform_specific_recovery(monkeypatch):
    async def hang(_probe):
        await asyncio.sleep(1)

    monkeypatch.setattr(ios_probe.IosDeviceProbe, "probe", hang)
    engine = ReadinessEngine()
    engine._probes.clear()
    monkeypatch.setattr(engine, "PROBE_TIMEOUT_SECONDS", 0.01)

    report = await engine.run_all(device_platform=DevicePlatform.IOS)

    assert not report.overall_ready
    probe = report.probes[0]
    assert probe.summary == "Probe timed out"
    assert "Xcode" in probe.description
    assert all("adb" not in action.payload.lower() for action in probe.actions)
