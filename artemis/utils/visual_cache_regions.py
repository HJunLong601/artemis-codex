"""Stable UI containers, independent of unrelated page content.

Candidates require semantic UI evidence and an edge-anchored container. The
entire container's pixels and contained nodes must match. No screenshots or
unverified model-provided region declarations are persisted.
"""

from dataclasses import dataclass
import hashlib
import re
from typing import cast

from PIL import Image

from artemis.utils.visual_cache_guards import cached_target_blocker, digest
from artemis.utils.visual_page_fingerprint import node_bounds

REGION_NAMES = {
    "bottom_navigation": "底部导航栏",
    "bottom_controls": "底部固定控件区",
    "top_toolbar": "顶部工具栏",
    "side_navigation": "侧边导航",
}


def _true(value):
    return value is True or value == "true"


def _visible(node):
    return node.get("visible") not in (False, "false") and node.get("visible-to-user") not in (
        False,
        "false",
    )


def _identity(node):
    return str(node.get("resource-id") or node.get("resource_id") or node.get("resourceId") or "")


def _class(node):
    return str(node.get("class") or node.get("className") or "")


def _semantic_tab(node):
    return str(node.get("role", "")).lower() == "tab" or _class(node).lower().split(".")[-1] in (
        "tab",
        "tabview",
        "tabitem",
        "xcuielementtypetab",
    )


def _contains(outer, inner):
    return (
        outer[0] <= inner[0] < inner[2] <= outer[2] and outer[1] <= inner[1] < inner[3] <= outer[3]
    )


def _intersects(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


@dataclass(frozen=True)
class FixedRegion:
    kind: str
    bounds: tuple[int, int, int, int]
    identity: str
    key: str
    guard: str
    nodes_guard: str
    pixels_guard: str


def _kind(node, box, size):
    width, height = size
    left, top, right, bottom = box
    if not _contains((0, 0, width, height), box):
        return None
    name = re.sub(
        r"[^a-z0-9]",
        "",
        (_identity(node) + " " + _class(node) + " " + str(node.get("role", ""))).lower(),
    )
    if any(n in name for n in ("bottomnavigation", "bottomnav", "tabbar", "tablayout")):
        if (
            top >= height * 0.65
            and bottom >= height * 0.85
            and right - left >= width * 0.5
            and bottom - top <= height * 0.3
        ):
            return "bottom_navigation"
    if any(n in name for n in ("toolbar", "appbar", "actionbar", "navigationbar")):
        if top <= height * 0.15 and bottom <= height * 0.3 and right - left >= width * 0.5:
            return "top_toolbar"
    if "navigationrail" in name or str(node.get("role", "")).lower() == "navigation_rail":
        if (
            right - left <= width * 0.3
            and bottom - top >= height * 0.4
            and (left <= width * 0.05 or right >= width * 0.95)
        ):
            return "side_navigation"
    return None


def _canonical(node):
    # Collection order and aggregated ancestor labels are not region identity.
    return {k: v for k, v in node.items() if k not in ("index", "child_count", "childCount")}


def _same_app(node, application):
    """检查节点是否属于当前前台应用；未声明 package 的兼容节点默认放行。"""
    package = node.get("package")
    return not package or package == application


def _bottom_row_boxes(tabs, size):
    """将底部候选控件按垂直对齐行聚类，优先从最靠近底部的行筛选固定控件区外接矩形。

    参数：
        tabs: (node, box) 列表，其中 box 为 (left, top, right, bottom) 像素坐标。
        size: 当前屏幕像素尺寸 (width, height)。

    返回值：
        满足控件数量（2..8）、水平互不重叠、总宽 >= 50% 屏宽且贴近底部（>= 85% 屏高）的
        外接矩形；若无匹配行则返回 None。
    """
    width, height = size
    if not tabs or width <= 0 or height <= 0:
        return None
    # 按底边坐标降序优先聚类最贴近屏幕底缘的行，防止上方悬浮工具条干扰导航栏识别。
    rows: list[list[tuple[int, int, int, int]]] = []
    tolerance = height * 0.025
    for _, box in sorted(tabs, key=lambda item: (-item[1][3], item[1][0])):
        placed = False
        for row in rows:
            row_tops = [b[1] for b in row] + [box[1]]
            if max(row_tops) - min(row_tops) <= tolerance:
                row.append(box)
                placed = True
                break
        if not placed:
            rows.append([box])
    for row in rows:
        if not (2 <= len(row) <= 8):
            continue
        outer = (
            min(b[0] for b in row),
            min(b[1] for b in row),
            max(b[2] for b in row),
            max(b[3] for b in row),
        )
        separated = all(
            a[2] <= b[0] or b[2] <= a[0] for i, a in enumerate(row) for b in row[i + 1 :]
        )
        if separated and outer[2] - outer[0] >= width * 0.5 and outer[3] >= height * 0.85:
            return outer
    return None


def region_blocker(scope, box):
    """检查像素矩形内的交互区域；遮挡、相交或滚动时返回原因，正常返回空串。"""
    box_tuple = tuple(box)
    width, height = scope.image_size
    # Helper 以窗口 Z 序从高到低逐棵输出。只凭数组顺序无法证明一个整屏控件是背景。
    owner = None
    enclosing_root = None
    region_owners = set()
    for node in scope.hierarchy:
        if not isinstance(node, dict):
            continue
        window_id = node.get("window-id", node.get("window_id"))
        if window_id is not None:
            owner = str(window_id)
        if not _visible(node):
            continue
        name = (_class(node) + " " + _identity(node) + " " + str(node.get("role", ""))).lower()
        package = str(node.get("package", ""))
        if (
            _true(node.get("modal"))
            or _true(node.get("is-modal"))
            or any(
                n in name
                for n in ("dialog", "popupwindow", "bottomsheet", "keyboard", "inputmethod")
            )
            or "inputmethod" in package
        ):
            return "region_occluded"
        frame = node_bounds(node)
        if not frame or not _intersects(frame, box_tuple):
            continue
        if package and package != scope.application:
            return "region_occluded"
        if _contains(box_tuple, frame):
            region_owners.add(owner)
        if not _contains(box_tuple, frame) and not _contains(frame, box_tuple):
            return "region_overlap"
        if frame != box_tuple and _contains(frame, box_tuple) and _true(node.get("clickable")):
            # 只接受带窗口根标识的匿名大容器，其后命中的区域节点必须属于同一个窗口。
            is_background_root = (
                window_id is not None
                and enclosing_root is None
                and width > 0
                and height > 0
                and not (
                    node.get("text")
                    or node.get("content-desc")
                    or node.get("content_desc")
                    or node.get("accessibilityText")
                    or _identity(node)
                )
                and frame[2] - frame[0] >= width * 0.75
                and frame[3] - frame[1] >= height * 0.75
            )
            if not is_background_root:
                return "region_occluded"
            enclosing_root = owner
        if _contains(frame, box_tuple) and _true(node.get("scrollable")):
            return "region_not_fixed"
    if enclosing_root is not None and region_owners != {enclosing_root}:
        return "region_occluded"
    return ""


def regions_for_scope(scope):
    if scope.image is None or not scope.hierarchy:
        return []
    nodes = [
        (node, cast(tuple[int, int, int, int] | None, node_bounds(node)))
        for node in scope.hierarchy
        if isinstance(node, dict) and _visible(node)
    ]
    proposals = []
    for node, box in nodes:
        if box and (kind := _kind(node, box, scope.image_size)):
            proposals.append((kind, box, _identity(node) or _class(node) or str(node.get("role"))))
    # Some frameworks expose semantic Tab nodes without a named parent container.
    tabs = [
        (n, b)
        for n, b in nodes
        if b
        and _same_app(n, scope.application)
        and _semantic_tab(n)
        and b[1] >= scope.image_size[1] * 0.7
    ]
    inferred_kind = "bottom_navigation"
    if len(tabs) < 2:
        # Frameworks may expose tabs as ordinary labeled clickable views. The whole
        # separated edge row is verified, never just a guessed bottom-screen crop.
        # 限定同应用且单控件宽度不超过屏宽 60%，排除系统三键导航栏与底部全宽列表项。
        tabs = [
            (n, b)
            for n, b in nodes
            if b
            and _same_app(n, scope.application)
            and _true(n.get("clickable"))
            and (n.get("text") or n.get("content-desc") or n.get("content_desc") or _identity(n))
            and b[1] >= scope.image_size[1] * 0.7
            and b[3] - b[1] <= scope.image_size[1] * 0.15
            and b[2] - b[0] <= scope.image_size[0] * 0.6
        ]
        inferred_kind = "bottom_controls"
    if not any(p[0] == "bottom_navigation" for p in proposals):
        edge_box = _bottom_row_boxes(tabs, scope.image_size)
        if edge_box is not None:
            proposals.append((inferred_kind, edge_box, "observed-edge-row"))
    result = []
    for kind, box, identity in proposals[:16]:
        if region_blocker(scope, box):
            continue
        inside = [n for n, b in nodes if b and b != box and _contains(box, b)]
        controls = [
            n
            for n in inside
            if _true(n.get("clickable")) or _semantic_tab(n) or n.get("role") == "button"
        ]
        if not controls:
            continue
        contained = sorted((_canonical(n) for n, b in nodes if b and _contains(box, b)), key=digest)
        # Do not include whole-screen ancestors' changing text or sibling counts.
        patch = scope.image.crop(box)
        if patch.width < 8 or patch.height < 8 or all(a == b for a, b in patch.getextrema()):
            continue
        key = digest(
            # 旧区域记录无法证明原页面中按钮唯一，跨页匹配时要求使用新守卫重建的记录。
            ["region-v3", scope.application, scope.activity, scope.image_size, kind, identity, box]
        )
        nodes_guard = digest(contained)
        # 对齐 local_guard 的下采样与 4-bit 量化策略，容忍轻微压缩噪点同时保留选中色/角标变化感知。
        sig_width = min(256, patch.width)
        sig_height = max(8, round(patch.height * sig_width / patch.width))
        signature = patch.resize((sig_width, sig_height), Image.Resampling.BOX).point(
            lambda p: p // 16
        )
        pixels_guard = hashlib.sha256(signature.tobytes()).hexdigest()
        guard = digest([nodes_guard, pixels_guard])
        result.append(FixedRegion(kind, box, identity, key, guard, nodes_guard, pixels_guard))
    return result


def region_for_location(scope, location):
    """匹配当前帧包含归一化点击点的固定区域。窗口相交或控件身份重复时放弃跨页复用。"""
    point = location.get("coords")
    if not isinstance(point, list) or len(point) != 2 or cached_target_blocker(scope, location):
        return None
    width, height = scope.image_size
    x, y = point[0] * width / 1000, point[1] * height / 1000
    matches = []
    for region in scope.fixed_regions:
        left, top, right, bottom = region.bounds
        if not (left < x < right and top < y < bottom):
            continue
        bounds = location.get("bounds")
        if bounds:
            if len(bounds) != 4 or not all(type(v) is int for v in bounds):
                continue
            bounds = (
                bounds[0] * width / 1000,
                bounds[1] * height / 1000,
                bounds[2] * width / 1000,
                bounds[3] * height / 1000,
            )
            if not _contains(region.bounds, bounds):
                continue
        targets = [
            n
            for n in scope.hierarchy
            if isinstance(n, dict)
            and _visible(n)
            and (b := node_bounds(n))
            and _contains(region.bounds, b)
            and b != region.bounds
            and b[0] < x < b[2]
            and b[1] < y < b[3]
            and (_true(n.get("clickable")) or _semantic_tab(n) or n.get("role") == "button")
        ]
        if not targets or any(n.get("enabled") in (False, "false") for n in targets):
            continue
        matches.append(region)
    return matches[0] if len(matches) == 1 else None


def region_miss_reason(scope, row):
    import json

    if row.get("activity", "") != scope.activity:
        return "region_activity_changed"
    try:
        bounds = json.loads(row.get("region_bounds") or "[]")
    except (ValueError, TypeError):
        return "region_unavailable"
    current = scope.fixed_regions
    same_kind = [region for region in current if region.kind == row.get("region_kind")]
    if same_kind and all(region.key != row.get("region_key") for region in same_kind):
        return "region_layout_changed"
    if len(bounds) == 4:
        blocker = region_blocker(scope, bounds)
        if blocker:
            return blocker
    for region in current:
        if region.key == row.get("region_key"):
            if row.get("region_nodes") and row["region_nodes"] != region.nodes_guard:
                return "region_nodes_changed"
            if row.get("region_pixels") and row["region_pixels"] != region.pixels_guard:
                return "region_pixels_changed"
            return "region_guard_failed"
    return "region_layout_changed" if current else "region_unavailable"
