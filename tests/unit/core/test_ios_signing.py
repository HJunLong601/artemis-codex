"""Check real WDA signing constraints using synthetic, non-secret profiles."""

from datetime import UTC, datetime, timedelta
import hashlib
import subprocess

import pytest

from artemis.core.diagnostics import ios_signing as signing


@pytest.fixture
def profile():
    return {
        "TeamIdentifier": ["ABCDE12345"],
        "ExpirationDate": datetime.now(UTC) + timedelta(days=7),
        "Entitlements": {
            "application-identifier": "PREFIX.com.test.WDA.xctrunner",
            "get-task-allow": True,
        },
        "ProvisionedDevices": ["PHONE-1"],
        "DeveloperCertificates": [b"public certificate"],
    }


@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, "matched"),
        ({"TeamIdentifier": ["OTHER12345"]}, "mismatch"),
        ({"ExpirationDate": datetime.now(UTC) - timedelta(days=1)}, "expired"),
        ({"ProvisionedDevices": ["PHONE-2"]}, "device_missing"),
        ({"DeveloperCertificates": [b"another certificate"]}, "certificate_mismatch"),
        ({"Entitlements": "invalid"}, "unverified"),
    ],
)
def test_runner_profile_requires_team_device_validity_and_local_identity(profile, change, expected):
    profile.update(change)
    fingerprint = hashlib.sha1(b"public certificate").hexdigest().upper()
    assert (
        signing.match_profile(profile, "ABCDE12345", "com.test.WDA", "PHONE-1", {fingerprint})
        == expected
    )


@pytest.mark.parametrize("pattern", ["com.test.*", "*"])
def test_wildcard_profile_matches_runner_but_distribution_profile_does_not(profile, pattern):
    fingerprint = hashlib.sha1(b"public certificate").hexdigest().upper()
    profile["Entitlements"]["application-identifier"] = "PREFIX." + pattern
    assert (
        signing.match_profile(profile, "ABCDE12345", "com.test.WDA", "PHONE-1", {fingerprint})
        == "matched"
    )
    profile["Entitlements"]["get-task-allow"] = False
    assert (
        signing.match_profile(profile, "ABCDE12345", "com.test.WDA", "PHONE-1", {fingerprint})
        == "mismatch"
    )


def test_identity_query_failure_is_unverified(monkeypatch):
    monkeypatch.setattr(
        signing.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "")
    )
    assert signing.inspect_wda_signing("PHONE-1")["certificate"] == "unverified"


def test_installed_matching_profile_is_reported_without_profile_contents(
    profile, tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTEMIS_IOS_XCODE_ORG_ID", "ABCDE12345")
    monkeypatch.setenv("ARTEMIS_IOS_WDA_BUNDLE_ID", "com.test.WDA")
    monkeypatch.setattr(signing.Path, "home", lambda: tmp_path)
    directory = tmp_path / "Library/Developer/Xcode/UserData/Provisioning Profiles"
    directory.mkdir(parents=True)
    (directory / "wda.mobileprovision").touch()
    monkeypatch.setattr(signing, "_profile", lambda *args: profile)
    fingerprint = hashlib.sha1(b"public certificate").hexdigest().upper()
    report = signing.inspect_wda_signing(
        "PHONE-1", f'1) {fingerprint} "Apple Development: User (ABCDE12345)"'
    )
    assert report["profile"] == "matched"
    assert report["certificate"] == "available"
    assert "DeveloperCertificates" not in report
