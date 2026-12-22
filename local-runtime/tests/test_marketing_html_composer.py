"""HTML/CSS 排版层：数据绑定、降级、真实浏览器渲染。

重点守住三条：
1. 文案/标签必须转义，不能因为商品标题里的 & 或 < 破坏版式；
2. 浏览器不可用时 compose 必须回退 PIL，不能返回空图；
3. HTML 路径能真的渲染出 1600×1600（用真实浏览器验证，环境缺失则跳过）。
"""

from __future__ import annotations

from io import BytesIO
import base64
import re

import pytest
from PIL import Image

from wh_local.modules.product_processing.domain.html_composer import (
    LAYOUT_TEMPLATES,
    build_feature_cards_html,
    build_marketing_html,
    build_skeleton_html,
    shutdown_renderer,
)
from wh_local.modules.product_processing.domain.marketing_pipeline import (
    MarketingCopy,
    compose,
    plan_for,
)


def _jpeg(width: int = 200, color=(90, 90, 90), *, height: int | None = None) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height or width), color).save(buffer, format="JPEG")
    return buffer.getvalue()


def test_feature_cards_html_binds_callouts_to_crops_and_escapes() -> None:
    html = build_feature_cards_html(
        hero=_jpeg(),
        cards=[(_jpeg(), "Precision Cut"), (_jpeg(), "A & B <Grip>")],
        headline="4-IN-1\nMulti-Function",
        callout_parts=[
            {"label": "Precision Cut", "x": 300, "y": 300, "crop": [0.2, 0.2, 0.4, 0.4]},
            {"label": "A & B <Grip>", "x": 700, "y": 600, "crop": [0.6, 0.5, 0.8, 0.7]},
        ],
        subline="Cut, strip & crimp",
        size=800,
    )

    assert "width:800px" in html
    assert "4-IN-1<br><span>Multi-Function</span>" in html
    assert "A &amp; B &lt;Grip&gt;" in html
    assert "Cut, strip &amp; crimp" in html
    assert 'class="stage side-rail"' in html
    assert html.count('class="card detail-card"') == 2
    assert 'class="callout-label' not in html
    assert html.count('<text x=') == 2
    marker_svg = html.split('<svg', 1)[1].split('</svg>', 1)[0]
    assert '<path' not in marker_svg
    assert 'object-fit:cover' in html
    assert html.count('class="card-num"') == 2
    assert 'Precision Cut' in html and 'A &amp; B &lt;Grip&gt;' in html
    assert "data:image/jpeg;base64," in html


def test_feature_card_numbers_are_positioned_within_each_card() -> None:
    """绝对定位的编号必须由各自细节卡定位，不能全部叠在舞台左上角。"""
    html = build_feature_cards_html(
        hero=_jpeg(),
        cards=[(_jpeg(), f"Detail {index}") for index in range(4)],
        headline="Product Details",
        callout_parts=[
            {"label": f"Detail {index}", "x": 200 + index * 150, "y": 500}
            for index in range(4)
        ],
    )

    assert '.hero, .detail-card { position:absolute;' in html
    assert '.card-num { position:absolute;' in html
    cards = re.findall(
        r'<div class="card detail-card" style="left:(\d+)px;top:(\d+)px;[^\"]+">'
        r'<img[^>]+><span class="card-num">(\d+)</span>', html,
    )
    assert [number for _, _, number in cards] == ["1", "2", "3", "4"]
    assert len({x for x, _, _ in cards}) == 4
    assert len({y for _, y, _ in cards}) == 1


def test_feature_cards_square_hero_fills_wide_slot_instead_of_lone_square() -> None:
    """方形主图 + 4 张底排卡：主图槽位整条铺满（镜像延展 + 柔边），不再只留中间一个方块。"""
    hero = _jpeg(400, color=(120, 120, 120))
    parts = [{"label": f"Detail {index}", "x": 200 + index * 150, "y": 500} for index in range(4)]
    html = build_feature_cards_html(
        hero=hero,
        cards=[(_jpeg(), part["label"]) for part in parts],
        headline="Product Details",
        callout_parts=parts,
        size=800,
    )
    assert 'class="stage bottom-row"' in html
    slot = re.search(
        r'<div class="hero" style="left:[\d.]+px;top:[\d.]+px;width:([\d.]+)px;height:([\d.]+)px">',
        html,
    )
    assert slot
    slot_w, slot_h = float(slot.group(1)), float(slot.group(2))
    assert slot_w > slot_h * 1.2
    photo = re.search(r'<img class="hero-photo" src="data:image/jpeg;base64,([^"]+)"', html)
    assert photo
    with Image.open(BytesIO(base64.b64decode(photo.group(1)))) as composed:
        assert (composed.width, composed.height) == (round(slot_w), round(slot_h))
        # 槽位四角由同源延展图铺满（纯灰主图），不再是白底孤立方块。
        assert min(composed.getpixel((2, 2))) < 200


def test_feature_cards_requires_one_callout_per_real_crop() -> None:
    # 不足不硬凑：真实细节裁片与准确点位必须一一对应。
    with pytest.raises(ValueError):
        build_feature_cards_html(hero=_jpeg(), cards=[(_jpeg(), "Only")], headline="X")
    html = build_feature_cards_html(
        hero=_jpeg(),
        cards=[(_jpeg(), "Only")],
        headline="X",
        callout_parts=[{"label": "Only", "x": 400, "y": 350, "crop": [0.3, 0.25, 0.5, 0.45]}],
    )
    assert html
    with pytest.raises(ValueError):
        build_feature_cards_html(hero=_jpeg(), cards=[], headline="X", callout_parts=[])


@pytest.mark.parametrize("hero", [_jpeg(400, height=200), _jpeg(200, height=400)], ids=["bottom-row", "side-rail"])
def test_compose_falls_back_to_pil_when_html_engine_fails(monkeypatch: pytest.MonkeyPatch, hero: bytes) -> None:
    import wh_local.modules.product_processing.domain.html_composer as html_composer

    def boom(**_kwargs):
        raise RuntimeError("browser missing")

    monkeypatch.setattr(html_composer, "render_feature_cards", boom)

    copy = MarketingCopy(headline="4-IN-1", subline="", bullets=["A", "B"])
    blocks = {
        "hero": hero,
        "details": [(_jpeg(), "A"), (_jpeg(), "B")],
        "callout_parts": [
            {"label": "A", "x": 300, "y": 300, "crop": [0.2, 0.2, 0.4, 0.4]},
            {"label": "B", "x": 700, "y": 600, "crop": [0.6, 0.5, 0.8, 0.7]},
        ],
    }
    notes: list[str] = []

    composed = compose(
        plan=plan_for("feature_cards"), copy=copy, blocks=blocks, engine_notes=notes
    )

    assert composed, "HTML 失败时必须回退 PIL，不能返回空图"
    assert notes == ["feature_cards:callout-pil"]
    assert Image.open(BytesIO(composed)).size == (1600, 1600)


@pytest.mark.parametrize("hero", [_jpeg(400, height=200), _jpeg(200, height=400)], ids=["bottom-row", "side-rail"])
def test_feature_cards_render_in_real_browser(hero: bytes) -> None:
    """真实渲染（400×400 提速）。没有可用浏览器时跳过，不把测试环境问题当失败。"""
    from wh_local.modules.product_processing.domain import html_composer
    from wh_local.modules.product_processing.domain.premium_composer import feature_cards_layout

    parts = [
        {"label": "Precision Cut", "x": 300, "y": 300},
        {"label": "Comfort Grip", "x": 700, "y": 600},
    ]
    try:
        content = html_composer.render_feature_cards(
            hero=hero,
            cards=[(_jpeg(color=(42, 92, 170)), "Precision Cut"), (_jpeg(color=(47, 136, 75)), "Comfort Grip")],
            headline="4-IN-1\nMulti-Function",
            callout_parts=parts,
            subline="Cut, strip and crimp with one tool",
            size=400,
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no headless browser available: {exc}")
    finally:
        shutdown_renderer()

    assert content.startswith(b"\xff\xd8"), "默认输出 JPEG，与预览图 image/jpeg 契约一致"
    with Image.open(BytesIO(hero)) as source:
        layout = feature_cards_layout(source, parts, 400, title_lines=2, subline=True)
    with Image.open(BytesIO(content)) as image:
        assert image.size == (400, 400)
        assert image.format == "JPEG"
        for _, x, y in layout.markers:
            r, g, b = image.getpixel((round(x) - 4, round(y)))
            assert r > g + 40 and r > b + 40
        for (x, y, width, _), channel in zip(layout.tiles, (2, 1), strict=True):
            pixel = image.getpixel((x + width // 2, y + 40))
            assert pixel[channel] == max(pixel)


@pytest.mark.parametrize("frame", ["minimal", "soft", "geometric", "editorial"])
def test_product_visual_design_frame_and_full_background(frame) -> None:
    from wh_local.modules.product_processing.domain import html_composer

    html = html_composer.build_feature_cards_html(
        hero=_jpeg(), cards=[(_jpeg(), "Grip")], headline="Product Details",
        callout_parts=[{"label": "Grip", "x": 500, "y": 500}], size=400,
        visual_design={
            "palette": {"accent": "#3175a4", "text": "#24272b"},
            "font_pair": ["Georgia,serif", "Arial,sans-serif"],
            "frame_style": frame, "icon_style": "geometric",
        },
        background_bytes=_jpeg(color=(192, 206, 216)),
    )
    assert f"frame-{frame}" in html
    assert "has-background" in html and 'class="background-photo"' in html
    assert 'class="background-wash"' in html
    assert ".stage.has-background > svg { z-index:3; }" in html
    assert "Georgia,serif" in html and "#3175a4" in html
    assert "@@" not in html


def test_product_visual_design_renders_background_and_visible_markers() -> None:
    from wh_local.modules.product_processing.domain import html_composer
    from wh_local.modules.product_processing.domain.premium_composer import feature_cards_layout

    hero = _jpeg(400, height=200)
    parts = [{"label": "Grip", "x": 500, "y": 500}]
    try:
        content = html_composer.render_feature_cards(
            hero=hero, cards=[(_jpeg(color=(42, 92, 170)), "Grip")],
            headline="Product Details", callout_parts=parts, size=400,
            visual_design={
                "palette": {"accent": "#c53232", "mark_text": "#ffffff"},
                "frame_style": "geometric", "icon_style": "geometric",
            },
            background_bytes=_jpeg(color=(192, 206, 216)),
        )
    except Exception as exc:
        pytest.skip(f"浏览器不可用: {exc}")
    finally:
        shutdown_renderer()
    layout = feature_cards_layout(Image.open(BytesIO(hero)), parts, 400, title_lines=1)
    with Image.open(BytesIO(content)) as image:
        assert image.size == (400, 400)
        for _, x, y in layout.markers:
            r, g, b = image.getpixel((round(x) - 4, round(y)))
            assert r > g + 40 and r > b + 40


# ── 照片+文案家族 ────────────────────────────────────────────────


def test_headline_hero_is_a_large_complete_product_photo_with_one_title() -> None:
    from wh_local.modules.product_processing.domain.html_composer import build_marketing_html

    html = build_marketing_html(
        template="headline_hero", hero=_jpeg(), headline="Full Product View",
        subline="Ignored in this layout", bullets=["No cards"], size=800,
    )
    assert 'class="stage headline"' in html
    assert 'class="hero"' in html and "object-fit:contain" in html
    assert 'class="chips"' not in html and 'class="case' not in html
    assert "Full Product View" in html
    assert "Ignored in this layout" not in html


def test_marketing_html_covers_all_photo_layouts() -> None:
    assert set(LAYOUT_TEMPLATES) == {
        "headline_hero", "action_proof", "icon_grid", "material_strip", "use_cases",
        "side_rail",
    }


def test_marketing_html_centers_headline_and_binds_bullets() -> None:
    html = build_marketing_html(
        template="icon_grid",
        hero=_jpeg(),
        headline="Built For\nThe Hard Jobs",
        subline="Drop-forged steel",
        bullets=["Steel Grip", "Wide Jaw <XL>"],
        size=800,
    )

    assert 'class="band"' in html and 'class="photo"' in html
    assert "Built For<br><span>The Hard Jobs</span>" in html
    # icon_grid 不画副文案；短词给几个画几个（不凭空造卖点）
    assert 'class="sub"' not in html
    assert html.count('class="chip"') == 2
    assert "Steel Grip" in html and "Wide Jaw &lt;XL&gt;" in html
    assert "<svg" in html


def test_marketing_html_never_fabricates_placeholder_bullets() -> None:
    # 不编造卖点：没有真实 bullets 时一个 chip 都不画（不再兜底占位词）。
    html = build_marketing_html(
        template="icon_grid", hero=_jpeg(), headline="Tough", subline="", bullets=[]
    )
    assert html.count('class="chip"') == 0


def test_side_rail_renders_numbered_benefits_and_keeps_product_complete() -> None:
    """侧栏版式：右侧是 1/2/3 编号优点（不再画图标小图），左侧照片 contain 不裁商品。"""
    html = build_marketing_html(
        template="side_rail",
        hero=_jpeg(),
        headline="Small Size Big Control",
        subline="Compact compound-leverage pliers",
        bullets=["Fast Cut", "Comfort Grip"],
        benefits=[
            ("Fast Cut", "Cuts wire cleanly in one squeeze"),
            ("Comfort Grip", "No slip even with oily hands"),
        ],
        size=800,
    )

    assert 'class="rb-num">1<' in html and 'class="rb-num">2<' in html
    assert "Cuts wire cleanly in one squeeze" in html
    # 编号清单整体撑满右栏（不留底部空白）
    assert "rail-cards" in html and "flex:1" in html
    # 左侧照片卡 contain + 同图模糊底，长条产品两端不再被竖卡裁掉
    assert "object-fit:contain" in html and "card-photo" in html
    assert 'class="card-bg"' in html


def test_side_rail_falls_back_to_bullets_when_benefits_missing() -> None:
    """LLM 没给 benefits 时用短词补位，仍然渲染编号清单（不退回图标）。"""
    html = build_marketing_html(
        template="side_rail",
        hero=_jpeg(),
        headline="Tough",
        subline="",
        bullets=["Fast Cut", "Comfort Grip", "Rust Proof"],
        size=800,
    )

    assert html.count('class="rb-num"') == 3
    assert "rail-card " not in html and 'class="rail-card"' not in html


def test_skeleton_s2_uses_numbered_benefits_and_keeps_product_complete() -> None:
    """S2 左右分栏（精选实际链路）：右侧编号优点撑满整栏，左侧照片 contain 不裁产品。"""
    html = build_skeleton_html(
        template="feature_cards",
        skeleton="S2",
        hero=_jpeg(),
        headline="Compact Size, Serious Cutting Power",
        bullets=["Wire Cutter Head"],
        benefits=[
            ("Precise Cut", "Cuts cleanly through 2.5mm wire"),
            ("Comfort Grip", "No slip even with oily hands"),
        ],
        details=[(_jpeg(), "Wire Cutter Head")],
        size=800,
        category_id="hand_tools",
    )

    # 编号 1/2 替代图标 badge；每条都带买家收益解释
    assert ">1</span>" in html and ">2</span>" in html
    assert "Cuts cleanly through 2.5mm wire" in html
    assert "svg" not in html.split("left:63%")[1], "右栏不再画渐变小图标"
    # 左图 contain + 干净暖灰渐变底，长条产品两端不被裁切
    assert "object-fit:contain" in html and "radial-gradient(ellipse" in html
    assert "filter:blur(30px)" not in html
    # 右侧卡片保持受控高度并在栏内均衡分布
    assert "minmax(148px,210px)" in html
    assert "align-content:center" in html and "width:100%" in html


def test_skeleton_s2_headline_hero_keeps_rail_numbers_without_fake_photo_markers() -> None:
    """headline_hero S2 保留右栏编号，不按 bbox 为无坐标卖点伪造图上点。"""
    html = build_skeleton_html(
        template="headline_hero",
        skeleton="S2",
        hero=_jpeg(),
        headline="Cozy Up This Winter",
        bullets=["Warm Ear Coverage"],
        benefits=[
            ("Warm Ear Coverage", "Full coverage against cold wind"),
            ("Slim Face Shape", "Relaxed silhouette"),
            ("Versatile Styling", "Pairs with everyday outfits"),
        ],
        size=800,
        category_id="apparel_accessories",
    )

    assert html.count(">1</span>") == 1
    assert html.count(">2</span>") == 1
    assert html.count(">3</span>") == 1
    assert "translate(-50%,-50%)" not in html


@pytest.mark.parametrize("mode", ["side-rail", "bottom-row"])
def test_feature_cards_maps_markers_to_displayed_subject_after_trimming(mode: str) -> None:
    from PIL import ImageDraw

    from wh_local.modules.product_processing.domain.premium_composer import feature_cards_layout

    subject = Image.new("RGB", (400, 400), "white")
    box = (86, 40, 174, 360) if mode == "side-rail" else (40, 86, 360, 174)
    ImageDraw.Draw(subject).rectangle(box, fill=(70, 70, 70))
    buffer = BytesIO()
    subject.save(buffer, format="JPEG")
    hero_bytes = buffer.getvalue()
    points = [{"x": 320, "y": 300}, {"x": 350, "y": 390}]
    html = build_feature_cards_html(
        hero=hero_bytes, cards=[(_jpeg(), "First"), (_jpeg(), "Second")],
        headline="Precise Detail", callout_parts=points, size=800,
    )

    assert f'class="stage {mode}"' in html
    assert 'class="hero-photo"' in html
    with Image.open(BytesIO(hero_bytes)) as source:
        layout = feature_cards_layout(source, points, 800, title_lines=1)
    slot = re.search(
        r'<div class="hero" style="left:([\d.]+)px;top:([\d.]+)px;'
        r'width:([\d.]+)px;height:([\d.]+)px">', html,
    )
    assert slot
    assert tuple(map(float, slot.groups())) == pytest.approx(layout.hero_slot, abs=.1)
    markers = re.findall(r'<circle cx="([\d.]+)" cy="([\d.]+)"', html)
    assert len(markers) == len(points)
    for (x, y), (_number, mx, my) in zip(markers, layout.markers, strict=True):
        assert float(x) == pytest.approx(mx, abs=.1)
        assert float(y) == pytest.approx(my, abs=.1)
    cards = re.findall(r'class="card detail-card" style="left:(\d+)px;top:(\d+)px;', html)
    shared_axis = 0 if mode == "side-rail" else 1
    assert len({card[shared_axis] for card in cards}) == 1


@pytest.mark.parametrize("theme", ["auto", "bright", "dark"])
@pytest.mark.parametrize("with_content", [False, True])
def test_headline_s4_defaults_to_contain_in_all_themes(theme, with_content) -> None:
    html = build_skeleton_html(
        template="headline_hero", skeleton="S4", hero=_jpeg(), headline="Full Product",
        style_template=theme,
        benefits=[("Full View", "Keep both ends visible")] if with_content else [],
        size=800,
    )
    foreground = [tag for tag in re.findall(r"<img\b[^>]+>", html) if "filter:" not in tag]
    assert foreground
    assert all("object-fit:contain" in tag for tag in foreground)


def test_headline_s4_preserves_bright_photo_window() -> None:
    html = build_skeleton_html(
        template="headline_hero", skeleton="S4", hero=_jpeg(), headline="Full Product",
        style_template="bright", benefits=[("Full View", "Keep both ends visible")],
    )
    assert "left:7%;top:4%;width:86%;height:62%" in html
    assert "object-fit:contain" in html


@pytest.mark.parametrize("theme", ["bright", "dark"])
def test_other_s4_templates_keep_existing_cover_default(theme) -> None:
    html = build_skeleton_html(
        template="icon_grid", skeleton="S4", hero=_jpeg(), headline="Features",
        bullets=["Grip"], style_template=theme,
    )
    foreground = [tag for tag in re.findall(r"<img\b[^>]+>", html) if "filter:" not in tag]
    assert foreground
    assert all("object-fit:cover" in tag for tag in foreground)


@pytest.mark.parametrize("failure", ["empty", "exception"])
def test_headline_s4_pil_fallback_keeps_contain(monkeypatch, failure) -> None:
    from wh_local.modules.product_processing.domain import html_composer, marketing_pipeline

    def render(**kwargs):
        assert kwargs["contain"] is True
        if failure == "exception":
            raise RuntimeError("browser missing")
        return b""

    def fallback(*args, **kwargs):
        assert kwargs["contain"] is True
        return b"complete-product"

    monkeypatch.setattr(html_composer, "render_skeleton", render)
    monkeypatch.setattr(marketing_pipeline, "compose_band_skeleton", fallback)
    assert compose(
        plan=plan_for("headline_hero"), copy=MarketingCopy(headline="Full Product"),
        blocks={"hero": _jpeg()}, skeleton="S4",
    ) == b"complete-product"


def test_icons_follow_label_semantics() -> None:
    """图标跟卖点语义走：齿轮=耐用、羽毛=轻便，而不是按序号轮换。"""
    from wh_local.modules.product_processing.domain.premium_composer import (
        icon_name_for_label,
    )

    assert icon_name_for_label("Heavy Duty Steel") == "gear"
    assert icon_name_for_label("Lightweight & Portable") == "feather"
    assert icon_name_for_label("Rust Proof") == "droplet"
    assert icon_name_for_label("Fast Cutting") == "zap"
    # 同一卖点必须稳定同图标（不能 hash 抖动）
    assert icon_name_for_label("Heavy Duty Steel", 3) == "gear"
    # 没语义命中才按序号轮换
    assert icon_name_for_label("Mystery", 0) != icon_name_for_label("Mystery", 1)

    html = build_marketing_html(
        template="icon_grid",
        hero=_jpeg(),
        headline="Tough",
        subline="",
        bullets=["Lightweight Build", "Heavy Duty Steel"],
    )
    # feather（羽毛路径）与 gear（圆+辐条）各出现一次
    assert "M38 10c-8-4" in html
    assert 'circle cx="24" cy="24" r="7"' in html


def test_marketing_html_material_strip_renders_pills() -> None:
    html = build_marketing_html(
        template="material_strip",
        hero=_jpeg(),
        headline="Rust Proof",
        subline="Marine grade steel",
        bullets=["Steel", "Aluminum", "Wood", "PVC"],
    )

    assert 'class="top "' in html
    assert html.count('class="pill"') == 4
    assert "<span>" not in html  # 单行标题不产生强调 span


def test_marketing_html_rejects_unknown_template_and_empty_hero() -> None:
    with pytest.raises(ValueError):
        build_marketing_html(template="nope", hero=_jpeg(), headline="X")
    with pytest.raises(ValueError):
        build_marketing_html(template="headline_hero", hero=b"", headline="X")


def test_marketing_compose_falls_back_to_pil_when_engine_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wh_local.modules.product_processing.domain.html_composer as html_composer

    def boom(**_kwargs):
        raise RuntimeError("browser missing")

    monkeypatch.setattr(html_composer, "render_marketing", boom)

    copy = MarketingCopy(headline="4-IN-1", subline="One tool", bullets=["A", "B"])
    notes: list[str] = []
    composed = compose(
        plan=plan_for("headline_hero"),
        copy=copy,
        blocks={"hero": _jpeg()},
        engine_notes=notes,
    )

    assert composed
    assert notes == ["headline_hero:pil"]
    assert Image.open(BytesIO(composed)).size == (1600, 1600)


def test_marketing_layout_renders_in_real_browser() -> None:
    from wh_local.modules.product_processing.domain import html_composer
    from wh_local.modules.product_processing.infrastructure.preview_image_files import (
        validate_preview_image,
    )

    try:
        for template in LAYOUT_TEMPLATES:
            content = html_composer.render_marketing(
                template=template,
                hero=_jpeg(),
                headline="Built For\nThe Hard Jobs",
                subline="Drop-forged steel with a grip that never slips",
                bullets=["Steel Grip", "Wide Jaw", "Hardened", "Lifetime"],
                size=400,
            )
            assert content.startswith(b"\xff\xd8"), template
            with Image.open(BytesIO(content)) as image:
                assert image.size == (400, 400), template
                assert image.format == "JPEG", template
            # 生产上按 image/jpeg + .jpg 落盘；PNG 会被预览校验直接拒绝（任务 55 的故障）。
            decoded = validate_preview_image(content, "image/jpeg")
            assert decoded.content_type == "image/jpeg"
            assert decoded.suffix == ".jpg"
    except AssertionError:
        raise
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no headless browser available: {exc}")
    finally:
        shutdown_renderer()
