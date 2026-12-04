"""XML first, then persistent locations, then visual inference; never cached actions."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw
import pytest

from artemis.agents.explorer.explorer import Explorer
from artemis.graph.state import State
import artemis.agents.object_detector.object_detector as detector


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTEMIS_VISUAL_LOCATION_CACHE", "1")
    monkeypatch.setattr("artemis.config.paths.get_env_file", lambda: tmp_path / ".env")
    path = tmp_path / "screen.png"
    Image.new("RGB", (100, 200), "white").save(path)
    state = State.initial("Open the verified settings screen")
    state.latest_screenshot = str(path)
    state.latest_ui_hierarchy = [{"text": "Settings", "bounds": "[10,20][40,60]"}]
    ctx = SimpleNamespace(
        device=SimpleNamespace(
            mobile_platform="android",
            device_id="phone-a",
            device_width=100,
            device_height=200,
            device_name="test phone",
        ),
        llm_config=SimpleNamespace(explorer=SimpleNamespace(model="gpt-6.1-sol")),
        agent_config=None,
        execution_setup=None,
        data_engine=None,
    )
    driver = SimpleNamespace(
        get_current_app=AsyncMock(return_value=("org.example.settings", ".MainSettings"))
    )
    monkeypatch.setattr("artemis.drivers.factory.get_driver", lambda _: driver)
    monkeypatch.setattr(Explorer, "_resolve_image_record", lambda *_: (None, None))
    monkeypatch.setattr(detector, "get_llm", lambda *_, **__: object())

    async def detected(*args, label, **kwargs):
        return [{"label": label, "point": [700, 300]}]  # Model uses y,x; cache must preserve x,y.

    inference = AsyncMock(side_effect=detected)
    monkeypatch.setattr(detector, "_detect_single_label", inference)
    return ctx, state, driver, inference


async def run(ctx, state, query="gear icon", feedback="", version="flash"):
    return json.loads(
        await Explorer(ctx).run(query, feedback, state.latest_screenshot, state, version=version)
    )


@pytest.mark.asyncio
async def test_xml_first_never_queries_the_cache_device_or_visual_model(environment):
    ctx, state, driver, inference = environment
    result = await run(ctx, state, query="Settings")
    assert result["candidates"][0]["source"] == "xml"
    driver.get_current_app.assert_not_awaited()
    inference.assert_not_awaited()


@pytest.mark.asyncio
async def test_flash_reuses_positions_across_new_explorers_without_another_model_call(environment):
    ctx, state, _, inference = environment
    first = await run(ctx, state)
    second = await run(ctx, state)
    assert first["candidates"][0]["coords"] == [300, 700]
    assert second["candidates"] == first["candidates"]
    assert second["location_cache_hits"] == 1
    inference.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_xml_and_multi_target_cache_hits_skip_only_resolved_targets(environment):
    ctx, state, _, inference = environment
    await run(ctx, state, query="gear icon | blue icon")
    assert inference.await_count == 2
    result = await run(ctx, state, query="Settings | gear icon | blue icon | red icon")
    assert result["location_cache_hits"] == 2
    assert len(result["candidates"]) == 4
    assert inference.await_count == 3  # Only red icon reached visual inference.


@pytest.mark.asyncio
async def test_tree_pixels_application_and_device_changes_each_require_new_inference(environment):
    ctx, state, driver, inference = environment
    await run(ctx, state)
    state.latest_ui_hierarchy[0]["text"] = "Changed settings"
    await run(ctx, state)
    image = Image.open(state.latest_screenshot).convert("RGB")
    image.putpixel((50, 100), (254, 255, 255))
    image.save(state.latest_screenshot)
    await run(ctx, state)
    driver.get_current_app.return_value = ("test.application", ".Main")
    await run(ctx, state)
    ctx.device.device_id = "phone-b"
    await run(ctx, state)
    assert inference.await_count == 5


@pytest.mark.asyncio
async def test_correction_bypasses_and_invalidates_previously_cached_location(environment):
    ctx, state, _, inference = environment
    await run(ctx, state)
    await run(ctx, state, feedback="Wrong button; locate again")
    await run(ctx, state)
    assert inference.await_count == 3


@pytest.mark.asyncio
async def test_failed_execution_incident_bypasses_cache_until_resolved(environment):
    ctx, state, _, inference = environment
    await run(ctx, state)
    state.open_incident = {"category": "execution_failed"}
    await run(ctx, state)
    state.open_incident = None
    await run(ctx, state)
    assert inference.await_count == 3


@pytest.mark.asyncio
async def test_historical_screenshot_never_borrows_current_device_cache(environment, tmp_path):
    ctx, state, _, inference = environment
    old = str(tmp_path / "old.png")
    Image.new("RGB", (100, 200), "white").save(old)
    await Explorer(ctx).run("gear icon", "", old, state, version="flash")
    await Explorer(ctx).run("gear icon", "", old, state, version="flash")
    assert inference.await_count == 2


@pytest.mark.asyncio
async def test_disabled_unknown_device_and_unavailable_package_each_bypass_cache(
    environment, monkeypatch
):
    ctx, state, driver, inference = environment
    monkeypatch.setenv("ARTEMIS_VISUAL_LOCATION_CACHE", "0")
    await run(ctx, state)
    await run(ctx, state)
    monkeypatch.setenv("ARTEMIS_VISUAL_LOCATION_CACHE", "1")
    ctx.device.device_id = "default-device"
    await run(ctx, state)
    await run(ctx, state)
    ctx.device.device_id = "phone-a"
    driver.get_current_app.return_value = (None, None)
    await run(ctx, state)
    await run(ctx, state)
    assert inference.await_count == 6


@pytest.mark.asyncio
async def test_pro_hit_skips_both_image_ocr_and_the_reasoning_loop(environment, monkeypatch):
    ctx, state, _, _ = environment
    engine = AsyncMock(
        return_value=json.dumps(
            {"candidates": [{"coords": [300, 700], "description": "gear"}], "fallback_message": ""}
        )
    )
    ocr = AsyncMock(return_value=state.latest_ui_hierarchy)
    monkeypatch.setattr(Explorer, "_run_loop", engine)
    monkeypatch.setattr(Explorer, "_load_ocr_screen", ocr)
    await run(ctx, state, version="pro")
    second = await run(ctx, state, version="pro")
    assert second["location_cache_hits"] == 1
    engine.assert_awaited_once()
    ocr.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidates", [[], [{"coords": [-1, -1]}], [{"coords": [300, 700]}, {"coords": [400, 700]}]]
)
async def test_missing_invalid_and_ambiguous_answers_never_enter_cache(
    environment, monkeypatch, candidates
):
    ctx, state, _, _ = environment
    engine = AsyncMock(return_value=json.dumps({"candidates": candidates, "fallback_message": ""}))
    monkeypatch.setattr(Explorer, "_run_loop", engine)
    await run(ctx, state, version="pro")
    await run(ctx, state, version="pro")
    assert engine.await_count == 2


@pytest.mark.asyncio
async def test_direct_detector_tool_retains_xml_before_cache_or_model(environment):
    ctx, state, driver, inference = environment
    answer = await detector._run_object_detection(
        ctx, state.latest_screenshot, ["Settings"], state=state
    )
    assert answer["detected"][0]["source"] == "xml"
    driver.get_current_app.assert_not_awaited()
    inference.assert_not_awaited()


@pytest.mark.asyncio
async def test_jsonc_task_capacity_controls_real_routing_eviction(environment):
    from artemis.config import AgentGlobalConfig

    ctx, state, _, inference = environment
    ctx.agent_config = AgentGlobalConfig.model_validate(
        {"visual_location_cache": {"capacity_per_device": 2}}
    )
    await run(ctx, state, query="gear icon | blue icon")
    await run(ctx, state, query="gear icon")  # Promote gear, so blue is evicted next.
    await run(ctx, state, query="red icon")
    await run(ctx, state, query="gear icon")
    assert inference.await_count == 3
    await run(ctx, state, query="blue icon")
    assert inference.await_count == 4


@pytest.mark.asyncio
async def test_jsonc_disable_cannot_be_reenabled_by_legacy_environment_switch(
    environment, monkeypatch
):
    from artemis.config import AgentGlobalConfig

    ctx, state, driver, inference = environment
    monkeypatch.setenv("ARTEMIS_VISUAL_LOCATION_CACHE", "1")
    ctx.agent_config = AgentGlobalConfig.model_validate(
        {"visual_location_cache": {"enabled": False}}
    )
    await run(ctx, state)
    await run(ctx, state)
    assert inference.await_count == 2
    driver.get_current_app.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_clock_hit_but_popup_and_target_move_miss(environment):
    """用公开的状态栏控件类型验证时间变化可复用，弹窗出现或移动则需要重新定位。"""
    ctx, state, _, inference = environment
    ctx.device.mobile_platform = "ios"
    state.latest_ui_hierarchy.append(
        {"class": "XCUIElementTypeStatusBar", "text": "10:00", "bounds": "[0,0][100,10]"}
    )
    await run(ctx, state)
    image = Image.new("RGB", (100, 200), "white")
    image.paste("black", (0, 0, 100, 10))
    image.save(state.latest_screenshot)
    state.latest_ui_hierarchy[-1]["text"] = "10:01"
    assert (await run(ctx, state))["location_cache_hits"] == 1
    inference.assert_awaited_once()
    state.latest_ui_hierarchy.append({"text": "Dialog", "bounds": "[10,60][90,180]"})
    await run(ctx, state)
    assert inference.await_count == 2
    state.latest_ui_hierarchy[-1]["bounds"] = "[10,80][90,190]"
    await run(ctx, state)
    assert inference.await_count == 3


@pytest.mark.asyncio
async def test_native_bounds_probe_failure_keeps_strict_guard(environment):
    ctx, state, driver, inference = environment
    driver.get_status_bar_bounds = AsyncMock(return_value=(0, 0, 100, 10))
    await run(ctx, state)
    image = Image.new("RGB", (100, 200), "white")
    image.paste("black", (0, 0, 100, 10))
    image.save(state.latest_screenshot)
    assert (await run(ctx, state))["location_cache_hits"] == 1
    driver.get_status_bar_bounds.side_effect = RuntimeError("Insets unavailable")
    await run(ctx, state)
    assert inference.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", [None, "", ".OtherScreen"])
async def test_unknown_or_changed_activity_never_reuses_android_location(environment, activity):
    ctx, state, driver, inference = environment
    await run(ctx, state)
    driver.get_current_app.return_value = ("org.example.settings", activity)
    result = await run(ctx, state)
    assert result.get("location_cache_hits", 0) == 0
    assert inference.await_count == 2


@pytest.mark.asyncio
async def test_flash_on_demand_write_infers_bounds_and_hits_after_remote_ui_change(
    environment, monkeypatch
):
    """验证 batch_prefetch=False 下 Flash 按需定位自动推断控件边界并在页面局部未变时触发元素级命中。

    前置条件：关闭批量预取，页面中在 [20, 120, 40, 160] 位置存在带纹理的可点击图标节点，
    目标以外区域包含一条列表文案节点。
    关键行为：首次 Flash 定位图标写入缓存，随后修改远端列表文案与无关像素使整页 page_key 变化，
    再次以相同查询运行 Flash 定位。
    预期结果：第二次调用跳过视觉模型直接命中（location_cache_hits == 1），且 inference 仅被调用一次。
    """
    from artemis.config import AgentGlobalConfig

    ctx, state, driver, inference = environment
    # 使用虚构包名，测试数据不依赖设备实际安装的应用。
    driver.get_current_app.return_value = ("org.example.fixture", ".FixturePage")
    ctx.agent_config = AgentGlobalConfig.model_validate(
        {"visual_location_cache": {"enabled": True, "batch_prefetch": False}}
    )
    image = Image.new("RGB", (100, 200), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 120, 39, 159), fill=(30, 90, 210))
    draw.ellipse((25, 132, 35, 148), fill=(250, 200, 40))
    image.save(state.latest_screenshot)

    state.latest_ui_hierarchy = [
        {
            "resource-id": "org.example.fixture:id/gear",
            "content-desc": "",
            "clickable": True,
            "enabled": True,
            "visible": True,
            "package": "org.example.fixture",
            "bounds": "[20,120][40,160]",
        },
        {
            "text": "Remote Item 1",
            "clickable": False,
            "enabled": True,
            "visible": True,
            "package": "org.example.fixture",
            "bounds": "[10,20][90,60]",
        },
    ]

    first = await run(ctx, state, query="gear icon")
    assert first["candidates"][0]["coords"] == [300, 700]
    assert inference.await_count == 1

    # 仅修改远端列表文字与远端像素，目标按钮与周边局部区域保持不变。
    updated_image = image.copy()
    ImageDraw.Draw(updated_image).rectangle((12, 22, 80, 50), fill=(180, 200, 220))
    updated_image.save(state.latest_screenshot)
    state.latest_ui_hierarchy[1]["text"] = "Remote Item 2"
    state.latest_ui_hierarchy.append(
        {
            "text": "Extra Row",
            "clickable": False,
            "enabled": True,
            "visible": True,
            "package": "org.example.fixture",
            "bounds": "[10,65][90,95]",
        }
    )

    second = await run(ctx, state, query="gear icon")
    assert second["location_cache_hits"] == 1
    assert second["candidates"][0]["coords"] == [300, 700]
    assert inference.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["flash", "pro"])
async def test_row_menu_follows_named_item_after_reordering(environment, monkeypatch, version):
    """两行使用相同菜单按钮。交换行名后两种定位入口都应重新推理，再次读同一帧则可命中。"""
    ctx, state, _, flash_model = environment
    query = "menu for Alpha"
    # 两个按钮的像素、文案和资源 ID 都相同，行名称位于按钮的局部裁剪以外。
    image = Image.new("RGB", (100, 200), "white")
    tree = []
    for y, name in ((60, "Alpha"), (120, "Beta")):
        ImageDraw.Draw(image).text((2, y), name, fill="black")
        ImageDraw.Draw(image).rectangle((80, y, 99, y + 20), fill="blue")
        tree.extend(
            [
                {"text": name, "bounds": f"[2,{y}][45,{y + 20}]"},
                {
                    "content-desc": "More",
                    "resource-id": "org.example.fixture:id/menu",
                    "clickable": True,
                    "bounds": f"[80,{y}][100,{y + 20}]",
                },
            ]
        )
    image.save(state.latest_screenshot)
    state.latest_ui_hierarchy = tree
    if version == "flash":
        flash_model.side_effect = [
            [{"label": query, "point": [350, 900]}],
            [{"label": query, "point": [650, 900]}],
        ]
        model = flash_model
    else:
        model = AsyncMock(
            side_effect=[
                json.dumps({"candidates": [{"description": query, "coords": [900, y]}]})
                for y in (350, 650)
            ]
        )
        monkeypatch.setattr(Explorer, "_run_loop", model)
        monkeypatch.setattr(Explorer, "_load_ocr_screen", AsyncMock(return_value=tree))
    assert (await run(ctx, state, query=query, version=version))["candidates"][0]["coords"] == [
        900,
        350,
    ]
    tree[0]["text"], tree[2]["text"] = tree[2]["text"], tree[0]["text"]
    for row, y in ((tree[0], 60), (tree[2], 120)):
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, y, 50, y + 20), fill="white")
        draw.text((2, y), row["text"], fill="black")
    image.save(state.latest_screenshot)
    second = await run(ctx, state, query=query, version=version)
    assert second.get("location_cache_hits", 0) == 0
    assert second["candidates"][0]["coords"] == [900, 650]
    assert (await run(ctx, state, query=query, version=version))["location_cache_hits"] == 1
    assert model.await_count == 2
