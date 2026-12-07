"""HTML/CSS 排版层：数据绑定、降级、真实浏览器渲染。

重点守住三条：
1. 文案/标签必须转义，不能因为商品标题里的 & 或 < 破坏版式；
2. 浏览器不可用时 compose 必须回退 PIL，不能返回空图；
3. HTML 路径能真的渲染出 1600×1600（用真实浏览器验证，环境缺失则跳过）。
"""

from __future__ import annotations

from io import BytesIO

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


def _jpeg(width: int = 200, color=(90, 90, 90)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, width), color).save(buffer, format="JPEG")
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
    assert "repeat(2,1fr)" in html
    assert html.count('class="card"') == 2
    assert 'class="callout-label' not in html
    assert html.count('<text x=') == 2
    marker_svg = html.split('<svg', 1)[1].split('</svg>', 1)[0]
    assert '<path' not in marker_svg
    assert 'top:22%;' in html and 'height:42%;' in html
    assert 'object-fit:contain' in html
    assert html.count('class="card-num"') == 2
    assert 'Precision Cut' in html and 'A &amp; B &lt;Grip&gt;' in html
    assert "data:image/jpeg;base64," in html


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


def test_compose_falls_back_to_pil_when_html_engine_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import wh_local.modules.product_processing.domain.html_composer as html_composer

    def boom(**_kwargs):
        raise RuntimeError("browser missing")

    monkeypatch.setattr(html_composer, "render_feature_cards", boom)

    copy = MarketingCopy(headline="4-IN-1", subline="", bullets=["A", "B"])
    blocks = {
        "hero": _jpeg(),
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


def test_feature_cards_render_in_real_browser() -> None:
    """真实渲染（400×400 提速）。没有可用浏览器时跳过，不把测试环境问题当失败。"""
    from wh_local.modules.product_processing.domain import html_composer

    try:
        content = html_composer.render_feature_cards(
            hero=_jpeg(),
            cards=[(_jpeg(), "Precision Cut"), (_jpeg(), "Comfort Grip")],
            headline="4-IN-1\nMulti-Function",
            callout_parts=[
                {"label": "Precision Cut", "x": 300, "y": 300, "crop": [0.2, 0.2, 0.4, 0.4]},
                {"label": "Comfort Grip", "x": 700, "y": 600, "crop": [0.6, 0.5, 0.8, 0.7]},
            ],
            subline="Cut, strip and crimp with one tool",
            size=400,
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no headless browser available: {exc}")
    finally:
        shutdown_renderer()

    assert content.startswith(b"\xff\xd8"), "默认输出 JPEG，与预览图 image/jpeg 契约一致"
    with Image.open(BytesIO(content)) as image:
        assert image.size == (400, 400)
        assert image.format == "JPEG"


# ── 照片+文案家族 ────────────────────────────────────────────────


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
    # 左图 contain + 同图模糊底；产品两端不再被竖卡裁掉
    assert "object-fit:contain" in html and "filter:blur(30px)" in html
    # 列表撑满整栏（不留底部空白）
    assert "flex:1;min-height:0" in html


def test_skeleton_s2_headline_hero_draws_numbered_markers_on_photo() -> None:
    """侧栏编号 1/2/3 必须在商品图上有对应标注点，不能只在右栏列编号。"""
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

    # 右栏三条编号 + 照片卡内三个同号标注点
    assert html.count("translate(-50%,-50%)") == 3
    assert 'z-index:4">1</span>' in html
    assert 'z-index:4">3</span>' in html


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
