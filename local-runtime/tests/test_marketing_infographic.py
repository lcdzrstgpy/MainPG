"""信息图版式（A+ 风格两张 1:1）：结构、编号引线与 compose 路由。"""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from wh_local.modules.product_processing.domain.detail_specs import DetailSpec
from wh_local.modules.product_processing.domain.infographic_composer import (
    build_infographic_html,
)
from wh_local.modules.product_processing.domain.marketing_pipeline import (
    compose,
    plan_for,
    render_blocks,
)
from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy


def _photo(product_top: float = 0.2, product_bottom: float = 0.72) -> bytes:
    image = Image.new("RGB", (800, 800), (226, 220, 208))
    draw = ImageDraw.Draw(image)
    draw.rectangle([260, int(800 * product_top), 540, int(800 * product_bottom)], fill=(32, 34, 38))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def _copy() -> MarketingCopy:
    return MarketingCopy(
        headline="Industrial Carbon Steel Pliers",
        subline="One tool for work and daily DIY",
        bullets=["Durable Performance", "Comfortable Grip", "Built For Everyday Use", "Multi Size"],
    )


def _details(count: int = 5) -> list[tuple[bytes, str]]:
    labels = ["Jaws", "Pivot", "Grip", "Handle", "Lever"]
    return [(_photo(0.1 + index * 0.1, 0.25 + index * 0.1), labels[index]) for index in range(count)]


def _parts(count: int = 5) -> list[dict]:
    return [
        {"label": f"Part {index + 1}", "x": 400 + index * 30, "y": 150 + index * 150}
        for index in range(count)
    ]


def test_verified_full_detail_set_composes_without_generating_more(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    details = _details(3)
    monkeypatch.setattr(infographic_composer, "render_infographic", lambda *_a, **_k: b"composed")
    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=_copy(), refs=[],
        render=lambda *_a, **_k: pytest.fail("已有主图和合格细节时不应再次生图"),
        hero_override=_photo(), detail_images=details, verified_detail_images=True,
    )
    blocks["strict_details"] = True
    assert blocks["details"] == details
    assert blocks["generated_detail_count"] == 3
    assert compose(plan=plan_for("infographic_hero"), copy=_copy(), blocks=blocks) == b"composed"


def test_material_evidence_generates_ai_macro_hero_and_composes_poster() -> None:
    plan = plan_for("material_macro")
    assert plan.hero is True
    seen: list[tuple[str, list[str], int]] = []

    def fake_render(prompt: str, refs: list[str], count: int = 1) -> bytes:
        seen.append((prompt, list(refs), count))
        return _photo()

    blocks = render_blocks(
        plan=plan, copy=_copy(), refs=["https://example.test/ref.jpg"],
        material_cards=_details(3), render=fake_render,
    )
    assert blocks["detail_source"] == "material-source"
    assert blocks["hero"]
    assert [label for _content, label in blocks["details"]] == ["Jaws", "Pivot", "Grip"]
    assert len(seen) == 1
    prompt, refs, count = seen[0]
    assert "Extreme macro close-up" in prompt
    assert "Material focus: showcase the real Jaws, Pivot, Grip" in prompt
    assert all(url.startswith("data:image/png;base64,") for url in refs[:3])
    assert refs[3] == "https://example.test/ref.jpg"
    assert count == plan.candidates
    output = compose(plan=plan, copy=_copy(), blocks=blocks)
    assert output
    with Image.open(BytesIO(output)) as rendered:
        assert rendered.size == (1600, 1600)
    assert compose(plan=plan, copy=_copy(), blocks={"hero": _photo(), "details": []}) is None


def test_material_evidence_without_cards_never_generates_or_composes() -> None:
    plan = plan_for("material_macro")
    blocks = render_blocks(
        plan=plan, copy=_copy(), refs=[], material_cards=[],
        render=lambda *_a, **_k: pytest.fail("无真实材质证据不得调用生图"),
    )
    assert blocks["details"] == []
    assert blocks["detail_source"] == "material-missing"
    assert not blocks["hero"]
    assert compose(plan=plan, copy=_copy(), blocks=blocks) is None


def test_material_evidence_is_never_upscaled(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain.premium_composer import compose_material_macro

    image = Image.new("RGB", (240, 240), (35, 44, 55))
    source = BytesIO()
    image.save(source, format="PNG")
    observed = []
    original_paste = Image.Image.paste

    def capture(target, value, box=None, mask=None):
        if isinstance(value, Image.Image):
            observed.append(value.size)
        return original_paste(target, value, box, mask)

    monkeypatch.setattr(Image.Image, "paste", capture)
    output = compose_material_macro(b"", [(source.getvalue(), "Fabric")], _copy(), canvas_size=800)
    assert output
    assert observed and observed[0][0] <= 240 and observed[0][1] <= 240


def test_infographic_hero_html_has_benefits_icons_and_cards() -> None:
    html = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=_details(4),
        category_id="hand_tools",
    )
    assert html.count('class="case"') == 3
    assert html.count('class="benefit"') == 3
    assert html.count('class="case-badge"><svg') == 3
    assert '<div class="ribbon"><b>Product Highlights</b></div>' in html
    assert 'class="sub"' in html and _copy().subline in html
    assert '<br><span>Steel Pliers</span>' in html
    assert "<script" not in html.lower()


@pytest.mark.parametrize("contain", [False, True], ids=["normal", "contain"])
@pytest.mark.parametrize("seed", [0, 1, 2], ids=["scene", "studio", "stack"])
def test_infographic_hero_preserves_full_light_product_image(monkeypatch, contain, seed) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    image = Image.new("RGB", (800, 800), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((200, 100, 600, 700), fill=(230, 230, 230))
    draw.rectangle((370, 370, 430, 430), fill="black")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    hero = buffer.getvalue()
    monkeypatch.setattr(
        infographic_composer, "_tighten_hero",
        lambda *_args, **_kwargs: pytest.fail("单品信息图不得启发式裁剪原图"),
    )

    html = build_infographic_html(
        "infographic_hero", hero=hero, copy=_copy(), category_id="hand_tools",
        contain=contain, variant_seed=seed,
    )

    match = re.search(r'<div class="hero-pane"><img src="data:image/[^;]+;base64,([^"]+)"', html)
    assert match is not None
    content = b64decode(match.group(1))
    assert content == hero
    with Image.open(BytesIO(content)) as embedded:
        assert embedded.size == (800, 800)
        for point in ((200, 100), (600, 100), (200, 700), (600, 700)):
            assert embedded.getpixel(point) == (230, 230, 230)
        for point in ((0, 0), (799, 0), (0, 799), (799, 799)):
            assert embedded.getpixel(point) == (255, 255, 255)
        assert embedded.getpixel((400, 400)) == (0, 0, 0)
        assert embedded.tobytes() == image.tobytes()
    hero_style = re.search(r"\.hero-pane img\{([^}]+)\}", html).group(1)
    assert "object-fit:contain" in hero_style
    if contain:
        assert "mask-image:none" in hero_style
        assert "mask-image:linear-gradient" not in hero_style
        assert "mask-composite:intersect" not in hero_style
    else:
        assert "mask-image:linear-gradient" in hero_style
        assert "mask-composite:intersect" in hero_style


@pytest.mark.parametrize("contain", [False, True], ids=["normal-default", "contain"])
def test_infographic_hero_build_forwards_contain(monkeypatch, contain) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    observed = []

    def document(**options):
        observed.append(options)
        return "hero document"

    monkeypatch.setattr(infographic_composer, "_hero_document", document)
    options = {"contain": True} if contain else {}
    hero = _photo()
    assert build_infographic_html("infographic_hero", hero=hero, copy=_copy(), **options) == "hero document"
    assert len(observed) == 1
    assert observed[0]["contain"] is contain
    assert observed[0]["hero"] == hero


def test_layout_never_fabricates_bullets_or_drops_numbers() -> None:
    """不编造卖点词；编号标注必须显示编号；单张细节也出图；长标题自适应。"""
    from wh_local.modules.product_processing.domain.html_composer import (
        _bullets_for,
        _promo_card,
        _promo_row,
        build_feature_cards_html,
    )

    # 无卖点时留空由版式降级，不画 DURABLE/PRECISE 之类编造词
    assert _bullets_for([], "", 4) == []

    # 编号标注：徽章画编号圆而不是图标
    assert ">2</span>" in _promo_card({"label": "JAW", "number": 2}, 0)
    assert ">3</span>" in _promo_row({"label": "JAW", "number": 3}, 0)

    # 1 张真细节也出（单卡自适应），不再「不足 2 张不出」
    html = build_feature_cards_html(
        hero=_photo(),
        cards=[(_photo(), "JAW TIP")],
        headline="Cut Clean",
        callout_parts=[{"label": "JAW TIP", "x": 500, "y": 500, "crop": [0.3, 0.3, 0.7, 0.7]}],
        category_id="hand_tools",
    )
    assert "JAW TIP" in html

    # 长标题/长副标挂 data-max-height 自适应
    hero_html = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=MarketingCopy(
            headline="Heavy Duty Compound Action Wire Cutting Pliers For Industrial Cable Work",
            subline="Precision forged jaws deliver effortless clean cuts through thick wires and cables every single day",
        ),
        details=[],
        category_id="hand_tools",
    )
    assert "data-max-height" in hero_html


@pytest.mark.parametrize("count", [1, 2, 3])
def test_infographic_hero_renders_only_available_real_cards(count) -> None:
    details = _details(count)
    html = build_infographic_html(
        "infographic_hero", hero=_photo(), copy=MarketingCopy(headline="Tool"), details=details,
        category_id="hand_tools",
    )
    assert html.count('class="case"') == count
    assert f"grid-template-columns:repeat({count},minmax(0,1fr))" in html
    assert 'class="cases is-band is-single"' in html if count == 1 else 'class="cases is-band"' in html
    for _content, label in details:
        assert f'>{label}</b></div></div>' in html


def test_infographic_cards_never_fabricate_from_hero() -> None:
    """无图或无标签的条目跳过，卡片使用随后可用的真实近景。"""
    from wh_local.modules.product_processing.domain.infographic_composer import _cards

    details = [
        (b"", "Missing Image"), (b"img1", "Wire Cutter"), (b"blank", " "),
        (b"img2", " Comfort Grip  "),
    ]
    cards = _cards(details, b"hero-bytes", MarketingCopy(headline="X"))
    assert cards == [(b"img1", "Wire Cutter", ""), (b"img2", "Comfort Grip", "")]

    none = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=[],
        category_id="hand_tools",
    )
    assert 'class="cases' not in none


def test_infographic_theme_follows_category_brightness() -> None:
    """信息图保持浅色，背景从照片采色，显式 dark 也保留可读的浅底。"""
    from wh_local.modules.product_processing.domain.infographic_composer import _edge_tint, _tighten_hero

    page = "#f7f5f0"
    bright = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=_details(2),
        category_id="apparel_accessories",
    )
    assert f"overflow:hidden;background:{page}" in bright
    assert "#08090b" not in bright

    tool_auto = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=_details(2),
        category_id="hand_tools",
    )
    assert "#08090b" not in tool_auto

    dark = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=_details(2),
        category_id="hand_tools",
        style_template="dark",
    )
    assert "#08090b" not in dark
    assert f"linear-gradient(90deg,{page} 0%,{page} 30%,transparent 70%)" in dark


def test_infographic_style_template_overrides_category() -> None:
    """亮色沿用照片底色，白底样式明确使用白底，深色选择仍保证可读性。"""
    from wh_local.modules.product_processing.domain.infographic_composer import _edge_tint, _tighten_hero

    page = "#f7f5f0"
    tool_bright = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=_details(2),
        category_id="hand_tools",
        style_template="bright",
    )
    assert f"overflow:hidden;background:{page}" in tool_bright

    white = build_infographic_html(
        "infographic_hero", hero=_photo(), copy=_copy(), category_id="hand_tools",
        style_template="white",
    )
    assert "overflow:hidden;background:#ffffff" in white
    assert "linear-gradient(90deg,#ffffff 0%,#ffffff 30%,transparent 70%)" in white

    bag_dark = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=_details(2),
        category_id="apparel_accessories",
        style_template="dark",
    )
    assert "#08090b" not in bag_dark


def test_hero_uses_scene_photo_and_places_copy_and_details_in_fixed_regions() -> None:
    from wh_local.modules.product_processing.domain.infographic_composer import _edge_tint, _tighten_hero

    page = "#f7f5f0"
    html = build_infographic_html(
        "infographic_hero", hero=_photo(), copy=_copy(), details=_details(3),
        category_id="hand_tools", variant_seed=0,
    )
    assert 'class="stage layout-scene"' in html
    assert 'class="hero-backdrop"' in html and 'class="copy-wash"' in html
    assert 'class="hero-pane"><img src="data:image/jpeg;base64,' in html
    assert ".hero-pane{position:absolute;left:39%;right:2%;top:2%;height:70%;" in html
    assert ".left-copy{position:absolute;left:4%;top:6%;width:39%;height:64%;" in html
    assert '<div class="left-copy"><header class="title-copy">' in html
    assert page != "#ffffff"
    assert f"linear-gradient(90deg,{page} 0%,{page} 30%,transparent 70%)" in html
    assert ".bottom-highlights{position:absolute;left:4%;right:4%;top:73%;bottom:3%;" in html
    assert "grid-template-columns:repeat(3,minmax(0,1fr))" in html
    assert html.index('<div class="benefits">') < html.index('<div class="bottom-highlights">')
    assert ".case img{width:100%;height:100%;object-fit:cover" in html
    assert "studio_product_cutout" not in html
    assert ".hero-pane img{max-width:100%;max-height:100%;width:auto;height:auto;" in html
    assert "mask-composite:intersect" in html
    assert ".stage:after" not in html
    assert "rgba(115,105,88,.045)" in html
    assert ".stage:before{content:\"\";position:absolute;inset:0;pointer-events:none;z-index:1;" in html
    assert ".hero-pane{position:absolute;left:39%;right:2%;top:2%;height:70%;overflow:hidden;z-index:2;" in html
    assert "height:70%;align-items:flex-end" in html
    assert 'class="left-copy has-cases"' not in html


@pytest.mark.parametrize("style_template", ["auto", "bright"])
def test_infographic_layouts_and_modules_rotate_and_repeat_by_seed(style_template) -> None:
    options = dict(
        hero=_photo(0, 1), copy=_scene_copy(), details=_details(3),
        category_id="hand_tools", style_template=style_template,
    )
    documents = [
        build_infographic_html("infographic_hero", variant_seed=seed, **options)
        for seed in range(6)
    ]
    for seed, html in enumerate(documents):
        layout = ("scene", "studio", "stack")[seed % 3]
        module = ("specs", "use")[seed % 2]
        assert f'class="stage layout-{layout}"' in html
        assert f'class="mod mod-{module}"' in html
        assert html == build_infographic_html("infographic_hero", variant_seed=seed + 6, **options)
        assert html.count('class="case"') == 3
        assert "Product Highlights" in html
    assert len(set(documents)) == 6


@pytest.mark.parametrize(
    ("style_template", "layouts"),
    [("lifestyle", ("scene", "scene", "stack")), ("white", ("studio", "studio", "stack"))],
)
def test_infographic_style_overrides_first_two_layouts_only(style_template, layouts) -> None:
    options = dict(
        hero=_photo(), copy=_scene_copy(), details=_details(3),
        category_id="hand_tools", style_template=style_template,
    )
    for seed in range(6):
        html = build_infographic_html("infographic_hero", variant_seed=seed, **options)
        assert f'class="stage layout-{layouts[seed % 3]}"' in html
        assert html == build_infographic_html("infographic_hero", variant_seed=seed + 6, **options)


@pytest.mark.parametrize("seed", [2, 5])
def test_infographic_stack_keeps_title_and_module_above_photo(seed) -> None:
    html = build_infographic_html(
        "infographic_hero", hero=_photo(), copy=_scene_copy(), details=_details(3),
        category_id="hand_tools", variant_seed=seed,
    )
    assert 'class="stage layout-stack"' in html
    header_start = html.index('<header class="title-copy">')
    header_end = html.index("</header>", header_start)
    title_html = html[header_start:header_end]
    assert "<h1 " in title_html and "Premium Kitchen" in title_html
    assert _scene_copy().subline in title_html
    assert f'class="mod mod-{"specs" if seed % 2 == 0 else "use"}"' in title_html
    assert 'class="ribbon"' not in title_html and 'class="benefits"' not in title_html
    assert header_end < html.index('<div class="hero-pane">')
    assert ".layout-stack .title-copy{position:absolute;left:4%;right:4%;top:3%;height:11%;" in html
    assert ".layout-stack .hero-pane{left:4%;right:4%;top:14%;height:47%}" in html
    assert ".layout-stack .left-copy{left:4%;top:62%;width:92%;height:10%}" in html
    assert ".layout-stack .bottom-highlights{top:74%}" in html
    assert 'data-max-height="96"' in title_html
    assert '<div class="left-copy"><div class="ribbon">' in html
    assert ".layout-stack .benefits{flex-direction:row;" in html


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_infographic_accent_colors_follow_product_palette(monkeypatch, seed) -> None:
    from wh_local.modules.product_processing.domain import html_composer

    hero = _photo()
    options = dict(hero=hero, copy=_copy(), details=_details(3), category_id="hand_tools", variant_seed=seed)
    palettes = [
        {"accent": "#237a58", "dark": "#164b36", "light": "#80bea5"},
        {"accent": "#7252b8", "dark": "#45316f", "light": "#baa6de"},
    ]
    documents = []
    observed = []
    for palette in palettes:
        def product_palette(category_id, content):
            observed.append((category_id, content))
            return palette

        monkeypatch.setattr(html_composer, "_promo_palette", product_palette)
        html = build_infographic_html("infographic_hero", **options)
        assert f'--acc:{palette["accent"]};--acc2:{palette["dark"]};--acc-light:{palette["light"]}' in html
        assert "h1 span{color:var(--acc)}" in html
        assert "background:linear-gradient(90deg,var(--acc),var(--acc2))" in html
        assert "border:1.5px solid var(--acc)" in html
        documents.append(html)
    assert observed == [("hand_tools", hero)] * 2
    assert documents[0] != documents[1]
    for index, html in enumerate(documents):
        assert all(color not in html for color in palettes[1 - index].values())


def test_infographic_hero_stack_layout_fills_pane_with_wide_hero() -> None:
    """stack 布局约 2:1：横 hero 铺满 hero-pane；方 hero 维持 contain 居中。"""
    wide = Image.new("RGB", (1600, 800), (200, 190, 180))
    buffer = BytesIO()
    wide.save(buffer, format="JPEG")
    html = build_infographic_html(
        "infographic_hero", hero=buffer.getvalue(), copy=_copy(),
        variant_seed=2, details=_details(3),
    )
    assert 'class="stage layout-stack has-wide-hero"' in html
    assert ".layout-stack .hero-backdrop{inset:0 0 auto;width:100%;height:64%;" in html
    assert "mask-image:linear-gradient(180deg,transparent,#000 9%,#000 97%,transparent)" in html
    assert ".layout-stack.has-wide-hero .hero-pane img{width:100%;height:100%;object-fit:cover;" in html
    repair = build_infographic_html(
        "infographic_hero", hero=buffer.getvalue(), copy=_copy(),
        variant_seed=2, details=_details(3), contain=True,
    )
    assert ".layout-stack.has-wide-hero .hero-pane img{width:100%;height:100%;object-fit:contain;" in repair
    square = build_infographic_html(
        "infographic_hero", hero=_photo(), copy=_copy(),
        variant_seed=2, details=_details(3),
    )
    assert 'class="stage layout-stack"' in square
    assert 'class="stage layout-stack has-wide-hero"' not in square


@pytest.mark.parametrize("contain", [False, True])
def test_scene_wide_photo_leaves_more_room_for_copy_without_cropping(contain) -> None:
    buffer = BytesIO()
    Image.new("RGB", (1600, 1200), "white").save(buffer, format="JPEG")
    html = build_infographic_html(
        "infographic_hero", hero=buffer.getvalue(), copy=_copy(), variant_seed=0, contain=contain,
    )
    assert 'class="stage layout-scene has-wide-hero"' in html
    assert ".layout-scene.has-wide-hero .hero-backdrop{inset:5% 3% auto 9%;width:88%;height:68%;" in html
    assert ".layout-scene.has-wide-hero .hero-pane{left:9%;right:3%;top:5%;height:68%}" in html
    assert ".layout-scene.has-wide-hero .hero-pane img{width:100%;height:100%;object-fit:contain;" in html
    assert ".layout-scene.has-wide-hero .left-copy{width:36%;z-index:4}" in html
    hero_style = html.split(".layout-scene.has-wide-hero .hero-pane img{", 1)[1].split("}", 1)[0]
    assert "object-position:right center" in hero_style
    assert ("mask-image:none" in hero_style) == contain
    assert ".layout-scene.has-wide-hero .copy-wash{z-index:3;" in html


@pytest.mark.parametrize("count", [0, 1])
def test_infographic_keeps_bottom_band_adaptive_to_available_cards(count) -> None:
    html = build_infographic_html(
        "infographic_hero", hero=_photo(), copy=_copy(), variant_seed=2,
        details=[*_details(count), (b"", "Missing image"), (_photo(), " ")],
    )
    assert 'class="stage layout-stack"' in html
    assert html.count('class="case"') == count
    if count:
        assert 'class="cases is-band is-single"' in html
    else:
        assert 'class="cases' not in html


def test_scene_document_renders_full_bleed_photo_and_caption() -> None:
    """「使用场景图」（历史 key=infographic_details）：满幅照片 + 底部短词。

    2026-12-02 从「细节清单 + 引线」改版（与卖点信息图同族且更弱，用户确认换掉）：
    不再出清单行/引线圆点/标题，整幅就是照片 + 一行真实短词。
    """
    html = build_infographic_html(
        "infographic_details",
        hero=_photo(),
        copy=_scene_copy(),
        details=_details(5),
        callout_parts=_parts(5),
        category_id="hand_tools",
    )
    assert 'class="bg"' in html and "object-fit:cover" in html
    assert 'class="cap"' in html
    assert "Great For Home" in html  # 短词来自真实文案
    assert "Perfect For Office" not in html
    assert 'class="drow' not in html  # 不再是细节清单
    assert "<circle" not in html  # 不再画引线
    assert "PRODUCT" not in html  # 不再是产品细节标题版式


def test_render_blocks_exposes_part_centres_for_callouts() -> None:
    spec = DetailSpec(
        feature_id="jaws", part="Jaws", crop=(0.30, 0.10, 0.50, 0.30),
        marker=(0.40, 0.20),
    )
    blocks = render_blocks(
        plan=plan_for("feature_cards"),
        copy=_copy(),
        refs=["https://img.example/a.jpg"],
        render=lambda *_args, **_kwargs: _photo(),
        specs_factory=lambda _hero: [spec],
        detail_render=lambda _crop, _label: _photo(),
    )
    parts = blocks.get("callout_parts") or []
    assert len(parts) == 1
    assert parts[0]["x"] == 400.0 and parts[0]["y"] == 200.0
    # 内容模块种子随 blocks 下发：商品维度稳定，供信息图轮换内容组合。
    assert blocks.get("variant_seed") == 0


def _scene_copy() -> MarketingCopy:
    return MarketingCopy(
        headline="Premium Kitchen Organizer Set",
        subline="Everything in its place",
        bullets=[
            "Great For Home",
            "Perfect For Office",
            "Stainless Steel",
            "12 Inch Wide",
        ],
    )


def test_infographic_hero_content_modules_rotate_by_seed() -> None:
    """同一模板按商品种子换内容模块：规格标签 / 场景标签。

    曾兜底过「Everything included / Sold separately」套装对比条——那是套装
    口径，单品信息图上是错的，任何模块组合都不允许再出现。
    """

    common = dict(
        hero=_photo(),
        copy=_scene_copy(),
        details=_details(4),
        category_id="hand_tools",
    )
    specs = build_infographic_html("infographic_hero", variant_seed=0, **common)
    uses = build_infographic_html("infographic_hero", variant_seed=1, **common)
    assert 'class="mod mod-specs"' in specs
    assert 'class="mod-chip">Stainless Steel</span>' in specs
    assert 'class="mod mod-use"' in uses
    assert 'class="mod-chip">Great For Home</span>' in uses
    assert specs != uses
    for html in (specs, uses):
        assert "Everything included" not in html
        assert "Sold separately" not in html


def test_scene_caption_derived_from_real_copy_only() -> None:
    """底部短词只从真实文案派生：场景词优先，退卖点短词，没有就不出字（不编造）。"""

    with_uses = build_infographic_html(
        "infographic_details",
        hero=_photo(),
        copy=_scene_copy(),
        category_id="home_kitchen",
    )
    assert 'class="cap"' in with_uses
    assert "Great For Home" in with_uses
    assert "Perfect For Office" not in with_uses

    plain = MarketingCopy(
        headline="Industrial Pliers", subline="Cuts steel wire", bullets=["Sharp Jaw"]
    )
    plain_html = build_infographic_html(
        "infographic_details", hero=_photo(), copy=plain, category_id="hand_tools"
    )
    assert "Sharp Jaw" in plain_html

    empty_html = build_infographic_html(
        "infographic_details",
        hero=_photo(),
        copy=MarketingCopy(headline="X"),
        category_id="hand_tools",
    )
    assert 'class="cap"' not in empty_html  # 没有真实短词就纯照片


def test_infographic_details_lineup_keeps_original_structure() -> None:
    """套装清单不加单品内容模块，保持原结构。"""

    html = build_infographic_html(
        "set_lineup",
        hero=_photo(),
        copy=_scene_copy(),
        details=_details(5),
        callout_parts=_parts(5),
        category_id="home_kitchen",
        variant_seed=2,
    )
    assert 'class="lens"' not in html
    assert 'class="pspecs"' not in html
    assert 'class="puse"' not in html


def test_scene_document_is_distinct_from_hero_document() -> None:
    """使用场景图与卖点信息图必须不同构（用户反馈两版重复）：满幅照片 vs 文案+卡片。"""

    hero_html = build_infographic_html(
        "infographic_hero",
        hero=_photo(),
        copy=_copy(),
        details=[],
        category_id="hand_tools",
    )
    scene_html = build_infographic_html(
        "infographic_details",
        hero=_photo(),
        copy=_copy(),
        details=[],
        category_id="hand_tools",
    )
    assert scene_html != hero_html
    assert 'class="bg"' in scene_html and "object-fit:cover" in scene_html
    assert 'class="cap"' in scene_html
    assert "ribbon" not in scene_html  # 没有亮点条
    assert 'class="drow' not in scene_html  # 没有细节清单


def test_compose_routes_infographic_templates(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    rendered = []

    def render(kind, *, scale=2.0, **options):
        rendered.append(build_infographic_html(kind, **options))
        return b"jpeg"

    monkeypatch.setattr(infographic_composer, "render_infographic", render)
    for template in ("infographic_hero", "infographic_details"):
        out = compose(
            plan=plan_for(template),
            copy=_copy(),
            blocks={
                "hero": _photo(), "details": _details(3),
                "detail_source": "generated", "category_id": "hand_tools", "variant_seed": 0,
            },
            skeleton="S1",
        )
        assert out == b"jpeg"
    assert 'class="stage layout-scene"' in rendered[0]
    assert 'class="hero-backdrop"' in rendered[0]
    assert 'class="bg"' in rendered[1]


@pytest.mark.parametrize("count", [2, 3])
def test_material_macro_preview_renders_ai_poster_with_evidence_labels(monkeypatch, count) -> None:
    from wh_local.modules.product_processing.domain import html_composer

    rendered_docs: list[str] = []

    def fake_render_html(document: str, **_kwargs):
        rendered_docs.append(document)
        return _photo()

    monkeypatch.setattr(html_composer, "render_html", fake_render_html)
    plan = plan_for("material_macro")
    copy = _copy()
    evidence = _details(count)
    blocks = render_blocks(
        plan=plan, copy=copy, refs=[], hero_override=_photo(),
        render=lambda *_a, **_k: pytest.fail("已有英雄图时不得重复生图"),
        material_cards=evidence,
        detail_images=[(_photo(), "Unverified Part")],
    )
    notes = []
    output = compose(plan=plan, copy=copy, blocks=blocks, engine_notes=notes)

    assert blocks["detail_source"] == "material-source"
    assert notes == ["material_macro:html"]
    assert output and output.startswith(b"\xff\xd8")
    assert len(rendered_docs) == 1
    document = rendered_docs[0]
    assert "Material &amp; Craftsmanship" in document
    for _content, label in evidence:
        assert f">{label.upper()}<" in document
    assert "Unverified Part" not in document


def test_material_macro_preview_falls_back_to_real_evidence_when_hero_missing(monkeypatch) -> None:
    drawn_labels = []
    original_text = ImageDraw.ImageDraw.text

    def text(draw, xy, value, *args, **kwargs):
        drawn_labels.append(value)
        return original_text(draw, xy, value, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", text)
    plan = plan_for("material_macro")
    copy = _copy()
    evidence = _details(2)
    blocks = render_blocks(
        plan=plan, copy=copy, refs=[], material_cards=evidence,
        render=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    notes = []
    output = compose(plan=plan, copy=copy, blocks=blocks, engine_notes=notes)

    assert not blocks["hero"]
    assert notes == ["material_macro:source-contain"]
    assert output and output.startswith(b"\xff\xd8")
    assert drawn_labels == [label for _, label in evidence]


@pytest.mark.parametrize("count", [0, 4])
def test_strict_infographic_rejects_empty_or_excess_details(monkeypatch, count) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **_k: pytest.fail("缺块信息图不得进入渲染"),
    )
    notes = []
    assert not compose(
        plan=plan_for("infographic_hero"), copy=_copy(),
        blocks={
            "hero": _photo(),
            "details": _details(count),
            "detail_source": "generated",
            "generated_detail_count": count,
        },
        engine_notes=notes,
    )
    assert "incomplete-generated-details" in notes[-1]


def test_strict_infographic_accepts_generated_detail_with_crop_fallbacks(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer
    from wh_local.modules.product_processing.domain.marketing_pipeline import compose

    rendered = []
    details = [(b"generated-closeup", "Handle"), (b"real-hero-crop", "Stitching")]
    monkeypatch.setattr(
        infographic_composer,
        "render_infographic",
        lambda *_args, **kwargs: rendered.append(kwargs["details"]) or b"infographic",
    )

    output = compose(
        plan=plan_for("infographic_hero"),
        copy=_copy(),
        blocks={
            "hero": _photo(),
            "details": details,
            "detail_source": "generated+crop-fallback",
            "generated_detail_count": 1,
        },
    )

    assert output == b"infographic"
    assert rendered == [details]


@pytest.mark.parametrize("count", [1, 2, 3])
def test_strict_infographic_accepts_available_real_details(monkeypatch, count) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    rendered = []
    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **kwargs: rendered.append(kwargs["details"]) or b"infographic",
    )
    output = compose(
        plan=plan_for("infographic_hero"), copy=_copy(),
        blocks={
            "hero": _photo(),
            "details": _details(count),
            "detail_source": "generated",
            "generated_detail_count": count,
        },
    )
    assert output == b"infographic"
    assert rendered == [_details(count)]


@pytest.mark.parametrize("source", ["", "source", "crop", "generated+fallback", "generated-missing"])
def test_strict_infographic_rejects_non_generated_sources(monkeypatch, source) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **_k: pytest.fail("非生成细节不得进入渲染"),
    )
    assert not compose(
        plan=plan_for("infographic_hero"), copy=_copy(),
        blocks={
            "hero": _photo(),
            "details": _details(3),
            "detail_source": source,
            "generated_detail_count": 0,
        },
    )


@pytest.mark.parametrize("invalid", [(b"", "Grip"), (b"image", " ")])
def test_strict_infographic_rejects_empty_detail_content_or_label(monkeypatch, invalid) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **_k: pytest.fail("空细节不得进入渲染"),
    )
    assert not compose(
        plan=plan_for("infographic_hero"), copy=_copy(),
        blocks={
            "hero": _photo(),
            "details": [*_details(2), invalid],
            "detail_source": "generated",
            "generated_detail_count": 2,
        },
    )


@pytest.mark.parametrize("count", [1, 2])
def test_selling_details_partial_cards_are_topped_up_to_three(count) -> None:
    hero = _photo()
    specs = [
        DetailSpec(
            feature_id=f"hero-part-{index}",
            part=f"Hero Part {index}",
            crop=(0.25 + index * 0.10, 0.20, 0.75 + index * 0.05, 0.70),
        )
        for index in range(3)
    ]
    base = [(f"selling-{index}".encode(), f"Selling {index}") for index in range(count)]
    seen: list[str] = []
    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=MarketingCopy("Product", bullets=[label for _, label in base]),
        refs=[], hero_override=hero, render=lambda *_a, **_k: pytest.fail("已有 hero 不得重复生成"),
        detail_images=base, verified_detail_images=True, selling_details=True,
        specs_factory=lambda _hero: specs,
        detail_render=lambda _crop, label: seen.append(label) or (b"ai-" + label.encode()),
    )

    assert blocks["strict_details"] is True
    assert len(blocks["details"]) == 3
    assert blocks["details"][:count] == base
    assert len(seen) == 3 - count
    assert blocks["detail_source"] == "generated"
    assert blocks["generated_detail_count"] == 3


def test_selling_details_partial_cards_fill_with_real_crops_when_redraw_fails(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    monkeypatch.setattr(infographic_composer, "render_infographic", lambda *_a, **_k: b"infographic")
    hero = _photo(product_top=0.0, product_bottom=1.0)
    specs = [
        DetailSpec(
            feature_id=f"hero-part-{index}",
            part=f"Hero Part {index}",
            crop=(0.25 + index * 0.10, 0.20, 0.75 + index * 0.05, 0.70),
        )
        for index in range(3)
    ]
    base = [(b"selling-0", "Selling 0"), (b"selling-1", "Selling 1")]
    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=MarketingCopy("Product", bullets=["Selling 0", "Selling 1"]),
        refs=[], hero_override=hero, render=lambda *_a, **_k: pytest.fail("已有 hero 不得重复生成"),
        detail_images=base, verified_detail_images=True, selling_details=True,
        specs_factory=lambda _hero: specs, detail_render=lambda *_args: b"",
    )

    assert len(blocks["details"]) == 3
    assert blocks["generated_detail_count"] == 2
    assert blocks["detail_source"] == "generated+crop-fallback"
    assert compose(plan=plan_for("infographic_hero"), copy=MarketingCopy("Product"), blocks=blocks) == b"infographic"


def test_infographic_omit_detail_can_drop_to_one_but_not_zero() -> None:
    from wh_local.modules.product_processing.service import ProductProcessingService

    service = object.__new__(ProductProcessingService)
    checked: list[bytes] = []

    def qc(image, *_args, **_kwargs):
        checked.append(image)
        return True, []

    service._marketing_qc_composed = qc
    notes: list[str] = []
    omitted: list[int] = []

    # 2 张删掉 1 张问题卡后剩 1 张，允许（有一个就不算失败）。
    result = service._marketing_validate_composed(
        b"composed", ["ref"], "infographic_hero", "S1",
        recompose=lambda *_args: pytest.fail("no layout fallback"),
        alternatives=[], ai_notes=notes,
        recompose_without_detail=lambda index: omitted.append(index) or b"one-card",
        detail_count=2,
        initial_verdict=(False, ["Detail card 2 is blank"]),
    )
    assert result == b"one-card"
    assert omitted == [1]
    assert checked == [b"one-card"]
    assert "marketing:infographic_hero:qc-fallback:omit-detail:2:verified" in notes

    # 1 张时不能再删成 0 张。
    omitted.clear()
    checked.clear()
    result = service._marketing_validate_composed(
        b"composed", ["ref"], "infographic_hero", "S1",
        recompose=lambda *_args: pytest.fail("no layout fallback"),
        alternatives=[], ai_notes=notes,
        recompose_without_detail=lambda index: omitted.append(index) or b"zero-card",
        detail_count=1,
        initial_verdict=(False, ["Detail card 1 is blank"]),
    )
    assert result == b""
    assert omitted == []
    assert checked == []


@pytest.mark.parametrize("failure", ["empty", "exception"])
def test_strict_infographic_render_failure_never_drops_details(monkeypatch, failure) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer, marketing_pipeline

    def render(*_args, **_kwargs):
        if failure == "exception":
            raise RuntimeError("browser missing")
        return b""

    monkeypatch.setattr(infographic_composer, "render_infographic", render)
    monkeypatch.setattr(
        marketing_pipeline, "compose_marketing_image",
        lambda *_a, **_k: pytest.fail("不得用普通海报替代完整信息图"),
    )
    monkeypatch.setattr(
        marketing_pipeline, "compose_callout_ring",
        lambda *_a, **_k: pytest.fail("不得用标注图替代完整信息图"),
    )
    notes = []
    assert not compose(
        plan=plan_for("infographic_hero"), copy=_copy(),
        blocks={"hero": _photo(), "details": _details(3), "detail_source": "generated"},
        callout_parts=_parts(3), engine_notes=notes,
    )
    assert notes == ["infographic_hero:skipped:layout-render-failed"]


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_strict_infographic_build_to_compose_keeps_real_details(monkeypatch, count) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer, marketing_pipeline

    photo = _photo()
    monkeypatch.setattr(
        marketing_pipeline, "fallback_detail_specs",
        lambda *_a, **_k: pytest.fail("严格路径不得切段凑数"),
    )
    specs = [
        DetailSpec(feature_id=f"part-{i}", part=f"Part {i}", crop=(0.3, 0.1 + i * 0.2, 0.7, 0.3 + i * 0.2))
        for i in range(count)
    ]
    generated = []

    def detail(_crop, label):
        generated.append(label)
        return photo + label.encode()

    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=_copy(), refs=[],
        render=lambda *_a, **_k: pytest.fail("已有主图不得重复生成"),
        hero_override=photo, specs_factory=lambda _hero: specs,
        detail_render=detail, detail_images=_details(1),
    )
    assert blocks["strict_details"] is True
    assert blocks["details"] == [(photo + spec.part.encode(), spec.part) for spec in specs]
    assert len(generated) == count
    seen = []
    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **kwargs: seen.append(kwargs["details"]) or b"full-infographic",
    )
    output = compose(plan=plan_for("infographic_hero"), copy=_copy(), blocks=blocks)
    assert bool(output) is (count > 0)
    assert seen == ([blocks["details"]] if count > 0 else [])


@pytest.mark.parametrize("failure", ["empty", "exception"])
def test_strict_infographic_partial_generation_keeps_successful_cards(monkeypatch, failure) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    photo = _photo(product_top=0.0, product_bottom=1.0)
    specs = [
        DetailSpec(
            feature_id=label,
            part=label,
            crop=(0.25 + index * 0.10, 0.20, 0.75 + index * 0.05, 0.70),
        )
        for index, label in enumerate(("Jaw", "Pivot", "Grip"))
    ]

    def detail(_crop, label):
        if label == "Pivot":
            if failure == "exception":
                raise RuntimeError("generation failed")
            return b""
        return photo + label.encode()

    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=_copy(), refs=[],
        render=lambda *_a, **_k: photo, specs_factory=lambda _hero: specs,
        detail_render=detail, detail_mode="generate",
    )
    assert blocks["strict_details"] is True
    assert blocks["detail_source"] == "generated+crop-fallback"
    assert blocks["generated_detail_count"] == 2
    assert len(blocks["details"]) == 3
    rendered = []
    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **kwargs: rendered.append(kwargs["details"]) or b"infographic",
    )
    assert compose(plan=plan_for("infographic_hero"), copy=_copy(), blocks=blocks) == b"infographic"
    assert [label for _content, label in rendered[0]] == ["Jaw", "Grip", "Pivot"]
    assert rendered[0][0][0] == photo + b"Jaw"
    assert rendered[0][1][0] == photo + b"Grip"
    assert rendered[0][2][0]


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_service_infographic_requires_at_least_one_real_detail(monkeypatch, count) -> None:
    """保留真实 build/compose，只隔离模型和持久化，验证服务入口保留实际卡数。"""
    import socket
    from types import SimpleNamespace
    from wh_local.modules.product_processing import doubao_ark, service as service_module
    from wh_local.modules.product_processing.domain import infographic_composer, marketing_pipeline

    photo = _photo()
    parts = [
        {"label": f"Part {i}", "x": 500, "y": 200 + 200 * i}
        for i in range(count)
    ]

    def no_network(*_args, **_kwargs):
        pytest.fail("集成测试不得联网或付费调用模型")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(service_module, "_ai_enabled", lambda: True)
    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", lambda **_kwargs: object())
    monkeypatch.setattr(marketing_pipeline, "render_hero_block", lambda *_a, **_k: photo)
    monkeypatch.setattr(service_module, "_marketing_lift_hero", lambda content: content)
    rendered = []
    monkeypatch.setattr(
        infographic_composer, "render_infographic",
        lambda *_a, **kwargs: rendered.append(kwargs["details"]) or photo,
    )
    persisted = []
    service = object.__new__(service_module.ProductProcessingService)
    service.repository = SimpleNamespace(get_draft=lambda *_a, **_k: {"id": 2, "title": "Pliers", "raw_payload": {}})
    service.assets = SimpleNamespace(save_generated_image=lambda *a, **k: persisted.append(a) or "preview://m")
    service._display_url = str
    service._media_processor = lambda: object()
    service._marketing_reference_values = lambda *_a, **_k: ["reference"]
    service._marketing_pick_references = lambda values, **_k: values
    service._marketing_reference_bytes = lambda _value: photo
    service._marketing_reference_data_url = lambda _value: "data:image/jpeg;base64,AA"
    service._marketing_category_id = lambda **_k: "general"
    service._marketing_judge_reference_urls = lambda _refs: ["data:image/jpeg;base64,AA"]
    service._marketing_qc_composed = lambda *_a, **_k: (True, [])
    service._ensure_marketing_layout_plan = lambda *_a, **_k: {}
    service._marketing_copy = lambda *_a, **_k: _copy()
    selling_detail_calls = []

    def selling_detail_images(_values, *, plans_out, **kwargs):
        selling_detail_calls.append(kwargs)
        plans = [
            {"label": part["label"], "selling_point": f"Visible {part['label']}"}
            for part in parts
        ]
        plans_out.extend(plans)
        return [(photo + plan["label"].encode(), plan["label"]) for plan in plans]

    service._marketing_selling_detail_images = selling_detail_images
    service._marketing_detail_parts = lambda *_a, **_k: parts
    service._marketing_style_detail = lambda _crop, label, **_k: photo + label.encode()
    service._marketing_render = no_network

    if count > 0:
        assert service.generate_marketing_image_api(
            2, "infographic_hero", style_template="dark"
        )["template"] == "infographic_hero"
        assert len(rendered) == len(persisted) == 1
        # 卖点细节卡不足时自动补图，最终固定保持 2-3 张。
        assert 2 <= len(rendered[0]) <= 3
        assert rendered[0][:count] == [(photo + part["label"].encode(), part["label"]) for part in parts]
        assert selling_detail_calls[0]["style_template"] == "dark"
        service._marketing_qc_composed = lambda *_a, **_k: (False, ["商品部件错误"])
        with pytest.raises(service_module.ProductProcessingValidationError):
            service.generate_marketing_image_api(2, "infographic_hero")
        assert len(persisted) == 1
    else:
        with pytest.raises(service_module.ProductProcessingValidationError):
            service.generate_marketing_image_api(2, "infographic_hero")
        assert rendered == persisted == []


def test_verified_details_are_counted_before_early_return() -> None:
    from wh_local.modules.product_processing.domain.marketing_pipeline import (
        plan_for,
        render_blocks,
    )

    details = _details(3)
    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=_copy(), refs=[],
        render=lambda *_args, **_kwargs: pytest.fail("complete verified cards must be reused"),
        hero_override=_photo(), detail_images=details, verified_detail_images=True,
        detail_render=lambda *_args: pytest.fail("complete verified cards must be reused"),
    )

    assert blocks["details"] == details
    assert blocks["generated_detail_count"] == len(details)
    assert compose(
        plan=plan_for("infographic_hero"), copy=_copy(), blocks=blocks,
    ) is not None


def test_strict_infographic_rejects_crop_only_cards(monkeypatch) -> None:
    from types import SimpleNamespace

    from wh_local.modules.product_processing.domain import marketing_pipeline

    monkeypatch.setattr(marketing_pipeline, "crop_reference_bytes", lambda *_args, **_kwargs: _photo())
    monkeypatch.setattr(marketing_pipeline, "detail_crop_usable", lambda _image: True)
    blocks = marketing_pipeline.render_blocks(
        plan=plan_for("infographic_hero"), copy=_copy(), refs=[],
        render=lambda *_args, **_kwargs: b"hero", hero_override=_photo(),
        specs_factory=lambda _hero: [SimpleNamespace(
            crop=(0.1, 0.1, 0.9, 0.9), marker=None, display_label="Handle",
        )],
        detail_render=lambda *_args: b"", detail_mode="generate",
    )

    assert blocks["details"]
    assert blocks["generated_detail_count"] == 0
    assert marketing_pipeline.compose(
        plan=plan_for("infographic_hero"), copy=_copy(), blocks=blocks,
    ) == b""


def test_legacy_infographic_build_marks_compatibility_explicitly(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import infographic_composer

    blocks = render_blocks(
        plan=plan_for("infographic_hero"), copy=_copy(), refs=[],
        render=lambda *_a, **_k: _photo(), detail_images=_details(1),
    )
    assert blocks["strict_details"] is False
    assert blocks["detail_source"] == "source"
    monkeypatch.setattr(infographic_composer, "render_infographic", lambda *_a, **_k: b"legacy")
    assert compose(plan=plan_for("infographic_hero"), copy=_copy(), blocks=blocks) == b"legacy"


def test_compose_infographic_falls_back_to_pil_when_browser_unavailable(monkeypatch) -> None:
    """浏览器挂了不能整张不出：按信息量降级 PIL（引线 > 细节卡 > 标题）。"""
    from wh_local.modules.product_processing.domain import infographic_composer

    def _boom(*_args, **_kwargs):
        raise RuntimeError("browser missing")

    monkeypatch.setattr(infographic_composer, "render_infographic", _boom)

    # 场景版 fallback 保持真实照片主体与克制文案，不拼细节卡。
    notes: list[str] = []
    out = compose(
        plan=plan_for("infographic_details"),
        copy=_copy(),
        blocks={"hero": _photo(), "details": _details(2), "category_id": "hand_tools"},
        callout_parts=_parts(2),
        engine_notes=notes,
        skeleton="S1",
    )
    assert out[:2] == b"\xff\xd8"
    assert notes[-1] == "infographic_details:pil-fallback"

    # 没坐标有细节图：降级成真实细节卡
    notes.clear()
    out = compose(
        plan=plan_for("infographic_details"),
        copy=_copy(),
        blocks={"hero": _photo(), "details": _details(2), "category_id": "hand_tools"},
        engine_notes=notes,
        skeleton="S1",
    )
    assert out[:2] == b"\xff\xd8"
    assert notes[-1] == "infographic_details:pil-fallback"

    # 啥都没有：仍保留细节版式的降级，不再冒充卖点信息图
    notes.clear()
    out = compose(
        plan=plan_for("infographic_details"),
        copy=_copy(),
        blocks={"hero": _photo(), "details": [], "category_id": "hand_tools"},
        engine_notes=notes,
        skeleton="S1",
    )
    assert out[:2] == b"\xff\xd8"
    assert notes[-1] == "infographic_details:pil-fallback"
