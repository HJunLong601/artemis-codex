// Native macOS bridge for the physical-device Device Hub driver.
// Compiled on demand with the Xcode toolchain; no app or iPhone project is installed.
import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

/// 返回屏幕全局点坐标及窗口编号；截图像素由 Python 按实际窗口尺寸换算。
struct HubWindow: Encodable {
    /// 窗口左上角全局点坐标，允许副屏负坐标。
    let x: Double
    let y: Double
    /// 窗口宽高，单位为 macOS 点。
    let width: Double
    let height: Double
    /// 本次校准对应的 WindowServer 窗口编号，不跨窗口重建复用。
    let windowID: CGWindowID
}

/// 当前命令唯一选中的应用和 AX 窗口；恢复前不要求窗口已经显示在屏幕上。
struct HubTarget {
    /// 已运行的 Device Hub 实例，不自动启动另一份 Xcode 的应用。
    let app: NSRunningApplication
    /// 应用 AX 根节点，用来检查具体的焦点窗口。
    let application: AXUIElement
    /// 设备名称唯一匹配的窗口对象，贯穿准备与验证阶段。
    let window: AXUIElement
}

/// 统一输出不含设备名称的失败原因并退出；仅在鼠标清理完成后调用。
func fail(_ message: String) -> Never {
    fputs("Device Hub bridge: \(message)\n", stderr)
    exit(1)
}

/// 读取指定 AX 属性；权限不足、窗口失效或属性不支持时返回 nil，不推断默认值。
func attribute(_ element: AXUIElement, _ name: CFString) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name, &value) == .success else { return nil }
    return value
}

/// 从 AX 读取当前窗口全局点坐标；无有效位置或尺寸时返回 nil。
func frame(of window: AXUIElement) -> CGRect? {
    guard let rawPosition = attribute(window, kAXPositionAttribute as CFString),
          let rawSize = attribute(window, kAXSizeAttribute as CFString),
          CFGetTypeID(rawPosition) == AXValueGetTypeID(),
          CFGetTypeID(rawSize) == AXValueGetTypeID() else { return nil }
    let position = rawPosition as! AXValue
    let size = rawSize as! AXValue
    var point = CGPoint.zero
    var dimensions = CGSize.zero
    guard AXValueGetValue(position, .cgPoint, &point),
          AXValueGetValue(size, .cgSize, &dimensions),
          point.x.isFinite, point.y.isFinite,
          dimensions.width > 0, dimensions.height > 0 else { return nil }
    return CGRect(origin: point, size: dimensions)
}

/// 在已运行应用的全部 AX 窗口中唯一匹配设备；隐藏和最小化窗口可以入选，歧义立即失败。
func selectedWindow(named name: String) -> HubTarget {
    guard !name.isEmpty else { fail("device window name must not be empty") }
    guard AXIsProcessTrusted() else {
        fail("grant Accessibility access to the ARTEMIS terminal/host in System Settings")
    }
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dt.Devices")
    guard apps.count == 1, let app = apps.first else { fail("open Xcode Device Hub first") }
    let element = AXUIElementCreateApplication(app.processIdentifier)
    guard let windows = attribute(element, kAXWindowsAttribute as CFString) as? [AXUIElement] else {
        fail("cannot read Device Hub windows")
    }
    let candidates = windows.filter { window in
        guard let title = attribute(window, kAXTitleAttribute as CFString) as? String else { return false }
        return title.contains(name)
    }
    guard candidates.count == 1, let window = candidates.first else {
        fail("expected exactly one Device Hub window for the selected device")
    }
    return HubTarget(app: app, application: element, window: window)
}

/// 将屏幕可见列表中的 PID/几何信息与所选 AX 窗口对应；无匹配或多匹配都返回 nil。
func visibleWindow(_ target: HubTarget) -> HubWindow? {
    guard let bounds = frame(of: target.window),
          let infos = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]] else { return nil }
    let matches = infos.compactMap { info -> CGWindowID? in
        guard let pid = info[kCGWindowOwnerPID as String] as? Int32,
              pid == target.app.processIdentifier,
              let raw = info[kCGWindowBounds as String] as? [String: Any],
              let rect = CGRect(dictionaryRepresentation: raw as CFDictionary),
              abs(rect.minX - bounds.minX) < 2, abs(rect.minY - bounds.minY) < 2,
              abs(rect.width - bounds.width) < 2, abs(rect.height - bounds.height) < 2,
              let id = info[kCGWindowNumber as String] as? NSNumber else { return nil }
        return id.uint32Value
    }
    guard matches.count == 1, let id = matches.first else { return nil }
    return HubWindow(x: bounds.minX, y: bounds.minY, width: bounds.width, height: bounds.height, windowID: id)
}

/// 比较校准窗口与实时窗口；同编号且四个点坐标分量误差均小于 2 点才可复用。
func sameWindow(_ a: HubWindow, _ b: HubWindow) -> Bool {
    a.windowID == b.windowID && abs(a.x - b.x) < 2 && abs(a.y - b.y) < 2 &&
        abs(a.width - b.width) < 2 && abs(a.height - b.height) < 2
}

/// 验证前台应用、具体焦点窗口和最小化状态；相同应用的其他手机窗口不能代替目标。
func isFocused(_ target: HubTarget) -> Bool {
    guard !target.app.isHidden,
          NSWorkspace.shared.frontmostApplication?.processIdentifier == target.app.processIdentifier,
          let minimized = attribute(target.window, kAXMinimizedAttribute as CFString) as? Bool,
          !minimized,
          let focused = attribute(target.application, kAXFocusedWindowAttribute as CFString),
          CFGetTypeID(focused) == AXUIElementGetTypeID() else { return false }
    return CFEqual(focused, target.window)
}

/// 申请将选中窗口抬起；仅在支持写入 Main 时设置该属性，实际成功仍由 isFocused 验证。
func raiseWindow(_ target: HubTarget) -> Bool {
    var settable = DarwinBoolean(false)
    if AXUIElementIsAttributeSettable(target.window, kAXMainAttribute as CFString, &settable) == .success && settable.boolValue {
        guard AXUIElementSetAttributeValue(target.window, kAXMainAttribute as CFString, kCFBooleanTrue) == .success else { return false }
    }
    if AXUIElementIsAttributeSettable(target.application, kAXFocusedWindowAttribute as CFString, &settable) == .success && settable.boolValue {
        guard AXUIElementSetAttributeValue(target.application, kAXFocusedWindowAttribute as CFString, target.window) == .success else { return false }
    }
    return AXUIElementPerformAction(target.window, kAXRaiseAction as CFString) == .success
}

/// 等待指定非负秒数并处理主线程事件；保留定时源，防止命令行空 RunLoop 提前返回导致手势变快。
func waitForEvents(_ seconds: Double) {
    let deadline = ProcessInfo.processInfo.systemUptime + seconds
    let timer = Timer(timeInterval: max(seconds, 0.001), repeats: false) { _ in }
    RunLoop.current.add(timer, forMode: .common)
    defer { timer.invalidate() }
    while ProcessInfo.processInfo.systemUptime < deadline {
        RunLoop.current.run(until: Date(timeIntervalSinceNow: deadline - ProcessInfo.processInfo.systemUptime))
    }
}

/// 恢复同桌面遮挡、隐藏或最小化窗口；最多等待 1 秒，并推进主 RunLoop 接收激活状态。
/// 不主动操纵 Space 或窗口位置，不绕过权限；跨 Space 行为不承诺支持，无法校验时不发送鼠标事件。
func prepareWindow(_ target: HubTarget) -> HubWindow {
    let hidden = target.app.isHidden
    let minimized = attribute(target.window, kAXMinimizedAttribute as CFString) as? Bool
    guard let minimized else { fail("cannot read selected window minimization state") }
    if !hidden && !minimized && visibleWindow(target) == nil {
        fail("selected device window is not on the current desktop")
    }
    // 已前置时不重复请求激活，但仍检查连续几何稳定性。
    var activationFinished = isFocused(target)
    var activationFailed = false
    if hidden && !target.app.unhide() { fail("cannot unhide Device Hub") }
    if minimized && AXUIElementSetAttributeValue(target.window, kAXMinimizedAttribute as CFString, kCFBooleanFalse) != .success {
        fail("cannot restore minimized Device Hub window")
    }
    if !activationFinished {
        guard let url = target.app.bundleURL else { fail("cannot identify the running Device Hub application") }
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = true
        configuration.createsNewApplicationInstance = false
        configuration.allowsRunningApplicationSubstitution = false
        NSWorkspace.shared.openApplication(at: url, configuration: configuration) { app, error in
            // 回调在并发队列执行；所有状态读写移回主队列，由下方 RunLoop 驱动。
            DispatchQueue.main.async {
                activationFailed = error != nil || app?.processIdentifier != target.app.processIdentifier
                activationFinished = true
            }
        }
    }
    let deadline = ProcessInfo.processInfo.systemUptime + 1.0
    var previous: HubWindow?
    // 至少三个连续采样一致；采样间隔为 30 毫秒，过滤恢复动画中的短暂状态。
    var stableSamples = 0
    var raised = false
    while ProcessInfo.processInfo.systemUptime < deadline {
        if activationFailed { fail("Device Hub activation request failed") }
        if activationFinished && !raised {
            guard raiseWindow(target) else { fail("cannot raise selected Device Hub window") }
            raised = true
        }
        if raised && isFocused(target), let current = visibleWindow(target) {
            stableSamples = previous.map { sameWindow($0, current) } == true ? stableSamples + 1 : 1
            if stableSamples >= 3 { return current }
            previous = current
        } else {
            stableSamples = 0
            previous = nil
        }
        waitForEvents(0.03)
    }
    fail("selected Device Hub window did not become focused and stable within one second")
}

/// 检查坐标处最上层窗口及 AX 命中窗口是否确为目标；同应用弹窗、其他手机和外部遮挡均拒绝。
func pointBelongsToWindow(_ point: CGPoint, target: HubTarget, window: HubWindow) -> Bool {
    guard let infos = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]] else { return false }
    // 没有任何可见窗口覆盖目标点时不能只依赖旧的 AX 命中结果。
    var foundTarget = false
    for info in infos {
        guard let raw = info[kCGWindowBounds as String] as? [String: Any],
              let bounds = CGRect(dictionaryRepresentation: raw as CFDictionary), bounds.contains(point),
              (info[kCGWindowAlpha as String] as? Double ?? 1) > 0,
              let id = info[kCGWindowNumber as String] as? NSNumber else { continue }
        guard id.uint32Value == window.windowID else { return false }
        foundTarget = true
        break
    }
    guard foundTarget else { return false }
    var hit: AXUIElement?
    guard AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(point.x), Float(point.y), &hit) == .success,
          let hit else { return false }
    var pid: pid_t = 0
    guard AXUIElementGetPid(hit, &pid) == .success && pid == target.app.processIdentifier else { return false }
    if CFEqual(hit, target.window) { return true }
    guard let windowAtPoint = attribute(hit, kAXWindowAttribute as CFString) else { return false }
    return CFEqual(windowAtPoint, target.window)
}

/// 解析有限的点坐标或持续秒数；非法数字在任何输入事件发生前拒绝。
func number(_ value: String) -> Double {
    guard let parsed = Double(value), parsed.isFinite else { fail("invalid coordinate") }
    return parsed
}

/// 发布全局鼠标事件；调用方必须已经取得桌面互斥锁，并完成实时窗口/坐标校验。
func mouse(_ type: CGEventType, _ point: CGPoint) {
    guard let event = CGEvent(mouseEventSource: nil, mouseType: type,
                              mouseCursorPosition: point, mouseButton: .left) else {
        fail("cannot create macOS pointer event")
    }
    event.post(tap: .cghidEventTap)
}

/// 单个已校准手势；返回失败原因或 nil。按下后无论焦点丢失还是终止信号，都保证发送释放事件。
func gesture(target: HubTarget, window: HubWindow, start: CGPoint, end: CGPoint, duration: Double, drag: Bool) -> String? {
    // 同步到主 RunLoop 的信号标志，避免 Python 取消时鼠标一直保持按下。
    var interrupted = false
    signal(SIGTERM, SIG_IGN)
    let termination = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    termination.setEventHandler { interrupted = true }
    termination.resume()
    defer { termination.cancel() }
    // lastPoint 记录已发出的最后位置，失败时不能跳到尚未验证的终点。
    var lastPoint = start
    guard isFocused(target), let current = visibleWindow(target), sameWindow(window, current),
          pointBelongsToWindow(start, target: target, window: current) else { return "selected window changed or target is covered" }
    mouse(.mouseMoved, start)
    mouse(.leftMouseDown, start)
    defer { mouse(.leftMouseUp, lastPoint) }
    let steps = max(1, Int(ceil(duration * 30)))
    for step in 1...steps {
        waitForEvents(duration / Double(steps))
        if interrupted { return "pointer action cancelled" }
        guard isFocused(target), let fresh = visibleWindow(target), sameWindow(window, fresh) else {
            return "selected window changed during pointer action"
        }
        let fraction = drag ? CGFloat(step) / CGFloat(steps) : 0
        let point = CGPoint(x: start.x + (end.x - start.x) * fraction, y: start.y + (end.y - start.y) * fraction)
        guard pointBelongsToWindow(point, target: target, window: fresh) else { return "pointer path is covered" }
        if drag { mouse(.leftMouseDragged, point) }
        lastPoint = point
    }
    return nil
}

// 命令行参数仅定义本次操作；window 是只读查询，prepare 才允许恢复窗口。
let args = CommandLine.arguments
guard args.count >= 3 else { fail("usage: bridge window|prepare|tap|drag <device-name> ...") }
let command = args[1]
guard ["window", "prepare", "tap", "drag"].contains(command) else { fail("unsupported command") }
let target = selectedWindow(named: args[2])

switch command {
case "window", "prepare":
    guard args.count == 3 else { fail("window/prepare takes no extra arguments") }
    guard CGPreflightScreenCaptureAccess() else {
        fail("grant Screen Recording access to the ARTEMIS terminal/host in System Settings")
    }
    let window = command == "prepare" ? prepareWindow(target) : visibleWindow(target)
    guard let window else { fail("selected device window is hidden or cannot be uniquely matched") }
    let json = try JSONEncoder().encode(window)
    print(String(decoding: json, as: UTF8.self))
case "tap", "drag":
    let expected = command == "tap" ? 11 : 13
    guard args.count == expected else { fail("invalid pointer arguments") }
    let geometryIndex = command == "tap" ? 6 : 8
    guard let id = CGWindowID(args[geometryIndex]) else { fail("invalid calibrated window ID") }
    let calibrated = HubWindow(x: number(args[geometryIndex + 1]), y: number(args[geometryIndex + 2]),
                               width: number(args[geometryIndex + 3]), height: number(args[geometryIndex + 4]), windowID: id)
    // 点击阶段绝不重新激活窗口；准备阶段之后发生的切窗必须触发失败，而非抢回后使用旧坐标。
    guard let current = visibleWindow(target), sameWindow(calibrated, current), isFocused(target) else {
        fail("Device Hub window changed since screen calibration")
    }
    let bounds = CGRect(x: current.x, y: current.y, width: current.width, height: current.height)
    let start = CGPoint(x: number(args[3]), y: number(args[4]))
    let end = command == "drag" ? CGPoint(x: number(args[5]), y: number(args[6])) : start
    guard bounds.insetBy(dx: 1, dy: 1).contains(start), bounds.insetBy(dx: 1, dy: 1).contains(end) else {
        fail("pointer target lies outside the selected Device Hub window")
    }
    // Python 子进程总超时为 30 秒；预留两秒给校验和退出，拒绝无法在调用期限内完成的手势。
    let duration = number(args[command == "tap" ? 5 : 7])
    guard duration >= 0 && duration <= 28 else { fail("pointer duration must be between 0 and 28 seconds") }
    if let error = gesture(target: target, window: current, start: start, end: end, duration: duration, drag: command == "drag") {
        fail(error)
    }
    print("ok")
default:
    fail("unsupported command")
}
