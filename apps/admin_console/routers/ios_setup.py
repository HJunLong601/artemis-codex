"""Local iOS setup configuration and an explicit WDA connection check."""

import asyncio
import hashlib
import io
import os
from pathlib import Path
import tempfile
from typing import Literal

from dotenv import dotenv_values, set_key
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from apps.admin_console.routers.codex_auth import require_local
from apps.admin_console.services.model_settings import LOCK, MAX_BYTES
from artemis.config.paths import get_env_file
from artemis.core.diagnostics import readiness_engine
from artemis.core.diagnostics.ios_device_smoke import smoke_test_ios
from artemis.core.diagnostics.ios_signing import signing_configuration
from artemis.core.diagnostics.probes.ios_probe import IosDeviceProbe
from artemis.core.diagnostics.schema import ProbeStatus
from artemis.runtime import DeviceRegistryError
from artemis.runtime.device_lock import DeviceBusyError

router = APIRouter(prefix="/ios", tags=["system"])
CONFIG_KEYS = {
    "driver": "ARTEMIS_IOS_PHYSICAL_DRIVER",
    "team_id": "ARTEMIS_IOS_XCODE_ORG_ID",
    "bundle_id": "ARTEMIS_IOS_WDA_BUNDLE_ID",
}


class IosConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    driver: Literal["device-hub", "appium"]
    team_id: str = Field(default="", pattern=r"^(?:[A-Z0-9]{10})?$")
    bundle_id: str = Field(
        default="", max_length=255, pattern=r"^(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)?$"
    )
    version: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("bundle_id")
    @classmethod
    def base_bundle_id(cls, value):
        if value.endswith(".xctrunner"):
            raise ValueError(
                "填写 WebDriverAgentRunner 的基础 Bundle ID，Appium 会添加 .xctrunner。"
            )
        return value


class VerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    device_serial: str = Field(min_length=1, max_length=256, pattern=r"^\S+$")


def _intent(request: Request, intent: str):
    require_local(request)
    if request.headers.get("x-artemis-ios-intent") != intent:
        raise HTTPException(403, "请通过本机 iOS 设置向导确认此操作。")


def _read_env(path):
    content = path.read_bytes() if path.exists() else b""
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "环境配置文件过大。")
    return content


def _snapshot():
    path = get_env_file()
    with LOCK:
        data = _read_env(path)
        active = signing_configuration()
        try:
            stored = dotenv_values(stream=io.StringIO(data.decode("utf-8")), interpolate=False)
        except UnicodeError:
            raise HTTPException(503, "无法读取 iOS 配置，请检查环境文件的 UTF-8 编码。") from None
        configuration = {
            field: (stored[key] or "").strip() if key in stored else active[field]
            for field, key in CONFIG_KEYS.items()
        }
        configuration["driver"] = configuration["driver"].lower()
        return {
            **configuration,
            "active_configuration": active,
            "env_path": str(path),
            "version": hashlib.sha256(data).hexdigest(),
        }


@router.get("/config")
def configuration(request: Request):
    require_local(request)
    return _snapshot()


@router.put("/config")
def save_configuration(request: Request, body: IosConfiguration):
    _intent(request, "configure")
    values = {key: getattr(body, field) for field, key in CONFIG_KEYS.items()}
    path = get_env_file()
    with LOCK:
        before = _read_env(path)
        if hashlib.sha256(before).hexdigest() != body.version:
            raise HTTPException(409, "环境配置已更新，请重新加载后再保存。")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".artemis-ios-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(before)
            for key, value in values.items():
                set_key(temporary, key, value, quote_mode="always")
            if _read_env(path) != before:
                raise HTTPException(409, "环境配置已更新，请重新加载后再保存。")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            os.environ.update(values)
        finally:
            Path(temporary).unlink(missing_ok=True)
        readiness_engine.invalidate_cache()
    return _snapshot()


@router.post("/verify")
async def verify_connection(request: Request, body: VerifyRequest):
    _intent(request, "verify")
    try:
        probe = await asyncio.wait_for(IosDeviceProbe(body.device_serial).probe(), timeout=40)
        if probe.status != ProbeStatus.PASS:
            raise HTTPException(
                409, {"message": "请先完成 iOS 前置检查。", "summary": probe.summary}
            )
        return await asyncio.wait_for(smoke_test_ios(body.device_serial), timeout=240)
    except (DeviceBusyError, DeviceRegistryError):
        raise HTTPException(409, "所选 iOS 设备已断开或正被任务使用，请刷新设备状态。") from None
    except TimeoutError:
        raise HTTPException(
            504, "设备连接验证超时，请在 Xcode 中检查 WDA 构建、签名与手机授权。"
        ) from None
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(
            502,
            "连接验证失败，请按向导在 Xcode 中运行 WebDriverAgentRunner，并确认手机已信任开发者。",
        ) from None
