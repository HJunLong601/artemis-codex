"""固定区域缓存识别、抗噪复核与安全遮挡拒绝边界的单元测试。"""

from copy import deepcopy
from io import BytesIO
import sqlite3
from types import SimpleNamespace

from PIL import Image, ImageDraw
import pytest

from apps.admin_console.routers.visual_cache_details import read_history
from artemis.clients.accessibility_client import AccessibilityClient
from artemis.utils.ui_filter import filter_ui_hierarchy
from artemis.utils.visual_cache_regions import region_blocker, regions_for_scope
from artemis.utils.visual_location_cache import VisualLocationCache, screen_scope
from third_party.mobile_use.clients.ui_automator_client import parse_hierarchy_xml_to_elements

APP = "com.example.demo"
ACTIVITY = ".MainActivity"
SIZE = (200, 400)
HOME_TARGET = {"coords": [250, 910], "bounds": [0, 880, 500, 950], "description": "首页标签"}


def _build_region_image(*, badge: bool = False, noise: int = 0) -> Image.Image:
    """构造带纹理底部导航栏与主内容区的测试截图。

    参数：
        badge: 是否在底部首页标签右上角绘制高对比度角标红点。
        noise: 对整张图像施加的轻微统一像素偏移量，用于模拟压缩抖动。

    返回值：
        200x400 的 RGB 图像，顶部与中间为主内容区，底部包含系统三键栏与双标签导航栏。
    """
    image = Image.new("RGB", SIZE, (245, 245, 245))
    draw = ImageDraw.Draw(image)
    # 主内容区的动态区域。
    draw.rectangle((16, 40, 184, 220), fill=(220, 232, 248))
    # 底部双标签导航栏（像素 y 范围 352..380）。
    draw.rectangle((0, 352, 200, 380), fill=(250, 250, 250))
    draw.rectangle((20, 358, 44, 374), fill=(32, 96, 200))
    draw.ellipse((140, 358, 164, 374), fill=(90, 90, 90))
    if badge:
        draw.ellipse((46, 354, 58, 366), fill=(220, 20, 20))
    if noise:
        image = image.point(lambda value: max(0, min(255, value + noise)))
    return image


def _build_region_hierarchy(*, list_text: str = "记录 A") -> list[dict]:
    """构造包含背景可点击根视图、底部全宽卡片、应用底栏与系统三键栏的 UI 树。

    参数：
        list_text: 动态列表中第一条全宽卡片的文案，用于模拟页面内容变化。

    返回值：
        贴近真实跨平台框架结构的节点列表。
    """
    return [
        {
            "class": "android.view.View",
            "window-id": "1",
            "window-layer": "0",
            "package": APP,
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [0, 20, 200, 380],
        },
        {
            "class": "android.view.View",
            "package": APP,
            "content-desc": list_text,
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [8, 290, 192, 344],
        },
        {
            "class": "android.widget.ImageView",
            "package": APP,
            "content-desc": "首页",
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [0, 352, 100, 380],
        },
        {
            "class": "android.widget.ImageView",
            "package": APP,
            "content-desc": "我的",
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [100, 352, 200, 380],
        },
        {
            "class": "android.widget.ImageView",
            "package": "org.example.systemnav",
            "resource-id": "org.example.systemnav:id/back",
            "content-desc": "返回",
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [20, 382, 60, 400],
        },
        {
            "class": "android.widget.ImageView",
            "package": "org.example.systemnav",
            "resource-id": "org.example.systemnav:id/home",
            "content-desc": "主屏幕",
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [80, 382, 120, 400],
        },
    ]


def _make_scope(image: Image.Image | None = None, tree: list[dict] | None = None):
    """封装构造固定区域测试用 LocationScope 的辅助函数。

    参数：
        image: 可选自定义截图，默认使用标准底栏测试图。
        tree: 可选自定义 UI 树，默认使用含系统三键与全宽卡片的测试树。

    返回值：
        绑定测试设备与应用信息的 LocationScope 对象。
    """
    buffer = BytesIO()
    (image or _build_region_image()).save(buffer, format="PNG")
    return screen_scope(
        SimpleNamespace(mobile_platform="android", device_id="test-phone", device_name="test"),
        APP,
        buffer.getvalue(),
        _build_region_hierarchy() if tree is None else tree,
        SIZE,
        activity=ACTIVITY,
    )


def _read_cache_history(cache: VisualLocationCache) -> dict:
    """读取缓存库累计统计信息。

    参数：
        cache: 目标 VisualLocationCache 实例。

    返回值：
        read_history 解析后的统计字典。
    """
    with sqlite3.connect(cache.path) as db:
        return read_history(db)


@pytest.mark.parametrize(
    "foreground",
    [
        '<node class="android.view.View" clickable="true" bounds="[0,0][200,400]" window-id="2" window-layer="5"/>',
        '<node class="android.app.Dialog" bounds="[0,0][0,0]" window-id="2" window-layer="5"/>',
    ],
)
@pytest.mark.parametrize("root_visible", ["true", "false"])
def test_android_window_guards_survive_hierarchy_filtering(tmp_path, foreground, root_visible):
    """经过 Android 实际 XML 解析和默认层级裁剪，遮罩与零面积弹窗仍禁止跨页及整页命中。"""
    content = (
        f'<node class="android.widget.FrameLayout" bounds="[0,0][200,400]" window-id="1" window-layer="0" visible-to-user="{root_visible}">'
        '<node text="Left" clickable="true" bounds="[0,352][100,380]"/>'
        '<node text="Right" clickable="true" bounds="[100,352][200,380]"/></node>'
    )

    def observe(top_window):
        """按前景窗口先于应用窗口的 Helper 顺序创建缓存实际接收的过滤后观测。"""
        tree = parse_hierarchy_xml_to_elements(f"<hierarchy>{top_window}{content}</hierarchy>")
        return _make_scope(tree=filter_ui_hierarchy(tree, screen_width=200, screen_height=400))

    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original, blocked = observe(""), observe(foreground)
    cache.put(original, "left tab", "flash", HOME_TARGET)
    assert cache.get(original, "left tab", "flash") == HOME_TARGET
    assert cache.get(blocked, "left tab", "flash") is None
    cache.put(blocked, "left tab", "flash", HOME_TARGET)
    assert cache.get(blocked, "left tab", "flash") is None


def test_json_fallback_without_all_window_roots_cannot_reuse_coordinates(tmp_path):
    """Helper 只返回 JSON 时可能只保留前景根和背景标签；窗口数不符时保留定位元素、拒绝缓存。"""
    tree = [
        {"window_id": 2, "window_layer": 5, "clickable": True, "bounds": "[0,0][200,400]"},
        {"text": "Left", "clickable": True, "bounds": "[0,352][100,380]"},
        {"text": "Right", "clickable": True, "bounds": "[100,352][200,380]"},
    ]
    _, nodes = AccessibilityClient._elements_from_dump({"window_count": 2, "elements": tree})
    filtered = filter_ui_hierarchy(nodes, screen_width=200, screen_height=400)
    assert [node["text"] for node in filtered if node.get("text")] == ["Left", "Right"]
    blocked = _make_scope(tree=filtered)
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    cache.put(blocked, "left tab", "flash", HOME_TARGET)
    assert cache.get(blocked, "left tab", "flash") is None


def test_bottom_controls_exclude_system_bar_and_full_width_cards_and_hit_across_list_changes(
    tmp_path,
):
    """验证存在系统三键导航栏、底部全宽列表卡片及无标签可点击根视图时，固定底栏仍可被识别并命中。

    前置条件：页面底部同时包含系统三键栏、应用全宽列表卡片和底部双 Tab，且外层存在全屏无标签可点击根视图。
    关键行为：写入首页 Tab 位置后，修改主内容区像素与列表卡片文案/结构并重新查缓存。
    预期结果：regions_for_scope 识别出 bottom_controls 区域，跨页面变化查询返回 region_hit 且命中计数为 1。
    """
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = _make_scope()
    assert len(original.fixed_regions) == 1
    assert original.fixed_regions[0].kind == "bottom_controls"
    assert original.fixed_regions[0].bounds == (0, 352, 200, 380)

    cache.put(original, "首页标签", "flash", HOME_TARGET)

    changed_img = _build_region_image()
    ImageDraw.Draw(changed_img).rectangle((24, 60, 160, 180), fill=(120, 40, 180))
    changed_tree = _build_region_hierarchy(list_text="记录 B（已更新）")
    changed_tree.append(
        {
            "class": "android.view.View",
            "package": APP,
            "content-desc": "新增列表项",
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [8, 220, 192, 280],
        }
    )
    current = _make_scope(image=changed_img, tree=changed_tree)
    assert current.page_key != original.page_key
    assert current.structure_key != original.structure_key

    assert cache.get(current, "首页标签", "flash") == HOME_TARGET
    assert _read_cache_history(cache)["metrics"]["region_hit"]["count"] == 1


def test_region_tolerates_minor_compression_noise_but_rejects_badge_change(tmp_path):
    """验证固定区域像素签名可容忍轻微压缩噪点，但对真实角标/像素变化严格拒绝复用。

    前置条件：已缓存正常底栏的首页标签位置。
    关键行为：先使用整体像素 +1 偏移的截图查询，再使用新增红色角标的截图查询。
    预期结果：轻微噪声命中 region_hit；新增角标触发 miss 并记录 region_pixels_changed。
    """
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = _make_scope()
    cache.put(original, "首页标签", "flash", HOME_TARGET)

    noisy_tree = _build_region_hierarchy(list_text="轻微压缩帧") + [
        {
            "class": "android.view.View",
            "package": APP,
            "content-desc": "列表结构变更项",
            "clickable": "true",
            "enabled": "true",
            "visible-to-user": "true",
            "bounds": [8, 220, 192, 280],
        }
    ]
    noisy_scope = _make_scope(image=_build_region_image(noise=1), tree=noisy_tree)
    assert noisy_scope.structure_key != original.structure_key
    assert cache.get(noisy_scope, "首页标签", "flash") == HOME_TARGET

    badge_scope = _make_scope(image=_build_region_image(badge=True), tree=noisy_tree)
    assert cache.get(badge_scope, "首页标签", "flash") is None
    stats = _read_cache_history(cache)
    assert stats["metrics"]["region_hit"]["count"] == 1
    assert stats["misses"]["region_pixels_changed"] == 1


@pytest.mark.parametrize(
    "blocker_kind",
    [
        "foreground_scrim",
        "foreground_window",
        "unknown_parent",
        "labeled_root",
        "dialog",
        "keyboard",
        "scrollable",
        "foreign",
    ],
)
def test_region_blocker_rejects_foreground_overlays_modals_and_scrollable_ancestors(
    tmp_path, blocker_kind
):
    """验证前景可点击遮罩、带标签根层、弹窗、键盘、可滚动祖先与外部窗口均会安全阻断区域复用。

    前置条件：已缓存无遮挡底栏上的首页标签位置。
    关键行为：在对应层级位置注入不同类型的遮挡或滚动干扰节点后查询缓存。
    预期结果：所有干扰场景均被拒绝命中，且命中计数保持为 0。
    """
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = _make_scope()
    cache.put(original, "首页标签", "flash", HOME_TARGET)

    tree = deepcopy(_build_region_hierarchy(list_text="干扰测试"))
    if blocker_kind == "foreground_scrim":
        # 置于底栏节点之后的前景可点击层必须视作遮罩。
        tree.append(
            {
                "class": "android.view.View",
                "package": APP,
                "clickable": "true",
                "enabled": "true",
                "visible-to-user": "true",
                "bounds": [0, 20, 200, 380],
            }
        )
    elif blocker_kind == "foreground_window":
        # Helper 先输出高层窗口。透明层即使不改变任何像素，仍拦截底栏触摸。
        tree.insert(0, {**tree[0], "window-id": "2", "window-layer": "1"})
    elif blocker_kind == "unknown_parent":
        # 扁平树无窗口归属，数组中出现在前面的可点击层也可能是遮罩。
        tree[0].pop("window-id")
        tree[0].pop("window-layer")
    elif blocker_kind == "labeled_root":
        tree[0]["content-desc"] = "遮罩层"
    elif blocker_kind == "dialog":
        tree.append({"class": "android.app.Dialog", "package": APP, "bounds": [20, 100, 180, 240]})
    elif blocker_kind == "keyboard":
        tree.append(
            {"class": "InputMethod", "package": "com.example.ime", "bounds": [0, 240, 200, 400]}
        )
    elif blocker_kind == "scrollable":
        tree[0]["scrollable"] = "true"
    else:
        tree.append(
            {"class": "android.view.View", "package": "other.app", "bounds": [0, 340, 200, 380]}
        )

    blocked = _make_scope(tree=tree)
    assert region_blocker(blocked, (0, 352, 200, 380)) != ""
    assert cache.get(blocked, "首页标签", "flash") is None
    assert _read_cache_history(cache)["hits"] == 0
