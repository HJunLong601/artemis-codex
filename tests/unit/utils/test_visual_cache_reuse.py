"""Cache reuse and durable counters: positive paths paired with refusal cases."""

from copy import deepcopy
from io import BytesIO
import sqlite3
from types import SimpleNamespace

from PIL import Image, ImageDraw
import pytest

from apps.admin_console.routers.visual_cache_details import read_history
from artemis.utils.visual_cache_guards import infer_live_bounds, structure_key
from artemis.utils.visual_location_cache import VisualLocationCache, screen_scope


APP = "org.example.settings"
TARGET = {"coords": [400, 500], "bounds": [200, 400, 600, 600], "description": "sun icon"}


def frame(*, tree=None, image=None, activity=".MainSettings", device="phone", app=APP):
    # A textured control is required for local evidence; a blank crop is unsafe.
    if image is None:
        image = Image.new("RGB", (100, 200), (240, 240, 240))
        draw = ImageDraw.Draw(image)
        draw.rectangle((20, 80, 59, 119), fill=(240, 176, 16))
        draw.ellipse((30, 90, 49, 109), fill=(16, 64, 144))
    if tree is None:
        tree = [
            {
                "resource-id": "settings:id/sun",
                "text": "Display",
                "bounds": [20, 80, 60, 120],
                "clickable": True,
                "enabled": True,
                "visible": True,
                "package": app,
            },
            {
                "text": "Remote label",
                "accessibilityText": "Remote label",
                "bounds": [80, 20, 100, 40],
            },
        ]
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return screen_scope(
        SimpleNamespace(mobile_platform="android", device_id=device, device_name="test phone"),
        app,
        buffer.getvalue(),
        tree,
        image.size,
        activity=activity,
    )


def history(cache):
    with sqlite3.connect(cache.path) as db:
        return read_history(db)


def test_remote_label_and_accessibility_label_change_reuses_local_control(tmp_path):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)
    tree = deepcopy(original.hierarchy)
    tree[-1].update(text="Updated elsewhere", accessibilityText="Updated elsewhere")
    current = frame(tree=tree)
    assert current.page_key != original.page_key
    assert current.structure_key == original.structure_key
    assert cache.get(current, "sun", "flash") == TARGET
    assert history(cache)["metrics"]["local_hit"]["count"] == 1


def test_remote_structure_change_reuses_only_a_unique_live_clickable_target(tmp_path):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)
    tree = deepcopy(original.hierarchy) + [{"text": "New row", "bounds": [80, 50, 100, 70]}]
    current = frame(tree=tree)
    assert current.structure_key != original.structure_key
    assert cache.get(current, "sun", "flash") == TARGET
    assert history(cache)["metrics"]["local_hit"]["count"] == 1


def test_minor_intensity_noise_preserves_local_evidence(tmp_path):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)
    noisy = frame(image=original.image.point(lambda value: min(255, value + 1)))
    assert noisy.page_key != original.page_key
    assert cache.get(noisy, "sun", "flash") == TARGET
    assert history(cache)["metrics"]["local_hit"]["count"] == 1


def test_other_activities_cannot_exhaust_the_local_candidate_budget(tmp_path):
    from dataclasses import replace

    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)
    # More recent snapshots of another Activity used to consume the entire limit.
    for number in range(257):
        cache.put(
            replace(original, activity=".Other", page_key=f"other-{number}"), "sun", "flash", TARGET
        )
    tree = deepcopy(original.hierarchy) + [{"text": "New row", "bounds": [80, 50, 100, 70]}]
    current = frame(tree=tree)
    assert cache.get(current, "sun", "flash") == TARGET


@pytest.mark.parametrize("blank", [True, False])
def test_blank_patch_or_unbounded_point_cannot_authorize_cross_snapshot_reuse(tmp_path, blank):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    image = Image.new("RGB", (100, 200), "white") if blank else None
    original = frame(image=image)
    value = TARGET if blank else {"coords": TARGET["coords"], "description": "sun"}
    cache.put(original, "sun", "flash", value)
    tree = deepcopy(original.hierarchy)
    tree[-1]["text"] = "Changed elsewhere"
    assert cache.get(frame(tree=tree, image=original.image), "sun", "flash") is None


@pytest.mark.parametrize(
    "change",
    [
        "label",
        "disabled",
        "hidden",
        "moved",
        "pixels",
        "modal",
        "keyboard",
        "foreign_window",
        "duplicate_target",
    ],
)
def test_changed_or_occluded_target_is_not_reused(tmp_path, change):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)
    tree = deepcopy(original.hierarchy)
    image = original.image.copy()
    if change == "label":
        tree[0]["text"] = "Other action"
    elif change == "disabled":
        tree[0]["enabled"] = False
    elif change == "hidden":
        tree[0]["visible"] = False
    elif change == "moved":
        tree[0]["bounds"] = [30, 90, 70, 130]
    elif change == "pixels":
        ImageDraw.Draw(image).rectangle((20, 80, 59, 119), fill="black")
    elif change in {"modal", "keyboard"}:
        tree.append(
            {
                "class": "Dialog" if change == "modal" else "InputMethod",
                "bounds": [80, 150, 100, 190],
            }
        )
    elif change == "foreign_window":
        tree.append({"package": "other.app", "bounds": [0, 0, 100, 200]})
    else:
        tree.append(deepcopy(tree[0]))
    assert cache.get(frame(tree=tree, image=image), "sun", "flash") is None
    assert history(cache)["hits"] == 0


@pytest.mark.parametrize(
    "kwargs", [{"activity": ".Display"}, {"device": "other-phone"}, {"app": "other.app"}]
)
def test_identical_content_never_crosses_device_application_or_activity(tmp_path, kwargs):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)
    assert (
        cache.get(frame(tree=original.hierarchy, image=original.image, **kwargs), "sun", "flash")
        is None
    )


def test_point_query_inherits_unique_inventory_bounds_without_duplicate_position(tmp_path):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put_page_elements(
        original, [{**TARGET, "label": "Display", "kind": "button", "aliases": ["display sun"]}]
    )
    cache.put(
        original, "yellow sun", "flash", {"coords": TARGET["coords"], "description": "yellow sun"}
    )
    tree = deepcopy(original.hierarchy) + [{"text": "New row", "bounds": [80, 50, 100, 70]}]
    value = cache.get(frame(tree=tree), "yellow sun", "flash")
    assert value["bounds"] == TARGET["bounds"]
    assert value["coords"] == TARGET["coords"]
    assert sum(row["positions"] for row in cache.summary()) == 1


def test_durable_hit_and_miss_counts_survive_reopen_and_correction(tmp_path):
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    assert cache.get(original, "sun", "flash") is None
    cache.put(original, "sun", "flash", TARGET)
    reopened = VisualLocationCache(cache.path)
    assert reopened.get(original, "sun", "flash") == TARGET
    assert reopened.get(original, "sun", "flash") == TARGET
    reopened.invalidate(original, "sun", "flash")
    assert reopened.get(reopened.bind_scope(original), "sun", "flash") is None
    stats = history(reopened)
    assert (stats["queries"], stats["hits"], stats["hit_rate"]) == (4, 2, 0.5)
    assert stats["metrics"]["exact_hit"]["count"] == 2
    assert stats["misses"]["page_missing"] == 2
    assert stats["metrics"]["corrections"]["count"] == 1
    assert reopened.summary() == []


def test_structure_key_ignores_zero_area_nodes_but_rejects_empty_or_non_dict_trees(tmp_path):
    """验证包含零面积装饰节点的 UI 树仍能生成结构键并触发局部命中，而全无界或非法树返回空串。

    前置条件：基准页面与目标按钮带有纹理与有效边界，后续页面混入零面积与无边界装饰节点。
    关键行为：分别写入带有效边界的页面并对比结构键，同时校验全无界树和非法节点树。
    预期结果：零面积节点不影响 local_hit；无有效节点或包含非 dict 元素的树返回空 structure_key。
    """
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    cache.put(original, "sun", "flash", TARGET)

    tree_with_zero_node = deepcopy(original.hierarchy) + [
        {"text": "Hidden spacer", "bounds": [0, 0, 0, 0]},
        {"text": "Remote label", "bounds": None},
        {
            "class": "android.widget.Button",
            "resource-id": "org.example.fixture:id/OpenDialogButton",
            "bounds": None,
        },
    ]
    tree_with_zero_node[1].update(text="Updated elsewhere", accessibilityText="Updated elsewhere")
    current = frame(tree=tree_with_zero_node)
    assert current.structure_key == original.structure_key
    assert cache.get(current, "sun", "flash") == TARGET
    assert history(cache)["metrics"]["local_hit"]["count"] == 1

    assert structure_key(APP, ".MainSettings", (100, 200), [{"bounds": [0, 0, 0, 0]}]) == ""
    assert structure_key(APP, ".MainSettings", (100, 200), ["not-a-dict"]) == ""


@pytest.mark.parametrize(
    "marker",
    [
        {"class": "android.app.Dialog", "bounds": [0, 0, 0, 0]},
        {"modal": True},
        {"role": "keyboard"},
    ],
)
def test_visible_unbounded_modal_blocks_current_and_persisted_exact_hits(tmp_path, marker):
    """无有效边界的模态节点也会拦截触摸。验证同结构复用、以及重开数据库后的整页命中。"""
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    original = frame()
    blocked = frame(tree=[*original.hierarchy, marker])
    cache.put(original, "sun", "flash", TARGET)
    assert cache.get(blocked, "sun", "flash") is None
    cache.put(blocked, "sun", "flash", TARGET)
    assert VisualLocationCache(cache.path).get(blocked, "sun", "flash") is None


def test_single_visible_menu_in_scrollable_list_needs_its_own_page(tmp_path):
    """滚动后仍可能只看见一个同款菜单。行名变化时重新定位，原始页面仍可精确命中。"""
    tree = [
        {"class": "ListView", "scrollable": True, "bounds": [0, 0, 100, 200]},
        *frame().hierarchy,
    ]
    original = frame(tree=tree)
    cache = VisualLocationCache(tmp_path / "cache.sqlite3")
    cache.put(original, "menu for first item", "flash", TARGET)
    assert cache.get(original, "menu for first item", "flash") == TARGET
    changed = deepcopy(tree)
    changed[-1]["text"] = "Different item"
    assert cache.get(frame(tree=changed), "menu for first item", "flash") is None


def test_infer_live_bounds_selects_unique_or_nested_target_and_rejects_ambiguity():
    """验证 infer_live_bounds 在单目标、整屏根包装及严格父子嵌套下正确返回边界，并在重叠歧义/遮挡/空白区拒绝。

    前置条件：构造包含整屏可点根层、目标按钮及测试图像（含纹理与空白区域）的 LocationScope。
    关键行为：分别传入命中唯一按钮、嵌套父子按钮、并列重叠按钮、外部窗口与空白区域的点击坐标。
    预期结果：唯一/嵌套场景返回对齐控件的内敛归一化 bounds；并列重叠、外部窗口或空白区返回 None。
    """
    # 1. 存在整屏可点根容器 + 内部唯一可点击按钮。
    tree_with_root = [
        {
            "bounds": [0, 0, 100, 200],
            "clickable": True,
            "enabled": True,
            "visible": True,
            "package": APP,
        },
        *frame().hierarchy,
    ]
    scoped = frame(tree=tree_with_root)
    assert infer_live_bounds(scoped, [400, 500]) == [200, 400, 600, 600]

    # 2. 严格嵌套父子可点击容器，应返回最内层控件边界。
    nested_tree = [
        {
            "bounds": [10, 70, 70, 130],
            "clickable": True,
            "enabled": True,
            "visible": True,
            "package": APP,
        },
        *frame().hierarchy,
    ]
    assert infer_live_bounds(frame(tree=nested_tree), [400, 500]) == [200, 400, 600, 600]

    # 3. 互相交叉的并列重叠可点击兄弟节点，拒绝猜测边界。
    overlapping_tree = [
        *frame().hierarchy,
        {
            "bounds": [30, 80, 80, 120],
            "clickable": True,
            "enabled": True,
            "visible": True,
            "package": APP,
        },
    ]
    assert infer_live_bounds(frame(tree=overlapping_tree), [400, 500]) is None

    # 4. 外部应用窗口或纯空白区域，返回 None。
    foreign_tree = [{"bounds": [20, 80, 60, 120], "clickable": True, "package": "other.app"}]
    assert infer_live_bounds(frame(tree=foreign_tree), [400, 500]) is None
    blank_image = Image.new("RGB", (100, 200), (240, 240, 240))
    assert infer_live_bounds(frame(image=blank_image), [400, 500]) is None
