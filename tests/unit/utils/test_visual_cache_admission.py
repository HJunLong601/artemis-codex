"""Explain skipped cache admission without weakening normal model fallback."""

from contextlib import closing
from io import BytesIO
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from artemis.config.agent import VisualLocationCacheConfig
from artemis.utils.visual_location_cache import scope_for_state


@pytest.fixture
def admission(tmp_path, monkeypatch):
    path = tmp_path / ".cache" / "visual_locations.sqlite3"
    path.parent.mkdir(parents=True)
    monkeypatch.setenv("ARTEMIS_VISUAL_LOCATION_CACHE", "1")
    monkeypatch.setattr("artemis.config.paths.get_env_file", lambda: tmp_path / ".env")
    config = VisualLocationCacheConfig()
    ctx = SimpleNamespace(
        device=SimpleNamespace(device_id="test-phone", mobile_platform="android"),
        agent_config=SimpleNamespace(visual_location_cache=config),
    )
    state = SimpleNamespace(latest_screenshot="current.png", latest_ui_hierarchy=[])
    driver = SimpleNamespace(get_current_app=AsyncMock(return_value=("example.app", ".Main")))
    monkeypatch.setattr("artemis.drivers.factory.get_driver", lambda ctx: driver)
    return ctx, state, driver, config, path


@pytest.mark.parametrize(
    "reason",
    [
        "device_unavailable",
        "device_unknown",
        "historical_frame",
        "foreground_timeout",
        "application_unknown",
        "activity_unknown",
        "hierarchy_invalid",
        "scope_unavailable",
    ],
)
@pytest.mark.asyncio
async def test_scope_failures_record_only_aggregate_skip_reason(admission, reason):
    ctx, state, driver, _, path = admission
    if reason == "device_unavailable":
        ctx.device = None
    elif reason == "device_unknown":
        ctx.device.device_id = "default-device"
    elif reason == "historical_frame":
        state.latest_screenshot = "another.png"
    elif reason == "foreground_timeout":
        driver.get_current_app.side_effect = TimeoutError()
    elif reason == "application_unknown":
        driver.get_current_app.return_value = (None, None)
    elif reason == "activity_unknown":
        driver.get_current_app.return_value = ("example.app", None)
    elif reason == "hierarchy_invalid":
        state.latest_ui_hierarchy = "invalid"
    else:
        driver.get_current_app.side_effect = RuntimeError("discovery failed")
    assert await scope_for_state(ctx, state, "current.png") is None
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT reason,count FROM cache_bypasses").fetchall() == [(reason, 1)]
        assert db.execute("SELECT count(*) FROM locations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM cache_metrics").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_disabled_cache_does_not_create_a_database_or_query_device(admission):
    ctx, state, driver, config, path = admission
    config.enabled = False
    assert await scope_for_state(ctx, state, "current.png") is None
    driver.get_current_app.assert_not_awaited()
    assert not path.exists()


@pytest.mark.asyncio
async def test_telemetry_storage_failure_keeps_normal_cache_bypass(admission):
    ctx, state, driver, _, path = admission
    path.write_bytes(b"corrupt database")
    driver.get_current_app.return_value = ("example.app", None)
    assert await scope_for_state(ctx, state, "current.png") is None


@pytest.mark.asyncio
async def test_default_device_placeholder_resolves_real_serial_from_driver(admission, tmp_path):
    """验证当 ctx.device.device_id 为 default-device 时，可从驱动兜底解析真实设备标识而不绕过缓存。

    前置条件：ctx.device.device_id 为 'default-device'，driver 提供有效 device_id，且存在当前截图文件。
    关键行为：调用 scope_for_state(ctx, state, screenshot_path)。
    预期结果：返回有效的 LocationScope，cache_bypasses 无记录，且不修改原 ctx.device.device_id。
    """
    ctx, state, driver, _, path = admission
    shot = tmp_path / "current.png"
    buf = BytesIO()
    Image.new("RGB", (100, 200), "white").save(buf, format="PNG")
    shot.write_bytes(buf.getvalue())
    state.latest_screenshot = str(shot)
    ctx.device.device_id = "default-device"
    ctx.device.device_width = 100
    ctx.device.device_height = 200
    driver.device_id = "fixture-device-id"

    scope = await scope_for_state(ctx, state, str(shot))
    assert scope is not None
    assert scope.application == "example.app"
    assert ctx.device.device_id == "default-device"
    if path.exists():
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT reason,count FROM cache_bypasses").fetchall() == []
