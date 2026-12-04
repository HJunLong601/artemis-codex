"""Conservative reuse: exact structure/nodes and a stable local visual signature."""

import hashlib
import json
import math

from PIL import Image

from artemis.utils.ui_filter import is_window_marker
from artemis.utils.visual_page_fingerprint import node_bounds, target_outside_ignored_regions


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def cached_target_blocker(scope, location, *, exact_page=False):
    """检查当前帧能否证明缓存坐标可用。返回拒绝原因，无冲突返回空串。

    location 的 coords 是 0..1000 归一化坐标。exact_page 表示像素与全树都已吻合，
    允许用行顺序区分重复按钮。任何页面都不能跳过窗口遮挡检查。
    """
    width, height = scope.image_size
    x, y = location["coords"]
    x, y = x * width / 1000, y * height / 1000
    window_ids = set()
    window_id = None
    controls = []
    for node in scope.hierarchy:
        if not isinstance(node, dict):
            continue
        if node.get("window-roots-complete") is False:
            return "structure_unavailable"
        window_id = node.get("window-id", node.get("window_id", window_id))
        if any(node.get(key) in (False, "false") for key in ("visible", "visible-to-user")):
            continue
        frame = node_bounds(node)
        if not frame:
            # 可见模态节点即使没有可用坐标，仍可能在本窗口内全局拦截触摸。
            if is_window_marker(node):
                return "region_occluded"
            continue
        inside = frame[0] <= x < frame[2] and frame[1] <= y < frame[3]
        if inside and window_id is not None:
            window_ids.add(str(window_id))
            if len(window_ids) > 1:
                return "region_occluded"
        if inside and not exact_page and node.get("scrollable") in (True, "true"):
            # 列表可能只露出一个复用的行按钮，此时也无法仅凭固定像素确认所属条目。
            return "ambiguous"
        if exact_page or not (
            node.get("clickable") in (True, "true") or node.get("role") in ("button", "tab")
        ):
            continue
        identity = (
            str(node.get("resource-id") or node.get("resourceId") or node.get("resource_id") or ""),
            str(node.get("class") or node.get("className") or node.get("role") or ""),
            str(
                node.get("text")
                or node.get("content-desc")
                or node.get("content_desc")
                or node.get("accessibilityText")
                or ""
            ),
        )
        controls.append((identity, inside))
    # 同一身份在旧坐标和页面别处同时存在时，仅靠按钮周边像素无法区分它属于哪一行。
    under_point = {identity for identity, inside in controls if inside}
    if any(identity in under_point for identity, inside in controls if not inside):
        return "ambiguous"
    return ""


def structure_key(application, activity, size, hierarchy):
    # Canvas/empty trees have no reliable structural evidence. Keep exact-page reuse only.
    if not hierarchy or not all(isinstance(n, dict) for n in hierarchy):
        return ""
    # 过滤零面积或缺少边界的装饰/占位节点，避免单个无效节点导致整帧结构键退化为空。
    bounded = [n for n in hierarchy if node_bounds(n)]
    if not bounded:
        return ""
    # The helper exposes a second copy of the spoken label. Treat it exactly
    # like text/content-desc here; local_guard still checks every target label.
    # Otherwise changing a distant label disables local reuse of an unchanged
    # control. Version this signature so older rows are never silently trusted.
    labels = ("text", "content-desc", "content_desc", "accessibilityText", "index")
    nodes = [{k: v for k, v in n.items() if k not in labels} for n in bounded]
    return digest(["structure-v2", application, activity, size, nodes])


def local_guard(scope, location):
    """用当前帧、归一化边界及点击点生成跨页复用签名；目标不唯一或有窗口遮挡时返回空串。"""
    image = scope.image
    bounds = location.get("bounds")
    if (
        image is None
        or not scope.structure_key
        or not isinstance(bounds, (list, tuple))
        or len(bounds) != 4
    ):
        return ""
    if not all(type(n) is int and 0 <= n <= 1000 for n in bounds):
        return ""
    left, top, right, bottom = bounds
    x, y = location["coords"]
    if not (left < x < right and top < y < bottom) or cached_target_blocker(scope, location):
        return ""
    width, height = image.size
    pad = max(8, int(min(width, height) * 0.025))
    box = (
        max(0, int(left * width / 1000) - pad),
        max(0, int(top * height / 1000) - pad),
        min(width, int(right * width / 1000) + pad),
        min(height, int(bottom * height / 1000) + pad),
    )
    crop = image.crop(box)
    # A blank patch is not distinctive evidence for a control.
    if crop.width < 8 or crop.height < 8 or all(lo == hi for lo, hi in crop.getextrema()):
        return ""
    nodes = []
    for node in scope.hierarchy:
        frame = node_bounds(node)
        if (
            frame
            and frame[0] < box[2]
            and frame[2] > box[0]
            and frame[1] < box[3]
            and frame[3] > box[1]
        ):
            nodes.append({k: v for k, v in node.items() if k != "index"})
    # Android observations can be JPEG: an unchanged icon can differ by one
    # intensity level between frames. Do not hash those compression artefacts.
    # Keep aspect ratio and fine local detail; exact intersecting nodes still
    # reject changed labels, disabled controls, moved targets and overlays.
    width = min(128, crop.width)
    height = max(8, round(crop.height * width / crop.width))
    signature = crop.resize((width, height), Image.Resampling.BOX).point(lambda p: p // 16)
    return digest(
        [
            # 旧记录没有验证原页面中按钮的唯一性，只可继续用于整页精确命中。
            "local-v4",
            scope.application,
            scope.activity,
            image.size,
            box,
            hashlib.sha256(signature.tobytes()).hexdigest(),
            nodes,
        ]
    )


def has_local_target(scope, location, *, verified_target_id: str = ""):
    """Permit cross-structure reuse only with a live, bounded clickable target.

    Intersecting nodes (including full-screen ancestors and transparent overlays)
    remain covered by local_guard. A modal/keyboard elsewhere may block input
    globally, so its presence rejects this fallback even outside the crop.

    verified_target_id 仅在源码与当前帧的目标 ID 已精确吻合时传入。它只避免把该
    按钮 ID 中的 dialog 字样误当成模态窗口；独立节点、控件类和模态标记仍参与检查。
    """
    if not scope.activity or not scope.structure_key or not location.get("bounds"):
        return False
    width, height = scope.image_size
    x, y = location["coords"][0] * width / 1000, location["coords"][1] * height / 1000
    left, top, right, bottom = location["bounds"]
    pad = max(8, int(min(width, height) * 0.025))
    box = (
        left * width / 1000 - pad,
        top * height / 1000 - pad,
        right * width / 1000 + pad,
        bottom * height / 1000 + pad,
    )
    targets = []
    for node in scope.hierarchy:
        # 当前已核实的按钮可以叫 OpenDialogButton，但名称中的 dialog 只描述它的动作。
        resource = node.get("resource-id")
        if verified_target_id and not resource:
            resource = node.get("resource_id") or node.get("resourceId")
        frame = node_bounds(node)
        named_button = (
            verified_target_id
            and resource == verified_target_id
            and verified_target_id.casefold().endswith("button")
            and frame
            and frame[0] < x < frame[2]
            and frame[1] < y < frame[3]
        )
        name = str(
            [
                node.get("class"),
                None if named_button else resource,
                node.get("role"),
                node.get("package"),
            ]
        ).lower()
        if (
            node.get("modal") in (True, "true")
            or node.get("is-modal") in (True, "true")
            or any(
                word in name
                for word in ("dialog", "popupwindow", "bottomsheet", "keyboard", "inputmethod")
            )
        ):
            return False
        if not frame or not (frame[0] < x < frame[2] and frame[1] < y < frame[3]):
            continue
        if node.get("package") and node["package"] != scope.application:
            return False
        if node.get("clickable") not in (True, "true"):
            continue
        # A whole-page clickable Flutter ancestor is not proof of a target.
        if not (
            box[0] <= frame[0] < frame[2] <= box[2] and box[1] <= frame[1] < frame[3] <= box[3]
        ):
            continue
        if (
            node.get("enabled") in (False, "false")
            or node.get("visible-to-user") in (False, "false")
            or node.get("visible") in (False, "false")
        ):
            return False
        targets.append(frame)
    return len(targets) == 1


def infer_live_bounds(scope, coords) -> list[int] | None:
    """从当前帧原生 UI 树中为仅包含点坐标的按需视觉定位保守推断唯一控件边界。

    用于批量预取关闭时补全按需缓存的矩形边界，使其能够生成 local_guard 和固定区域元数据。

    参数：
        scope: 当前帧对应的 LocationScope（需包含 activity、structure_key、hierarchy 和 image）。
        coords: 视觉定位返回的归一化点击坐标 [x, y]，每个分量为 1..999 的整数。

    返回值：
        通过局部视觉守卫、唯一可点击目标校验与忽略区域校验后，返回归一化边界
        [left, top, right, bottom]（整数范围 0..1000）；存在歧义、遮挡、越界或纯色区域时返回 None。
    """
    if scope is None:
        return None
    image_size = getattr(scope, "image_size", (0, 0))
    if (
        not getattr(scope, "activity", "")
        or not getattr(scope, "structure_key", "")
        or not getattr(scope, "hierarchy", None)
        or getattr(scope, "image", None) is None
        or not isinstance(image_size, (list, tuple))
        or len(image_size) != 2
        or min(image_size) < 16
    ):
        return None
    if not (
        isinstance(coords, (list, tuple))
        and len(coords) == 2
        and all(type(v) is int and 0 < v < 1000 for v in coords)
    ):
        return None

    width, height = image_size
    x = coords[0] * width / 1000
    y = coords[1] * height / 1000
    frames: list[tuple[int, int, int, int]] = []
    for node in scope.hierarchy:
        if not isinstance(node, dict):
            continue
        frame = node_bounds(node)
        if not frame or not (frame[0] < x < frame[2] and frame[1] < y < frame[3]):
            continue
        # 目标点落入外部应用窗口时拒绝推断，避免跨窗口错配。
        if node.get("package") and node["package"] != scope.application:
            return None
        if node.get("clickable") not in (True, "true"):
            continue
        if (
            node.get("enabled") in (False, "false")
            or node.get("visible-to-user") in (False, "false")
            or node.get("visible") in (False, "false")
        ):
            continue
        if not (0 <= frame[0] < frame[2] <= width and 0 <= frame[1] < frame[3] <= height):
            continue
        # 跳过整屏级可点击根包装层，防止把页面底板误认作具体控件边界。
        if (frame[2] - frame[0]) >= width * 0.95 and (frame[3] - frame[1]) >= height * 0.8:
            continue
        frames.append(frame)

    unique_frames = list(dict.fromkeys(frames))
    if not unique_frames:
        return None
    if len(unique_frames) == 1:
        chosen = unique_frames[0]
    else:
        # 多层命中时仅接受严格父子嵌套（全部外层均包含最小矩形），存在交叉或并列重叠则拒绝猜测。
        smallest = min(unique_frames, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
        if not all(
            outer[0] <= smallest[0]
            and outer[1] <= smallest[1]
            and smallest[2] <= outer[2]
            and smallest[3] <= outer[3]
            for outer in unique_frames
        ):
            return None
        chosen = smallest

    # 向内取整收敛归一化边界，防止浮点转换外溢导致固定区域包含判断误拒。
    left_px, top_px, right_px, bottom_px = chosen
    left = max(0, min(1000, math.ceil(left_px * 1000 / width)))
    top = max(0, min(1000, math.ceil(top_px * 1000 / height)))
    right = max(0, min(1000, math.floor(right_px * 1000 / width)))
    bottom = max(0, min(1000, math.floor(bottom_px * 1000 / height)))
    if not (left < coords[0] < right and top < coords[1] < bottom):
        return None

    bounds = [left, top, right, bottom]
    candidate = {"coords": [coords[0], coords[1]], "bounds": bounds}
    if (
        target_outside_ignored_regions(candidate, scope.image_size, scope.ignored_regions)
        and has_local_target(scope, candidate)
        and bool(local_guard(scope, candidate))
    ):
        return bounds
    return None
