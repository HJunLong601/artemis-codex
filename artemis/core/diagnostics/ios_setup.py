"""Actionable console steps derived from observed iOS readiness facts."""

from artemis.runtime.device_provider import DeviceKind


def _check(key, title, status, summary, steps=(), commands=(), documentation=None):
    return dict(
        id=key,
        title=title,
        status=status,
        summary=summary,
        steps=list(steps),
        commands=list(commands),
        documentation=documentation,
    )


def setup_checks(tools, target, backend, signing):
    checks = [
        _check(
            "host",
            "Mac 与 Xcode",
            "pass"
            if tools.get("host_supported")
            and tools.get("full_xcode_selected", tools.get("xcrun_installed"))
            else "fail",
            tools.get("xcode_version") or "检查 macOS 与完整 Xcode",
            (
                "在 Mac 上安装并打开完整 Xcode，完成首次组件安装和许可确认。",
                "在 Xcode 的 Settings → Locations 中选择对应的 Command Line Tools，然后重新检查。",
            ),
            ("xcode-select -p", "xcodebuild -version"),
            "https://developer.apple.com/xcode/",
        )
    ]
    appium_required = backend == "appium"
    checks.append(
        _check(
            "dependencies",
            "自动化依赖",
            "skipped"
            if not appium_required
            else "pass"
            if tools.get("appium_installed")
            and tools.get("appium_supported", True)
            and tools.get("xcuitest_driver_installed")
            and tools.get("node_installed", True)
            and tools.get("npm_installed", True)
            else "fail",
            "所选驱动使用 Xcode Device Hub"
            if not appium_required
            else "检查 Node.js、Appium 与 XCUITest Driver",
            (
                "安装 Node.js 和 npm，然后依次执行下面的命令。",
                "执行完成后点击重新检查，后台会自动识别安装结果。",
            ),
            (
                "npm install -g appium@3",
                "appium driver install xcuitest",
                "appium driver doctor xcuitest",
            ),
            "https://appium.github.io/appium-xcuitest-driver/latest/getting-started/installation/",
        )
    )
    checks.append(
        _check(
            "device",
            "连接并准备设备",
            "pass" if target and target.is_available else "fail",
            "设备已连接并可选择" if target and target.is_available else "请选择设备并确认连接状态",
            (
                "使用数据线连接并解锁 iPhone，在手机上接受“信任此电脑”，在 Xcode 中完成配对。",
                "在 iPhone 的设置 → 隐私与安全性 → 开发者模式中开启并按提示重启确认。",
                "使用 XCUITest 时，在设置 → 开发者中开启 Enable UI Automation。模拟器请先在 Xcode 中启动。",
            ),
            documentation="https://appium.github.io/appium-xcuitest-driver/latest/getting-started/device-setup/",
        )
    )
    physical_wda = bool(appium_required and target and target.kind == DeviceKind.PHYSICAL)
    if physical_wda:
        configured = bool(
            signing
            and signing["configuration"]["team_id"]
            and signing["configuration"]["bundle_id"]
        )
        certificate = (signing or {}).get("certificate", "unverified")
        profile = (signing or {}).get("profile", "unverified")
        checks.extend(
            [
                _check(
                    "wda_config",
                    "WDA 签名配置",
                    "pass" if configured else "warn",
                    "已填写 Team ID 和 WDA Bundle ID" if configured else "填写下面的签名配置并保存",
                    (
                        "Team ID 可在 Apple Developer 账号信息中查看。WDA Bundle ID 要与 WebDriverAgentRunner 的签名配置一致。",
                    ),
                ),
                _check(
                    "certificate",
                    "开发签名证书",
                    {"available": "pass", "missing": "fail"}.get(certificate, "warn"),
                    {
                        "available": "找到有效的开发签名身份",
                        "missing": "尚未找到有效的开发签名身份",
                    }.get(certificate, "暂时无法读取签名身份"),
                    (
                        "在 Xcode → Settings → Apple Accounts 中登录 Apple 账号并选择开发团队。",
                        "打开 Manage Certificates，创建或安装 Apple Development 证书，并确认钥匙串可访问。",
                    ),
                ),
                _check(
                    "profile",
                    "WDA 描述文件",
                    "pass" if profile == "matched" else "warn",
                    {
                        "matched": "Team、Runner Bundle ID、设备、有效期与证书均匹配",
                        "expired": "匹配的 WDA 描述文件已过期",
                        "device_missing": "匹配的描述文件尚未包含这台 iPhone",
                        "certificate_mismatch": "描述文件中的证书与本机有效签名身份不匹配",
                    }.get(profile, "尚未确认匹配的 WDA 开发描述文件"),
                    (
                        "执行下面的命令打开 WDA 工程，选择 WebDriverAgentRunner target。",
                        "在 Signing & Capabilities 中选择相同 Team，启用 Automatically manage signing，并填写与下方一致的 WDA Bundle ID。",
                        "在 Xcode 中选择这台 iPhone，执行 Product → Test。按手机提示信任开发者，成功后回到这里重新检查。",
                        "若提示未受信任的开发者，在 iPhone 的设置 → 通用 → VPN 与设备管理中选择开发者并信任，保持手机联网后重试。",
                    ),
                    ("appium driver run xcuitest open-wda",),
                    "https://appium.github.io/appium-xcuitest-driver/latest/getting-started/provisioning-profile/",
                ),
            ]
        )
    elif backend == "device-hub":
        checks.append(
            _check(
                "device_hub",
                "Device Hub 窗口与权限",
                "warn" if tools.get("device_hub_supported") else "fail",
                "检查 Xcode 27 及以上版本的投屏窗口",
                (
                    "在 Xcode Device Hub 里选择目标 iPhone，点击 View Screen 并保持窗口可见。",
                    "在 macOS 系统设置 → 隐私与安全性中，为启动 ARTEMIS 的终端或 IDE 开启辅助功能和屏幕录制权限。",
                ),
            )
        )
    checks.append(
        _check(
            "control",
            "验证设备控制",
            "warn",
            "准备完成后验证截图与控件读取",
            (
                "点击验证连接。XCUITest 首次连接可能构建和安装 WDA，请保持手机解锁并完成系统提示。",
                "连接验证通过后可以开始任务。",
            ),
        )
    )
    return checks
