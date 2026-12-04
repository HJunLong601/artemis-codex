"""Read-only checks of local WDA signing material."""

from datetime import UTC, datetime
from functools import lru_cache
import hashlib
from pathlib import Path
import plistlib
import re
import subprocess
import time


def signing_configuration() -> dict[str, str]:
    import os

    return {
        "driver": os.getenv("ARTEMIS_IOS_PHYSICAL_DRIVER", "device-hub").strip().lower(),
        "team_id": os.getenv("ARTEMIS_IOS_XCODE_ORG_ID", "").strip(),
        "bundle_id": os.getenv("ARTEMIS_IOS_WDA_BUNDLE_ID", "").strip(),
    }


@lru_cache(maxsize=128)
def _profile(path: str, modified: int, size: int) -> dict | None:
    """Decode a known Xcode profile after a file change, retaining no private keys."""
    del modified
    if size > 2_000_000:
        return None
    try:
        result = subprocess.run(
            ["security", "cms", "-D", "-i", path], capture_output=True, timeout=2, check=False
        )
        if result.returncode == 0 and len(result.stdout) <= 2_000_000:
            value = plistlib.loads(result.stdout)
            return value if isinstance(value, dict) else None
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        pass
    return None


def match_profile(profile: dict, team: str, bundle: str, udid: str, identities: set[str]) -> str:
    """Match the actual XCTest runner identity, development entitlement and device."""
    entitlements = profile.get("Entitlements") or {}
    if not isinstance(entitlements, dict):
        return "unverified"
    app_id = entitlements.get("application-identifier", "")
    if not isinstance(app_id, str):
        return "unverified"
    prefix, _, pattern = app_id.partition(".")
    teams = profile.get("TeamIdentifier") or []
    if not isinstance(teams, list):
        return "unverified"
    runner = bundle + ".xctrunner"
    if (
        team not in teams
        or not prefix
        or not (
            pattern in {runner, "*"} or pattern.endswith(".*") and runner.startswith(pattern[:-1])
        )
    ):
        return "mismatch"
    expiration = profile.get("ExpirationDate")
    if not isinstance(expiration, datetime):
        return "unverified"
    if expiration.replace(tzinfo=UTC) <= datetime.now(UTC):
        return "expired"
    if not entitlements.get("get-task-allow"):
        return "mismatch"
    devices = profile.get("ProvisionedDevices", [])
    if not isinstance(devices, list):
        return "unverified"
    if udid not in devices:
        return "device_missing"
    declared_certificates = profile.get("DeveloperCertificates", [])
    if not isinstance(declared_certificates, list):
        return "unverified"
    certificates = {
        hashlib.sha1(data).hexdigest().upper()
        for data in declared_certificates
        if isinstance(data, bytes)
    }
    return "matched" if certificates & identities else "certificate_mismatch"


def inspect_wda_signing(udid: str, identity_output: str | None = None) -> dict:
    """Check valid identities and installed profiles without building or installing WDA."""
    config = signing_configuration()
    report = {"configuration": config, "certificate": "unverified", "profile": "unverified"}
    if identity_output is None:
        try:
            result = subprocess.run(
                ["security", "find-identity", "-v", "-p", "codesigning"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if result.returncode != 0:
                return report
            identity_output = result.stdout
        except (OSError, subprocess.SubprocessError):
            return report
    identities = set(
        re.findall(
            r'\b([A-Fa-f0-9]{40})\s+"(?:Apple Development|iPhone Developer):[^"\n]+"',
            identity_output,
        )
    )
    identities = {value.upper() for value in identities}
    report["certificate"] = "available" if identities else "missing"
    if not config["team_id"] or not config["bundle_id"] or not identities:
        return report
    directories = (
        Path.home() / "Library/MobileDevice/Provisioning Profiles",
        Path.home() / "Library/Developer/Xcode/UserData/Provisioning Profiles",
    )
    deadline = time.monotonic() + 8
    outcomes = set()
    try:
        files = [file for directory in directories for file in directory.glob("*.mobileprovision")]
        for file in files[:128]:
            if time.monotonic() >= deadline:
                outcomes.add("unverified")
                break
            stat = file.stat()
            profile = _profile(str(file), stat.st_mtime_ns, stat.st_size)
            outcome = (
                match_profile(profile, config["team_id"], config["bundle_id"], udid, identities)
                if profile
                else "unverified"
            )
            outcomes.add(outcome)
            if outcome == "matched":
                report["profile"] = "matched"
                return report
        if len(files) > 128:
            outcomes.add("unverified")
    except OSError:
        outcomes.add("unverified")
    report["profile"] = next(
        (
            state
            for state in ("device_missing", "certificate_mismatch", "expired", "unverified")
            if state in outcomes
        ),
        "missing",
    )
    return report
