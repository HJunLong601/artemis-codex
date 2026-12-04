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

"""System Readiness & Diagnostic Orchestration Engine."""

import asyncio
import os
import subprocess
import time
from typing import Any

from artemis.core.diagnostics.adb_server_connection import adb_server_connection
from artemis.core.diagnostics.probes.adb_probe import AdbDeviceProbe
from artemis.core.diagnostics.probes.base import BaseProbe
from artemis.core.diagnostics.probes.ios_probe import IosDeviceProbe
from artemis.context import DevicePlatform
from artemis.core.diagnostics.probes.credentials_probe import (
    LLMCredentialsProbe,
    VisionOCRProbe,
)
from artemis.core.diagnostics.probes.runtime_probe import (
    PythonRuntimeProbe,
    SystemConfigProbe,
)
from artemis.core.diagnostics.probes.toolchain_probe import ToolchainProbe
from artemis.core.diagnostics.schema import (
    DeviceInfo,
    ProbeAction,
    ProbeCategory,
    ProbeResult,
    ProbeStatus,
    SystemReadinessReport,
)
from artemis.toolchain import toolchain
from artemis.platform import platform
from third_party.mobile_use.utils.logger import get_logger

logger = get_logger(__name__)


class ReadinessEngine:
    """Central orchestration engine executing modular readiness probes."""

    _REPORT_CACHE_TTL_SECONDS = 2.0

    #: Deadline for one probe inside a report. The ADB probe shells out to
    #: ``adb`` without a deadline of its own, and a wedged ADB server would
    #: otherwise hang every surface that runs the report (``artemis doctor``,
    #: the console wizard, ``mobile_diagnose``). A probe that overruns is
    #: reported as a FAIL with the recovery steps instead.
    PROBE_TIMEOUT_SECONDS = 30.0

    def __init__(self):
        self._probes: dict[str, BaseProbe] = {}
        self._python_probe = PythonRuntimeProbe()
        self._config_probe = SystemConfigProbe()
        self._toolchain_probe = ToolchainProbe()
        self._credentials_probe = LLMCredentialsProbe()
        self._ocr_probe = VisionOCRProbe()
        self._adb_probe = AdbDeviceProbe()
        self._report_cache: SystemReadinessReport | None = None
        self._report_target: tuple[DevicePlatform, str | None] | None = None
        self._report_cache_time = 0.0
        self._report_cache_generation = -1
        self._report_revision = 0
        self._cache_generation = 0
        self._report_lock = asyncio.Lock()

        # Register default core probes in logical lifecycle order
        self.register_probe(self._python_probe)
        self.register_probe(self._config_probe)
        self.register_probe(self._toolchain_probe)
        self.register_probe(self._credentials_probe)
        self.register_probe(self._ocr_probe)
        self.register_probe(self._adb_probe)

    def register_probe(self, probe: BaseProbe) -> None:
        """Register a new diagnostic probe."""
        self._probes[probe.probe_id] = probe

    def unregister_probe(self, probe_id: str) -> None:
        """Remove a diagnostic probe."""
        self._probes.pop(probe_id, None)

    def set_probe_target_serial(self, serial: str | None) -> None:
        """Set the diagnostics probes' preferred device serial.

        This is a probe/report preference only (which device the readiness
        report highlights and verifies first). Task routing never reads it
        back: execution targets come from explicit request serials or the
        device pool. Pass None to clear the preference, e.g. after switching
        ADB server endpoints.
        """
        self.invalidate_cache()
        if hasattr(self._adb_probe, "set_target_serial"):
            self._adb_probe.set_target_serial(serial)

    def clear_probe_target_serial_if_matches(self, serial: str) -> None:
        """Clear a disconnected target without changing another selected phone."""
        if self._adb_probe._target_serial == serial:
            self.set_probe_target_serial(None)

    async def run_probe(self, probe_id: str) -> ProbeResult | None:
        """Execute a single specific probe by ID."""
        probe = self._probes.get(probe_id)
        if not probe:
            return None
        return await probe.probe()

    async def run_device_submission_probe(self, target_serial: str | None = None) -> ProbeResult:
        """Run the bounded device gate used by task submission."""
        return await self._adb_probe.probe_submission_readiness(target_serial=target_serial)

    def invalidate_cache(self) -> None:
        """Invalidate the UI readiness snapshot after an explicit configuration change."""
        self._cache_generation += 1
        self._report_cache = None
        self._report_cache_time = 0.0
        self._report_cache_generation = -1

    def _cached_report(
        self, max_age_seconds: float, target: tuple[DevicePlatform, str | None]
    ) -> SystemReadinessReport | None:
        if self._report_cache is None:
            return None
        if self._report_target != target:
            return None
        if self._report_cache_generation != self._cache_generation:
            return None
        if time.monotonic() - self._report_cache_time > max_age_seconds:
            return None
        return self._report_cache.model_copy(deep=True)

    async def run_all(
        self,
        categories: list[ProbeCategory] | None = None,
        *,
        force_refresh: bool = False,
        device_platform: DevicePlatform = DevicePlatform.ANDROID,
        device_serial: str | None = None,
    ) -> SystemReadinessReport:
        """Return a coalesced readiness snapshot.

        The dashboard polls frequently, so allowing every HTTP request to launch a
        complete toolchain and ADB scan creates a request storm. Full reports are
        cached briefly and all concurrent refreshes share one execution. The task
        submission gate remains independent and always performs its own bounded
        device check.
        """
        cacheable = categories is None
        target = (device_platform, device_serial)
        request_revision = self._report_revision
        if cacheable and not force_refresh:
            cached = self._cached_report(self._REPORT_CACHE_TTL_SECONDS, target)
            if cached is not None:
                return cached

        async with self._report_lock:
            # A refresh that completed while this caller waited satisfies even a
            # forced request that began before it, coalescing concurrent clicks.
            # A revision is used instead of comparing monotonic timestamps:
            # Windows can return the same clock tick for two sequential calls,
            # which must not make a later forced refresh reuse the old report.
            if cacheable and self._report_revision != request_revision:
                cached = self._cached_report(float("inf"), target)
                if cached is not None:
                    return cached
            if cacheable and not force_refresh:
                cached = self._cached_report(self._REPORT_CACHE_TTL_SECONDS, target)
                if cached is not None:
                    return cached

            if force_refresh:
                toolchain.clear_cache()
                self._adb_probe.invalidate_enrichment_cache()

            build_generation = self._cache_generation
            report = await self._build_report(categories, device_platform, device_serial)
            # If a device/configuration change happened during the scan, return
            # this result only to its original caller and never publish it as the
            # shared snapshot for later requests.
            if cacheable and build_generation == self._cache_generation:
                self._report_cache = report.model_copy(deep=True)
                self._report_target = target
                self._report_cache_time = time.monotonic()
                self._report_cache_generation = build_generation
                self._report_revision += 1
            return report

    async def _build_report(
        self,
        categories: list[ProbeCategory] | None = None,
        device_platform: DevicePlatform = DevicePlatform.ANDROID,
        device_serial: str | None = None,
    ) -> SystemReadinessReport:
        """Execute the underlying probes and compile an uncached report."""
        probes = list(self._probes.values())
        if device_platform == DevicePlatform.IOS:
            probes = [
                probe for probe in probes if probe.probe_id not in {"android_adb", "toolchain"}
            ]
            probes.append(IosDeviceProbe(device_serial))
        target_probes = [
            probe for probe in probes if categories is None or probe.category in categories
        ]

        # Concurrently execute probes. A probe that raises must not take the
        # whole report down with it: it becomes a structured FAIL so the
        # remaining probes still reach the user and the verdict stays honest.
        outcomes = await asyncio.gather(
            *[
                asyncio.wait_for(probe.probe(), timeout=self.PROBE_TIMEOUT_SECONDS)
                for probe in target_probes
            ],
            return_exceptions=True,
        )
        results: list[ProbeResult] = [
            outcome
            if isinstance(outcome, ProbeResult)
            else self._crashed_probe_result(probe, outcome)
            for probe, outcome in zip(target_probes, outcomes, strict=True)
        ]

        blockers = [r for r in results if r.is_blocker]
        passed_blockers = [r for r in blockers if r.status == ProbeStatus.PASS]
        overall_ready = len(blockers) > 0 and len(blockers) == len(passed_blockers)

        # Read the selected platform's device, so an Android snapshot cannot select an iPhone.
        active_device: DeviceInfo | None = None
        device_probe_id = (
            "ios_device_driver" if device_platform == DevicePlatform.IOS else "android_adb"
        )
        adb_result = next((r for r in results if r.id == device_probe_id), None)
        if adb_result and adb_result.metadata.get("active_device"):
            try:
                active_device = DeviceInfo(**adb_result.metadata["active_device"])
            except (TypeError, ValueError) as exc:
                # Includes pydantic ValidationError (a ValueError subclass).
                logger.warning(
                    f"Malformed active_device metadata from ADB probe; readiness"
                    f" report will omit the active device: {exc}"
                )

        return SystemReadinessReport(
            overall_ready=overall_ready,
            device_platform=device_platform.value,
            blocker_count=len(blockers),
            passed_blocker_count=len(passed_blockers),
            probes=results,
            active_device=active_device,
            os_type=platform.os_type.value,
            timestamp=time.time(),
        )

    @staticmethod
    def _crashed_probe_result(probe: BaseProbe, exc: object) -> ProbeResult:
        """Turn an exception escaping ``probe.probe()`` into a FAIL result.

        Cancellation and other non-``Exception`` errors are re-raised: they are
        not a diagnosis of the host, they are the event loop shutting us down.
        """
        if isinstance(exc, BaseException) and not isinstance(exc, Exception):
            raise exc
        if isinstance(exc, TimeoutError):
            logger.warning(
                f"[ReadinessEngine] Probe '{probe.probe_id}' did not finish within"
                f" {ReadinessEngine.PROBE_TIMEOUT_SECONDS:.0f}s; reporting it as FAIL."
            )
            description = (
                f"The '{probe.probe_id}' check did not finish within"
                f" {ReadinessEngine.PROBE_TIMEOUT_SECONDS:.0f}s."
            )
            if probe.probe_id == "ios_device_driver":
                description += (
                    " Check the selected Xcode installation and reconnect the iOS device."
                )
                actions = [
                    ProbeAction(
                        action_type="hint",
                        label="Retry iOS device discovery",
                        payload="Check Xcode, unlock and reconnect the iPhone, then refresh device status.",
                    )
                ]
            else:
                description += (
                    " A hung ADB server is the usual cause: restart it and run the diagnosis again."
                )
                actions = [
                    ProbeAction(
                        action_type="command",
                        label="Restart ADB",
                        payload="adb kill-server && adb start-server",
                    )
                ]
            return ProbeResult(
                id=probe.probe_id,
                category=probe.category,
                title=probe.probe_id.replace("_", " ").title(),
                status=ProbeStatus.FAIL,
                is_blocker=probe.is_blocker,
                summary="Probe timed out",
                description=description,
                actions=actions,
                metadata={
                    "exception_type": "TimeoutError",
                    "timeout_seconds": ReadinessEngine.PROBE_TIMEOUT_SECONDS,
                },
            )
        logger.warning(
            f"[ReadinessEngine] Probe '{probe.probe_id}' crashed; reporting it as FAIL: "
            f"{type(exc).__name__}: {exc}"
        )
        return ProbeResult(
            id=probe.probe_id,
            category=probe.category,
            title=probe.probe_id.replace("_", " ").title(),
            status=ProbeStatus.FAIL,
            is_blocker=probe.is_blocker,
            summary="Probe crashed",
            description=(
                f"The '{probe.probe_id}' check raised {type(exc).__name__}: {exc}. "
                "This is a diagnostics bug or a host permission problem, not a device fault."
            ),
            metadata={"exception_type": type(exc).__name__, "exception": str(exc)},
        )

    async def heal_adb_keys(self, force: bool = False) -> dict[str, Any]:
        """Auto-heal corrupted or 0-byte ADB authentication keys."""
        from artemis.core.diagnostics.adb_keys import heal_adb_keys

        logger.info("[ReadinessEngine] Auto-healing ADB authentication keys...")
        return await asyncio.to_thread(heal_adb_keys, None, force)

    async def restart_adb_server(self) -> dict[str, Any]:
        """Execute adb kill-server && adb start-server to recover connectivity, auto-healing corrupted keys if needed."""
        from artemis.core.diagnostics.adb_keys import heal_adb_keys, inspect_adb_keys

        endpoint = adb_server_connection.current_endpoint()
        if not endpoint.is_local_default:
            return {
                "success": True,
                "skipped": True,
                "message": (
                    "Remote ADB is active. Artemis refreshed device discovery without stopping "
                    "the active ADB server endpoint."
                ),
                "endpoint": endpoint.to_dict(),
            }

        adb_path = toolchain.resolve("adb") or "adb"

        def _restart_sync():
            # If keys are corrupted, heal them first
            key_status = inspect_adb_keys()
            if key_status.is_corrupted:
                logger.warning(
                    f"[ReadinessEngine] Corrupted ADB keys detected ({key_status.error_reason}). Auto-healing..."
                )
                return heal_adb_keys(adb_path=adb_path)

            try:
                clean_env = os.environ.copy()
                clean_env.pop("ADB_SERVER_SOCKET", None)
                subprocess.run(
                    [adb_path, "kill-server"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    env=clean_env,
                )
                res = subprocess.run(
                    [adb_path, "start-server"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    env=clean_env,
                )
                success = res.returncode == 0
                return {
                    "success": success,
                    "message": "ADB server restarted successfully"
                    if success
                    else "Failed to restart ADB",
                    "output": "",
                }
            except Exception as exc:
                return {
                    "success": False,
                    "message": f"Error executing ADB restart: {exc}",
                }

        logger.info("[ReadinessEngine] Restarting ADB server...")
        return await asyncio.to_thread(_restart_sync)

    async def launch_emulator(self, avd_name: str) -> dict[str, Any]:
        """Launch an Android emulator by AVD name in the background and track its lifecycle."""
        if not adb_server_connection.current_endpoint().is_local_default:
            return {
                "avd_name": avd_name,
                "status": "failed",
                "pid": None,
                "serial": None,
                "error": "Switch to local ADB before launching a local emulator.",
                "stage_message": "Local ADB is not active",
                "progress_percent": 0,
                "started_at": None,
                "elapsed_seconds": 0,
                "logs": [],
                "can_retry": True,
            }
        from artemis.core.diagnostics.emulator_manager import emulator_manager

        state = await emulator_manager.launch(avd_name)
        return state.model_dump()

    def get_emulator_status(self) -> dict[str, Any]:
        """Query current status of background emulator launch."""
        from artemis.core.diagnostics.emulator_manager import emulator_manager

        return emulator_manager.get_status().model_dump()

    async def stop_emulator(self) -> dict[str, Any]:
        """Stop current running emulator."""
        from artemis.core.diagnostics.emulator_manager import emulator_manager

        return await emulator_manager.stop()

    def dismiss_emulator(self) -> dict[str, Any]:
        """Dismiss current emulator launch state."""
        from artemis.core.diagnostics.emulator_manager import emulator_manager

        return emulator_manager.dismiss()

    async def pair_wireless_adb(self, host: str, port: int, pairing_code: str) -> dict[str, Any]:
        """Pair this workstation with a phone through the official ADB prompt.

        Args:
            host: API-validated phone IP, with brackets around IPv6 addresses.
            port: Explicit pairing-dialog TCP port, an integer in 1..65535.
            pairing_code: API-validated six ASCII digits; held in memory only.

        Returns:
            A success flag and a fixed user-facing message. Pairing is trust
            establishment, not proof of an active device transport. No raw ADB
            output or code is returned or logged.

        The coroutine offloads a subprocess with a 15-second deadline, pins it
        to the selected local server, and closes stdin when the command ends.
        A cancelled await cannot extend the subprocess beyond that deadline.
        Unsupported clients, transport failures and timeouts return failure;
        this method neither reconnects devices nor changes server preferences.
        """
        # Freeze the current server so a concurrent preference edit cannot redirect trust.
        endpoint = adb_server_connection.current_endpoint()
        if not endpoint.is_local_default:
            return {"success": False, "message": "Switch to local ADB before pairing a device."}
        # Resolve the same installed platform-tools executable used by existing connections.
        adb_path = toolchain.resolve("adb") or "adb"
        # Pairing and connection ports are distinct values supplied by the phone UI.
        target = f"{host}:{port}"

        def _pair_sync() -> dict[str, Any]:
            """Run one bounded pairing exchange; capture output solely for success detection.

            Captures the validated target/code and local endpoint from this
            invocation. The code goes to stdin, never argv. Returns a sanitized
            result on every expected OS/timeout failure and releases pipe handles
            through subprocess.run; no device or application action is performed.
            """
            try:
                # Only this child inherits the frozen endpoint; parent environment stays unchanged.
                environment = endpoint.apply_to_environment(os.environ.copy())
                # Raw output may include a prompt; it must never leave this function.
                result = subprocess.run(
                    [adb_path, "pair", target],
                    input=pairing_code + "\n",
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=environment,
                )
                # A zero exit alone is insufficient: old clients may not support pairing.
                success = (
                    result.returncode == 0 and "successfully paired to" in result.stdout.lower()
                )
                return {
                    "success": success,
                    "message": (
                        "Paired. Enter the connection port from the Wireless debugging main screen."
                        if success
                        else "Pairing failed. Check the pairing port and code, keep the dialog open, and use current platform-tools."
                    ),
                }
            except subprocess.TimeoutExpired:
                return {
                    "success": False,
                    "message": "Pairing timed out. Reopen the pairing-code dialog and retry.",
                }
            except OSError:
                return {
                    "success": False,
                    "message": "Could not run ADB pairing. Check platform-tools and the network.",
                }

        return await asyncio.to_thread(_pair_sync)

    async def connect_wireless_adb(self, host: str, port: int = 5555) -> dict[str, Any]:
        """Connect to an Android device over Wi-Fi via adb connect."""
        if not adb_server_connection.current_endpoint().is_local_default:
            return {
                "success": False,
                "message": "Switch to local ADB before connecting a Wireless ADB device.",
            }
        clean_host = host.strip()
        if not clean_host:
            return {"success": False, "message": "Host IP address cannot be empty"}
        target = f"{clean_host}:{port}"
        adb_path = toolchain.resolve("adb") or "adb"

        def _connect_sync():
            try:
                res = subprocess.run(
                    [adb_path, "connect", target],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                output = (res.stdout + "\n" + res.stderr).strip()
                success = "connected to" in output.lower() and "failed" not in output.lower()
                return {
                    "success": success,
                    "target": target,
                    "output": output,
                    "message": f"Connected to {target}" if success else output,
                }
            except Exception as exc:
                return {
                    "success": False,
                    "target": target,
                    "message": f"Connection error: {exc}",
                }

        logger.info(f"[ReadinessEngine] Connecting to wireless ADB target '{target}'...")
        return await asyncio.to_thread(_connect_sync)


# Global singleton instance
readiness_engine = ReadinessEngine()
