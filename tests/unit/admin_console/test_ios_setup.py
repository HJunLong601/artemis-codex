"""Local iOS wizard configuration persistence and explicit connection checks."""

import os
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from apps.admin_console.routers import ios_setup as routes
from artemis.core.diagnostics.schema import ProbeResult, ProbeCategory, ProbeStatus


@pytest.fixture
def client(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# Keep existing settings\nOPENAI_API_KEY='PRIVATE'\n", encoding="utf-8")
    monkeypatch.setattr(routes, "get_env_file", lambda: env)
    for key, value in {
        "ARTEMIS_IOS_PHYSICAL_DRIVER": "device-hub",
        "ARTEMIS_IOS_XCODE_ORG_ID": "",
        "ARTEMIS_IOS_WDA_BUNDLE_ID": "",
    }.items():
        monkeypatch.setenv(key, value)
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 123)) as client:
        yield client, env


def test_config_save_preserves_credentials_and_applies_only_after_persisting(client):
    http, env = client
    current = http.get("/ios/config").json()
    assert "PRIVATE" not in str(current)
    response = http.put(
        "/ios/config",
        headers={"X-Artemis-iOS-Intent": "configure"},
        json={
            "version": current["version"],
            "driver": "appium",
            "team_id": "ABCDE12345",
            "bundle_id": "com.test.WDA",
        },
    )
    assert response.status_code == 200
    assert response.json()["driver"] == "appium"
    assert "OPENAI_API_KEY='PRIVATE'" in env.read_text()
    assert os.environ["ARTEMIS_IOS_WDA_BUNDLE_ID"] == "com.test.WDA"


def test_stale_config_and_missing_intent_are_rejected(client):
    http, env = client
    body = {"version": http.get("/ios/config").json()["version"], "driver": "appium"}
    assert http.put("/ios/config", json=body).status_code == 403
    env.write_text("UPDATED=true\n")
    assert (
        http.put(
            "/ios/config", headers={"X-Artemis-iOS-Intent": "configure"}, json=body
        ).status_code
        == 409
    )
    assert env.read_text() == "UPDATED=true\n"


def test_reload_reads_external_edits_before_saving_another_field(client):
    http, env = client
    env.write_text(
        "ARTEMIS_IOS_PHYSICAL_DRIVER=appium\n"
        "ARTEMIS_IOS_XCODE_ORG_ID=OTHER12345\n"
        "ARTEMIS_IOS_WDA_BUNDLE_ID=com.external.WDA\n",
        encoding="utf-8",
    )
    current = http.get("/ios/config").json()
    assert current["team_id"] == "OTHER12345"
    assert current["active_configuration"]["driver"] == "device-hub"
    # Reading a file does not silently activate settings in the running backend.
    assert os.environ["ARTEMIS_IOS_XCODE_ORG_ID"] == ""
    response = http.put(
        "/ios/config",
        headers={"X-Artemis-iOS-Intent": "configure"},
        json={
            **{key: current[key] for key in ("version", "driver", "team_id", "bundle_id")},
            "bundle_id": "com.updated.WDA",
        },
    )
    assert response.status_code == 200
    assert response.json()["team_id"] == "OTHER12345"
    assert os.environ["ARTEMIS_IOS_XCODE_ORG_ID"] == "OTHER12345"


def test_invalid_bundle_and_team_are_rejected(client):
    http, _ = client
    body = {
        "version": http.get("/ios/config").json()["version"],
        "driver": "appium",
        "team_id": "invalid",
    }
    assert (
        http.put(
            "/ios/config", headers={"X-Artemis-iOS-Intent": "configure"}, json=body
        ).status_code
        == 422
    )


def test_verify_uses_selected_device_and_returns_observation_counts(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(
        routes.IosDeviceProbe,
        "probe",
        AsyncMock(
            return_value=ProbeResult(
                id="ios_device_driver",
                category=ProbeCategory.DEVICE,
                title="iOS",
                status=ProbeStatus.PASS,
                is_blocker=True,
                summary="Ready",
                description="Ready",
            )
        ),
    )
    smoke = AsyncMock(return_value={"ok": True, "screenshot_bytes": 1024, "element_count": 12})
    monkeypatch.setattr(routes, "smoke_test_ios", smoke)
    assert http.post("/ios/verify", json={"device_serial": "PHONE-1"}).status_code == 403
    response = http.post(
        "/ios/verify", headers={"X-Artemis-iOS-Intent": "verify"}, json={"device_serial": "PHONE-1"}
    )
    assert response.status_code == 200
    smoke.assert_awaited_once_with("PHONE-1")


def test_failed_persistence_does_not_activate_runtime_settings(client, monkeypatch):
    http, env = client
    before = env.read_text()
    version = http.get("/ios/config").json()["version"]
    monkeypatch.setattr(routes.os, "replace", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        http.put(
            "/ios/config",
            headers={"X-Artemis-iOS-Intent": "configure"},
            json={
                "version": version,
                "driver": "appium",
                "team_id": "ABCDE12345",
                "bundle_id": "com.test.WDA",
            },
        )
    assert env.read_text() == before
    assert os.environ["ARTEMIS_IOS_PHYSICAL_DRIVER"] == "device-hub"
