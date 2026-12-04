"""Shared iOS toolchain and device readiness for the console and MCP."""

import asyncio
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from artemis.context import DevicePlatform
from artemis.core.diagnostics.probes.base import BaseProbe
from artemis.core.diagnostics.schema import (
    DeviceInfo,
    ProbeAction,
    ProbeCategory,
    ProbeResult,
    ProbeStatus,
)
from artemis.runtime import DeviceDescriptor, DeviceKind, device_registry
from artemis.core.diagnostics.ios_setup import setup_checks
from artemis.core.diagnostics.ios_signing import inspect_wda_signing, signing_configuration


def ios_device_info(device: DeviceDescriptor) -> DeviceInfo:
    """Project an iOS descriptor onto the console's shared device model."""
    return DeviceInfo(
        serial=device.device_id,
        platform="ios",
        name=device.name,
        state=device.state.value,
        model=device.model,
        product=device.product,
        os_version=device.os_version,
        is_emulator=device.kind == DeviceKind.SIMULATOR,
    )


def _ios_toolchain_status() -> dict[str, Any]:
    """Inspect the host-side iOS tools without exposing local executable paths."""
    xcrun = shutil.which("xcrun")
    appium = shutil.which("appium")
    status: dict[str, Any] = {
        "host_supported": sys.platform == "darwin",
        "xcrun_installed": bool(xcrun),
        "device_hub_supported": False,
        "appium_installed": bool(appium),
        "xcuitest_driver_installed": False,
        "driver_check_error": None,
        "apple_development_identity_available": None,
        "node_installed": bool(shutil.which("node")),
        "npm_installed": bool(shutil.which("npm")),
        "full_xcode_selected": False,
        "xcode_version": None,
    }
    if sys.platform == "darwin" and shutil.which("xcodebuild"):
        try:
            version = subprocess.run(
                ["xcodebuild", "-version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            match = re.search(r"^Xcode (\d+)", version.stdout, flags=re.MULTILINE)
            developer_dir = os.environ.get("DEVELOPER_DIR", "").strip().rstrip("/")
            if not developer_dir:
                selected = subprocess.run(
                    ["xcode-select", "-p"], capture_output=True, text=True, timeout=3, check=False
                )
                if selected.returncode == 0:
                    developer_dir = selected.stdout.strip().rstrip("/")
            if developer_dir.endswith(".app"):
                developer_dir += "/Contents/Developer"
            status["full_xcode_selected"] = bool(
                version.returncode == 0 and match and developer_dir.endswith("/Contents/Developer")
            )
            status["xcode_version"] = version.stdout.splitlines()[0] if match else None
            status["device_hub_supported"] = (
                version.returncode == 0 and match is not None and int(match.group(1)) >= 27
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if sys.platform == "darwin" and shutil.which("security"):
        try:
            identities = subprocess.run(
                ["security", "find-identity", "-v", "-p", "codesigning"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if identities.returncode == 0:
                status["_identity_output"] = identities.stdout
                status["apple_development_identity_available"] = bool(
                    re.search(r"Apple Development:|iPhone Developer:", identities.stdout)
                )
        except (OSError, subprocess.SubprocessError):
            pass
    if not appium:
        return status
    try:
        version = subprocess.run(
            [appium, "--version"], capture_output=True, text=True, timeout=3, check=False
        )
        status["appium_version"] = version.stdout.strip() if version.returncode == 0 else None
        status["appium_supported"] = bool(re.match(r"^3\.", status["appium_version"] or ""))
    except (OSError, subprocess.SubprocessError):
        status["appium_supported"] = False
    try:
        result = subprocess.run(
            [appium, "driver", "list", "--installed", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        status["driver_check_error"] = f"{exc.__class__.__name__}: {exc}"
        return status
    status["xcuitest_driver_installed"] = (
        result.returncode == 0 and "xcuitest" in (result.stdout or "").lower()
    )
    if result.returncode != 0:
        status["driver_check_error"] = (
            result.stderr.strip() or result.stdout.strip() or "Appium driver query failed"
        )[:500]
    return status


def _public_ios_device(device: DeviceDescriptor) -> dict[str, Any]:
    return {
        "platform": device.platform.value,
        "device_id": device.device_id,
        "canonical_id": device.canonical_id,
        "name": device.name,
        "state": device.state.value,
        "kind": device.kind.value,
        "os_version": device.os_version,
        "model": device.model,
        "is_busy": device.is_busy,
    }


async def _collect_ios_probe(
    requested_device: str | None,
    *,
    toolchain_status: Callable[[], dict[str, Any]] | None = None,
) -> tuple[ProbeResult, list[DeviceDescriptor]]:
    toolchain = await asyncio.to_thread(toolchain_status or _ios_toolchain_status)
    actions: list[ProbeAction] = []
    missing: list[str] = []
    if not toolchain["host_supported"]:
        missing.append("iOS control requires macOS")
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Use a macOS host",
                payload="Run iOS Simulator automation on a Mac with full Xcode installed.",
            )
        )
    if not toolchain["xcrun_installed"]:
        missing.append("xcrun/Xcode is unavailable")
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Install Xcode",
                payload="Install stable Xcode and select its Developer directory.",
            )
        )
    elif toolchain.get("full_xcode_selected") is False:
        missing.append("Full Xcode is not selected")
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Select full Xcode",
                payload="Open Xcode Settings → Locations and select its Command Line Tools.",
            )
        )
    devices: list[DeviceDescriptor] = []
    discovery_error: str | None = None
    if not missing:
        try:
            devices = await device_registry.list_devices_async(DevicePlatform.IOS)
        except Exception as exc:
            discovery_error = f"{exc.__class__.__name__}: {exc}"

    selected: DeviceDescriptor | None = None
    if requested_device:
        selected = next(
            (
                device
                for device in devices
                if requested_device in {device.device_id, device.canonical_id}
            ),
            None,
        )
    ready = [device for device in devices if device.is_available]
    target = selected if requested_device else (ready[0] if len(ready) == 1 else None)
    physical_backend = os.environ.get("ARTEMIS_IOS_PHYSICAL_DRIVER", "device-hub").strip().lower()
    backend = None
    if target:
        backend = physical_backend if target.kind == DeviceKind.PHYSICAL else "appium"
    signing = None
    if target and target.kind == DeviceKind.PHYSICAL and backend == "appium":
        signing = await asyncio.to_thread(
            inspect_wda_signing, target.device_id, toolchain.pop("_identity_output", None)
        )
    toolchain.pop("_identity_output", None)
    if backend is not None and backend not in {"device-hub", "appium"}:
        missing.append("ARTEMIS_IOS_PHYSICAL_DRIVER is invalid")
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Choose an iOS physical driver",
                payload="Set ARTEMIS_IOS_PHYSICAL_DRIVER=device-hub or appium in .env.",
            )
        )
    if backend == "device-hub" and not toolchain.get("device_hub_supported", True):
        missing.append("Xcode 27 Device Hub is unavailable")
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Install Xcode 27 or newer",
                payload="Install full Xcode 27 or newer and select it with xcode-select.",
            )
        )
    if backend == "appium" and not toolchain["appium_installed"]:
        missing.append("Appium is unavailable")
        actions.append(
            ProbeAction(
                action_type="command", label="Install Appium", payload="npm install -g appium"
            )
        )
    elif backend == "appium" and toolchain.get("appium_supported") is False:
        missing.append("Appium 3 is required")
        actions.append(
            ProbeAction(
                action_type="command", label="Install Appium 3", payload="npm install -g appium@3"
            )
        )
    elif backend == "appium" and not toolchain["xcuitest_driver_installed"]:
        missing.append("Appium XCUITest driver is unavailable")
        actions.append(
            ProbeAction(
                action_type="command",
                label="Install XCUITest driver",
                payload="appium driver install xcuitest",
            )
        )
    if missing:
        status = ProbeStatus.FAIL
        summary = "Toolchain missing"
        description = "; ".join(missing) + "."
    elif discovery_error:
        status = ProbeStatus.FAIL
        summary = "Discovery failed"
        description = f"iOS device discovery failed: {discovery_error}"
    elif requested_device and selected is None:
        status = ProbeStatus.FAIL
        summary = "Requested device missing"
        description = f"Requested iOS device '{requested_device}' was not discovered."
    elif selected is not None and not selected.is_available:
        status = ProbeStatus.FAIL
        summary = "Requested device unavailable"
        description = (
            f"Requested iOS device '{selected.canonical_id}' is not available "
            f"(state={selected.state.value}, busy={selected.is_busy})."
        )
        if selected.is_busy:
            guidance = "Wait for the task using this iPhone to finish, then refresh device status."
        elif selected.state.value == "unauthorized":
            guidance = (
                "Unlock the iPhone, trust this Mac, pair it in Xcode and enable Developer Mode."
            )
        else:
            guidance = (
                "Reconnect and unlock the iPhone, or boot the selected Simulator, then refresh."
            )
        actions.append(
            ProbeAction(action_type="hint", label="Prepare selected device", payload=guidance)
        )
    elif not ready:
        status = ProbeStatus.FAIL
        summary = "No ready iOS device"
        description = "No ready physical iOS device or booted Simulator was discovered."
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Connect an iPhone or boot a Simulator",
                payload=(
                    "For a Simulator, boot it with xcrun simctl. For a physical iPhone, "
                    "pair it with this Mac and enable Developer Mode, then retry."
                ),
            )
        )
    elif (
        target is not None
        and target.kind == DeviceKind.PHYSICAL
        and backend == "appium"
        and toolchain.get("apple_development_identity_available") is False
    ):
        status = ProbeStatus.FAIL
        summary = "WebDriverAgent signing unavailable"
        description = (
            "The physical iPhone is connected, but this Mac has no valid Apple Development "
            "code-signing identity for WebDriverAgent."
        )
        actions.append(
            ProbeAction(
                action_type="hint",
                label="Configure WDA signing",
                payload=(
                    "Add an Apple Developer Team and Apple Development certificate in Xcode, "
                    "prepare a matching WebDriverAgent provisioning profile, then set "
                    "ARTEMIS_IOS_XCODE_ORG_ID and optionally ARTEMIS_IOS_WDA_BUNDLE_ID "
                    "in the local .env. Do not share credentials in chat or commit them."
                ),
            )
        )
    elif not requested_device and len(ready) > 1:
        status = ProbeStatus.FAIL
        summary = "Device choice required"
        choices = ", ".join(device.canonical_id for device in ready)
        description = f"Multiple iOS devices are available; choose one explicitly: {choices}."
    else:
        status = ProbeStatus.PASS
        summary = "Ready"
        description = (
            f"iOS {target.kind.value} '{target.canonical_id}' is available for {backend}; "
            "a live screenshot probe is still required to verify control."
        )

    return (
        ProbeResult(
            id="ios_device_driver",
            category=ProbeCategory.DEVICE,
            title="iOS Device Driver",
            status=status,
            is_blocker=True,
            summary=summary,
            description=description,
            metadata={
                "platform": DevicePlatform.IOS.value,
                "backend": backend,
                "toolchain": toolchain,
                "devices": [_public_ios_device(device) for device in devices],
                "active_device": ios_device_info(target).model_dump() if target else None,
                "setup_checks": setup_checks(
                    toolchain, target, backend or physical_backend, signing
                ),
                "signing": signing,
                "configuration": signing_configuration(),
            },
            actions=actions,
        ),
        devices,
    )


class IosDeviceProbe(BaseProbe):
    """Inspect iOS prerequisites without starting a driver or controlling a device."""

    probe_id = "ios_device_driver"
    category = ProbeCategory.DEVICE
    is_blocker = True

    def __init__(self, device_id: str | None = None):
        self.device_id = device_id

    async def probe(self) -> ProbeResult:
        report, devices = await _collect_ios_probe(self.device_id)
        report.metadata["devices"] = [ios_device_info(device).model_dump() for device in devices]
        return report
