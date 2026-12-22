"""多结构骨架的回归测试：结构选择、构图预留、四结构渲染、信息带安全高度。"""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from wh_local.modules.product_processing.domain.html_composer import build_skeleton_html, build_studio_html
from wh_local.modules.product_processing.domain.layout_variants import (
    SKELETONS,
    STUDIO_BACKDROPS,
    STUDIO_LAYOUTS,
    pick_variant,
    studio_backdrop,
    studio_layout,
    variant_order,
)
from wh_local.modules.product_processing.domain.marketing_gen import build_prompt
from wh_local.modules.product_processing.domain.premium_composer import (
    content_bottom_ratio,
    resolve_band_ratio,
)


def _photo(product_top: float = 0.2, product_bottom: float = 0.72) -> bytes:
    image = Image.new("RGB", (800, 800), (238, 232, 220))
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        [200, int(800 * product_top), 600, int(800 * product_bottom)],
        fill=(30, 30, 34),
    )
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def test_variant_order_is_stable_and_distinct() -> None:
    first = variant_order(12345)
    assert first == variant_order(12345)
    assert sorted(first) == sorted(SKELETONS)
    picks = [pick_variant(template, first, index) for index, template in enumerate(
        ["headline_hero", "icon_grid", "feature_cards", "side_rail"]
    )]
    assert len(set(picks)) == 4, "同一商品的前 4 个模板必须拿到 4 种不同结构"
    assert pick_variant("white_main", first, 2) == "S1"


def test_prompt_reserves_space_by_skeleton() -> None:
    from wh_local.modules.product_processing.domain.layout_variants import skeleton_space

    s1 = build_prompt("icon_grid", skeleton="S1")
    assert skeleton_space("S1") in s1
    assert "right 62% of the upper 64%" in s1 and "bottom 36%" in s1
    assert "upper 60%" not in s1 and "middle 50%" not in s1
    s2 = build_prompt("icon_grid", skeleton="S2")
    assert skeleton_space("S2") in s2
    assert "left 58%" in s2 and "right 42%" in s2
    assert skeleton_space("S3") in build_prompt("icon_grid", skeleton="S3")
    assert skeleton_space("S4") in build_prompt("icon_grid", skeleton="S4")
    assert "upper 64%" not in build_prompt("white_main", skeleton="S1")


def test_template_photo_intent_survives_skeleton_safe_areas() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import template_judge_hint

    headline = build_prompt("headline_hero", skeleton="S1")
    infographic = build_prompt("infographic_hero", skeleton="S2")
    scene = build_prompt("infographic_details", skeleton="S3")
    feature = build_prompt("feature_cards", skeleton="S4")
    macro = build_prompt("material_macro", skeleton="S4")

    assert "room, furniture" in headline and "upper 64%" not in headline
    assert "product sits small" not in headline and "isolated full-product" in headline
    assert "Photo safe area:" not in headline
    assert "Photo safe area:" not in infographic and "left 58%" not in infographic
    assert "lifestyle photograph" in scene and "Photo safe area:" not in scene
    assert "key product structure" in feature and "Photo safe area:" in feature
    assert "Extreme macro close-up" in macro and "real material and craftsmanship" in macro
    assert "Photo safe area:" not in macro
    assert "real use or wearing scene" in template_judge_hint("infographic_details", "S3")
    assert "prefer the face out of view" in template_judge_hint("infographic_details", "S3")
    assert "clean complete main product photo" in template_judge_hint("feature_cards", "S4")


@pytest.mark.parametrize("skeleton", SKELETONS)
def test_independent_photo_hints_skip_generic_skeleton_space(skeleton: str) -> None:
    from wh_local.modules.product_processing.domain.layout_variants import judge_hint, skeleton_space
    from wh_local.modules.product_processing.domain.marketing_gen import template_judge_hint

    for template in ("headline_hero", "infographic_hero", "infographic_details", "white_main"):
        assert judge_hint(skeleton) not in template_judge_hint(template, skeleton)
        assert skeleton_space(skeleton) not in build_prompt(template, skeleton=skeleton)
    headline_hint = template_judge_hint("headline_hero", skeleton)
    assert "cut out and recomposed locally" in headline_hint
    assert "no generic S1-S4 empty-space reservation is required" in headline_hint
    feature_hint = template_judge_hint("feature_cards", skeleton)
    assert judge_hint(skeleton) not in feature_hint
    assert "locally added detail cards and numbered locators" in feature_hint
    assert "no annotations are required in the photo layer" in feature_hint
    assert "no generic S1-S4 empty-space reservation is required" in feature_hint
    # Generation may prefer safe space, but QC must not turn it into a hard gate.
    assert skeleton_space(skeleton) in build_prompt("feature_cards", skeleton=skeleton)


def test_copy_bullet_count_follows_layout() -> None:
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_messages,
    )

    four = build_copy_messages("Pliers", "tools", "", bullet_count=4)[-1]["content"]
    six = build_copy_messages("Pliers", "tools", "", bullet_count=6)[-1]["content"]
    assert "4 SHORT feature labels" in four
    assert "6 SHORT feature labels" in six


def test_judge_uses_multiple_references_and_detail_preserving_thumbnails() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import pick_best

    captured: dict[str, object] = {}

    def fake_complete(messages):
        captured["messages"] = messages
        return '{"best": 1, "scores": [5, 8]}'

    candidates = [_photo(), _photo(0.3, 0.8)]
    references = [f"data:image/jpeg;base64,REF{index}" for index in range(4)]
    assert pick_best(
        candidates,
        complete=fake_complete,
        structure_hint="bottom 35% clean",
        reference_data_urls=references,
    ) == 1
    payload = captured["messages"][1]["content"]
    text = payload[-1]["text"]
    assert "bottom 35% clean" in text
    assert [part["image_url"]["url"] for part in payload[:3]] == references[:3]
    # 择优图保留更多小部件和材质细节，同时避免发送完整 2048 原图。
    import base64
    from io import BytesIO

    from PIL import Image

    encoded = payload[3]["image_url"]["url"].split(",", 1)[1]
    with Image.open(BytesIO(base64.b64decode(encoded))) as thumb:
        assert max(thumb.size) <= 1024
        assert max(thumb.size) > 768


def test_band_ratio_never_cuts_a_low_product() -> None:
    low = _photo(0.15, 0.95)
    assert content_bottom_ratio(low) > 0.9
    assert resolve_band_ratio(low, 0.34) == pytest.approx(0.26, abs=0.01)

    normal = _photo(0.15, 0.66)
    assert resolve_band_ratio(normal, 0.32) == pytest.approx(0.32, abs=0.01)


@pytest.mark.parametrize("template", [
    "headline_hero", "action_proof", "icon_grid", "material_strip", "use_cases",
    "side_rail", "feature_cards", "feature_strip", "callout_ring",
])
def test_pil_fallback_renders_every_template(template: str) -> None:
    from wh_local.modules.product_processing.domain.premium_composer import (
        MarketingCopy,
        compose_band_skeleton,
    )

    out = compose_band_skeleton(
        _photo(),
        template,
        MarketingCopy(headline="BUILT FOR HARD JOBS", subline="One compact body", bullets=["Steel Grip", "Wide Jaw"]),
        details=[(_photo(0.1, 0.5), "Jaw"), (_photo(0.2, 0.5), "Grip")],
        callout_parts=[{"label": "Jaw"}, {"label": "Pivot"}],
    )
    assert out[:2] == b"\xff\xd8"
    assert Image.open(BytesIO(out)).size == (1600, 1600)


def test_compose_routes_skeleton_and_notes_fallback(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import marketing_pipeline as pipeline
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    monkeypatch.setattr(pipeline, "_compose_skeleton_html", lambda **_kwargs: b"")
    notes: list[str] = []
    out = pipeline.compose(
        plan=pipeline.plan_for("icon_grid"),
        copy=MarketingCopy(headline="TOUGH", bullets=["Steel Grip"]),
        blocks={"hero": _photo(), "details": [], "category_id": ""},
        engine_notes=notes,
        skeleton="S2",
    )
    assert out and out[:2] == b"\xff\xd8"
    assert notes[-1] == "icon_grid:S2:pil-fallback"


@pytest.mark.parametrize("template", [
    "headline_hero", "action_proof", "icon_grid", "material_strip", "use_cases",
    "side_rail", "feature_cards", "feature_strip", "callout_ring",
])
@pytest.mark.parametrize("skeleton", list(SKELETONS))
def test_every_template_renders_every_skeleton(template: str, skeleton: str) -> None:
    hero = _photo()
    detail = _photo(0.1, 0.5)
    html = build_skeleton_html(
        template=template,
        skeleton=skeleton,
        hero=hero,
        headline="BUILT FOR HARD JOBS",
        subline="One compact body, every day duty",
        bullets=["Steel Grip", "Wide Jaw", "Soft Handle", "Heavy Duty", "Rust Proof", "Easy Carry"],
        details=[(detail, "Jaw"), (detail, "Grip")],
        callout_parts=[
            {"label": "Jaw", "x": 400, "y": 400},
            {"label": "Pivot", "x": 600, "y": 300},
        ],
        category_id="hand_tools",
    )
    assert '<div class="stage">' in html
    assert "BUILT FOR" in html


def test_supersampling_downscales_to_target_size() -> None:
    from io import BytesIO

    from PIL import Image

    from wh_local.modules.product_processing.domain.html_composer import _downscale_jpeg

    buffer = BytesIO()
    Image.new("RGB", (3200, 3200), (250, 250, 250)).save(buffer, format="JPEG")
    out = _downscale_jpeg(buffer.getvalue(), 1600)
    with Image.open(BytesIO(out)) as image:
        assert image.size == (1600, 1600)


def test_content_bbox_detects_product_region() -> None:
    from wh_local.modules.product_processing.domain.premium_composer import (
        content_bbox_ratios,
    )

    bbox = content_bbox_ratios(_photo(0.2, 0.7))
    assert bbox is not None
    left, top, right, bottom = bbox
    assert 0.2 <= left <= 0.3 and 0.7 <= right <= 0.8
    assert 0.15 <= top <= 0.25 and 0.65 <= bottom <= 0.75


def test_judge_order_uses_multiple_references_and_scores() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import judge_order

    captured: dict[str, object] = {}

    def fake_complete(messages):
        captured["messages"] = messages
        return '{"best": 1, "scores": [4, 9]}'

    references = [f"data:image/jpeg;base64,REF{index}" for index in range(4)]
    candidates = [_photo(), _photo(0.3, 0.8)]
    order = judge_order(
        candidates,
        complete=fake_complete,
        structure_hint="bottom 35% clean",
        reference_data_urls=references,
    )
    assert order == [1, 0]
    payload = captured["messages"][1]["content"]
    # 最多三张真实参考图排在候选之前
    assert [part["image_url"]["url"] for part in payload[:3]] == references[:3]
    assert "bottom 35% clean" in payload[-1]["text"]
    assert payload[3]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_candidate_qc_compares_all_selected_references_before_candidate() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import verify_candidate_messages

    references = [f"data:image/jpeg;base64,REF{index}" for index in range(4)]
    messages = verify_candidate_messages(
        references,
        "data:image/jpeg;base64,CANDIDATE",
        "S2",
    )
    payload = messages[1]["content"]
    assert [part["image_url"]["url"] for part in payload[:3]] == references[:3]
    assert payload[3]["image_url"]["url"] == "data:image/jpeg;base64,CANDIDATE"
    assert "first image is the primary REAL product reference" in payload[-1]["text"]


def test_judge_prompt_scores_detail_correctness() -> None:
    """择优保留关键结构检查，同时容忍模糊和透视造成的小差异。"""
    from wh_local.modules.product_processing.domain.marketing_gen import _SELECT_USER

    assert "detail correctness" in _SELECT_USER
    assert "blur, perspective, light or reflections are acceptable" in _SELECT_USER
    assert "clearly wrong or missing functional structures" in _SELECT_USER


def test_generate_best_rejects_all_candidates_failing_local_gate() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import generate_best

    rendered: list[bytes] = []
    out = generate_best(
        prompt="prompt",
        refs=["ref"],
        render=lambda _prompt, _refs: rendered.append(_photo(0.2, 0.6)) or rendered[-1],
        complete=lambda _messages: "{}",
        count=2,
        gate=lambda _candidate: False,
        verify=lambda _candidate: (_ for _ in ()).throw(AssertionError("QC must not see rejected images")),
    )

    assert out == b""
    assert len(rendered) == 2


def test_generate_best_skips_candidate_failing_verification() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import generate_best

    first, second = _photo(0.2, 0.6), _photo(0.3, 0.8)
    verified: list[bytes] = []
    calls = {"n": 0}

    def fake_verify(candidate: bytes) -> bool:
        verified.append(candidate)
        return candidate is first

    def fake_render(_prompt: str, _refs: list[str]) -> bytes:
        calls["n"] += 1
        return first if calls["n"] == 1 else second

    out = generate_best(
        prompt="prompt",
        refs=["ref"],
        render=fake_render,
        complete=lambda _messages: '{"best": 1, "scores": [4, 9]}',
        count=2,
        verify=fake_verify,
    )
    # 评分最高的是 second，但终检拒绝；应回退到 first
    assert out == first
    assert verified == [second, first]


def test_studio_backdrops_are_distinct_and_stable() -> None:
    selected = [studio_backdrop(seed) for seed in range(10)]
    assert len(STUDIO_BACKDROPS) == len(set(STUDIO_BACKDROPS.values())) == 10
    assert set(selected) == set(STUDIO_BACKDROPS)
    assert selected == [studio_backdrop(seed + 10) for seed in range(10)]
    assert STUDIO_LAYOUTS == ("caption_below", "caption_right", "headline_above")
    assert [studio_layout(skeleton) for skeleton in SKELETONS] == [
        "caption_below", "caption_right", "headline_above", "headline_above",
    ]


@pytest.mark.parametrize("layout", STUDIO_LAYOUTS)
def test_studio_document_is_self_contained_and_escapes_copy(layout: str) -> None:
    for backdrop, css in STUDIO_BACKDROPS.items():
        html = build_studio_html(
            hero=_photo(), headline="Steel <Grip>", subline="Wide & Secure",
            layout=layout, backdrop=backdrop,
        )
        assert f'class="studio {layout}" data-backdrop="{backdrop}"' in html
        assert css in html
        assert 'background:center / cover no-repeat url("data:image/jpeg;base64,' in html
        assert 'src="data:image/jpeg;base64,' in html
        assert "Steel <span>&lt;Grip&gt;</span>" in html and "Wide &amp; Secure" in html
        assert html.count("<h1 ") == 1 and html.count("<img ") == 1
        assert "object-fit:contain" in html
        assert "https://" not in html and "http://" not in html


def test_production_headline_studio_routes_without_extra_image_calls(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import html_composer, marketing_pipeline as pipeline
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    photo = _photo()
    paid_calls: list[int] = []
    studio_calls: list[dict] = []

    def render(_prompt, _refs, candidates):
        paid_calls.append(candidates)
        return photo

    def render_studio(**kwargs):
        studio_calls.append(kwargs)
        return b"studio"

    monkeypatch.setattr(html_composer, "render_studio", render_studio)
    monkeypatch.setattr(html_composer, "studio_product_cutout", lambda hero: hero)
    plan = pipeline.plan_for("headline_hero")
    copy = MarketingCopy(headline="Solid Grip", subline="For daily use")
    blocks = pipeline.render_blocks(
        plan=plan, copy=copy, refs=["ref"], render=render, category_seed=17,
    )
    notes: list[str] = []
    for skeleton, layout in zip(SKELETONS[:3], STUDIO_LAYOUTS):
        assert pipeline.compose(
            plan=plan, copy=copy, blocks=blocks, skeleton=skeleton, engine_notes=notes,
        ) == b"studio"
        assert studio_calls[-1] == dict(
            hero=photo, headline="Solid Grip", subline="For daily use",
            layout=layout, backdrop=studio_backdrop(17),
        )
        assert notes[-1] == f"headline_hero:studio:{layout}:{studio_backdrop(17)}:html"
    assert paid_calls == [plan.candidates]


@pytest.mark.parametrize("mode", ["offline", "empty", "qc-contain"])
def test_studio_fallback_keeps_the_whole_product(monkeypatch, mode: str) -> None:
    from wh_local.modules.product_processing.domain import html_composer, marketing_pipeline as pipeline
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    def studio(**_kwargs):
        if mode == "offline":
            raise RuntimeError("browser missing")
        assert mode == "empty"
        return b""

    monkeypatch.setattr(html_composer, "render_studio", studio)
    monkeypatch.setattr(html_composer, "studio_product_cutout", lambda hero: hero)
    notes: list[str] = []
    composed = pipeline.compose(
        plan=pipeline.plan_for("headline_hero"), copy=MarketingCopy(headline="Whole Product"),
        blocks={"hero": _photo(.04, .96), "variant_seed": 7}, skeleton="S4",
        contain=mode == "qc-contain", engine_notes=notes,
    )
    expected_mode = "pil-contain" if mode == "qc-contain" else "pil-fallback"
    assert notes == [f"headline_hero:studio:{expected_mode}"]
    with Image.open(BytesIO(composed)) as image:
        assert image.size == (1600, 1600) and image.format == "JPEG"
        dark_rows = [y for y in range(1192) if max(image.getpixel((800, y))) < 80]
        assert len(dark_rows) > 990


def test_opaque_studio_photo_uses_transparent_product_layer(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import dimension_source_reuse
    from wh_local.modules.product_processing.domain.html_composer import (
        render_studio, shutdown_renderer, studio_product_cutout,
    )

    opaque = Image.new("RGB", (300, 200), "#f4ebde")
    ImageDraw.Draw(opaque).ellipse((55, 30, 244, 169), fill="#963815")
    encoded = BytesIO()
    opaque.save(encoded, format="JPEG")
    mask = Image.new("L", opaque.size)
    ImageDraw.Draw(mask).ellipse((55, 30, 244, 169), fill=255)
    monkeypatch.setattr(dimension_source_reuse, "_subject_mask", lambda *args, **kwargs: mask)
    transparent = studio_product_cutout(encoded.getvalue())
    assert transparent
    with Image.open(BytesIO(transparent)) as product:
        assert product.size == (190, 140)
        assert product.getpixel((0, 0))[3] == 0
        assert product.getpixel((95, 70))[3] == 255
    try:
        content = render_studio(
            hero=transparent, headline="Complete Product", backdrop="charcoal_spotlight", size=320,
        )
        with Image.open(BytesIO(content)) as image:
            assert max(image.getpixel((30, 30))) < 125
            assert max(image.getpixel((40, 35))) < 125
            r, g, b = image.getpixel((160, 115))
            assert r > 120 and g < 85 and b < 55
    except RuntimeError as exc:
        if "html renderer unavailable" in str(exc) or "html layout disabled" in str(exc):
            pytest.skip(str(exc))
        raise
    finally:
        shutdown_renderer()


def test_studio_renders_all_layouts_and_backgrounds_in_browser() -> None:
    from wh_local.modules.product_processing.domain.html_composer import (
        render_studio, shutdown_renderer,
    )

    # Four edge-to-edge colour markers catch both horizontal and vertical cropping.
    photo = Image.new("RGB", (300, 120), "#dd8833")
    draw = ImageDraw.Draw(photo)
    for box, colour in [((0, 0, 40, 120), "red"), ((260, 0, 299, 120), "blue"),
                        ((80, 0, 220, 20), "lime"), ((80, 100, 220, 119), "magenta")]:
        draw.rectangle(box, fill=colour)
    encoded = BytesIO()
    photo.save(encoded, format="PNG")
    corners: set[tuple] = set()
    try:
        try:
            render_studio(hero=encoded.getvalue(), headline="Product", size=320)
        except RuntimeError as exc:
            if "html renderer unavailable" in str(exc) or "html layout disabled" in str(exc):
                pytest.skip(str(exc))
            raise
        for index, backdrop in enumerate(STUDIO_BACKDROPS):
            content = render_studio(
                hero=encoded.getvalue(), headline="Complete Product", subline="Easy to use",
                layout=STUDIO_LAYOUTS[index % 3], backdrop=backdrop, size=320,
            )
            with Image.open(BytesIO(content)) as image:
                assert image.size == (320, 320) and image.format == "JPEG"
                corners.add(image.getpixel((8, 8)))
                pixels = list(image.get_flattened_data())
                assert sum(r > 220 and g < 35 and b < 35 for r, g, b in pixels) > 200
                assert sum(b > 220 and g < 35 and r < 35 for r, g, b in pixels) > 200
                assert sum(g > 220 and r < 35 and b < 35 for r, g, b in pixels) > 200
                assert sum(r > 220 and b > 220 and g < 35 for r, g, b in pixels) > 200
        assert len(corners) == 10
    finally:
        shutdown_renderer()


def test_studio_caption_below_centers_photo_above_long_copy_in_browser() -> None:
    from wh_local.modules.product_processing.domain.html_composer import (
        render_studio, shutdown_renderer,
    )

    photo = Image.new("RGB", (300, 300), "#13c800")
    encoded = BytesIO()
    photo.save(encoded, format="PNG")
    try:
        content = render_studio(
            hero=encoded.getvalue(),
            headline="Precision Bolt Cutter Built for Clean Repeated Workshop Metal Cuts",
            subline="Chrome vanadium steel with a comfortable non-slip grip",
            layout="caption_below", backdrop="charcoal_spotlight", size=320,
        )
        with Image.open(BytesIO(content)) as image:
            pixels = image.convert("RGB")
            product_points: list[tuple[int, int]] = []
            copy_points: list[tuple[int, int]] = []
            for y in range(image.height):
                for x in range(image.width):
                    red, green, blue = pixels.getpixel((x, y))
                    if green > red * 1.8 and green > blue * 1.8:
                        product_points.append((x, y))
                    elif min(red, green, blue) > 190:
                        copy_points.append((x, y))

            assert product_points and copy_points
            product_left = min(x for x, _ in product_points)
            product_right = max(x for x, _ in product_points)
            product_bottom = max(y for _, y in product_points)
            copy_top = min(y for _, y in copy_points)
            copy_bottom = max(y for _, y in copy_points)
            assert copy_top > product_bottom
            assert copy_bottom < image.height - 8
            assert (product_left + product_right) / 2 == pytest.approx(160, abs=2)
    except RuntimeError as exc:
        if "html renderer unavailable" in str(exc) or "html layout disabled" in str(exc):
            pytest.skip(str(exc))
        raise
    finally:
        shutdown_renderer()


def test_studio_headline_above_keeps_product_clear_of_copy_in_browser() -> None:
    from wh_local.modules.product_processing.domain.html_composer import (
        render_studio, shutdown_renderer,
    )

    photo = Image.new("RGB", (300, 300), "#13c800")
    encoded = BytesIO()
    photo.save(encoded, format="PNG")
    try:
        content = render_studio(
            hero=encoded.getvalue(),
            headline="Easy Slouchy Everyday Knit Beanie Style",
            subline="Solid-color soft knit pile hat for outdoor wear all seasons",
            layout="headline_above", backdrop="charcoal_spotlight", size=320,
        )
        with Image.open(BytesIO(content)) as image:
            pixels = image.convert("RGB")
            product_points: list[tuple[int, int]] = []
            copy_points: list[tuple[int, int]] = []
            for y in range(image.height):
                for x in range(image.width):
                    red, green, blue = pixels.getpixel((x, y))
                    if green > red * 1.8 and green > blue * 1.8:
                        product_points.append((x, y))
                    elif min(red, green, blue) > 190:
                        copy_points.append((x, y))

            assert product_points and copy_points
            product_top = min(y for _, y in product_points)
            copy_bottom = max(y for _, y in copy_points)
            # 文案在上、商品在下：两行标题 + 副标题时商品也不得压住任何文字
            assert copy_bottom < product_top
    except RuntimeError as exc:
        if "html renderer unavailable" in str(exc) or "html layout disabled" in str(exc):
            pytest.skip(str(exc))
        raise
    finally:
        shutdown_renderer()


def test_parse_qc_response_defaults_to_pass() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import parse_qc_response

    assert parse_qc_response('{"pass": false, "issues": ["text over product"]}') == (
        False,
        ["text over product"],
    )
    assert parse_qc_response("not json") == (True, [])

