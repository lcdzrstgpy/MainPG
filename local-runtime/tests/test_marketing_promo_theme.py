"""促销排版：所有品类统一暗色排版，强调色跟随商品主色/品类色。"""

from __future__ import annotations

from io import BytesIO
import json

import pytest

from PIL import Image, ImageDraw

from wh_local.modules.product_processing.domain.html_composer import (
    _promo_palette,
    build_skeleton_html,
    promo_theme,
)
from wh_local.modules.product_processing.domain.marketing_gen import build_prompt


def _jpeg(width: int = 320, color=(40, 42, 46)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, width), color).save(buffer, format="JPEG")
    return buffer.getvalue()


@pytest.mark.parametrize("skeleton", ["S3", "S4"])
@pytest.mark.parametrize("promo", [True, False])
def test_contain_repair_reaches_actual_photo_css(monkeypatch, skeleton, promo) -> None:
    from wh_local.modules.product_processing.domain import html_composer

    monkeypatch.setattr(html_composer, "promo_theme", lambda *args, **kwargs: promo)
    html = build_skeleton_html(
        template="headline_hero", skeleton=skeleton, hero=_jpeg(),
        headline="Cut Cleanly", bullets=["Steel Blades", "Comfort Grip"], contain=True,
    )
    # Any blurred backdrop may still cover; the foreground product must contain.
    assert "object-fit:contain" in html


BULLETS = ["Ratchet Lock", "Forged Steel", "1.4in Jaw Opening", "Comfort Grip"]
PARTS = [
    {"label": "RATCHET LOCK", "x": 500, "y": 320},
    {"label": "1.4IN JAW OPENING", "x": 420, "y": 500},
    {"label": "FORGED STEEL", "x": 620, "y": 820},
    {"label": "COMFORT GRIP", "x": 560, "y": 700},
]


@pytest.mark.parametrize("set_count,pieces", [(1, ()), (2, ("Scissors", "Pouch"))])
def test_infographic_copy_prompts_require_complete_buyer_benefits(set_count, pieces) -> None:
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_copy_messages,
        build_copy_set_messages,
    )

    single = build_copy_messages(
        "Paper Scissors", "office_stationery", "infographic_hero",
        set_count=set_count, set_pieces=pieces,
    )[1]["content"]
    assert "exactly 3 complete, distinct buyer-benefit sentences" in single
    assert "6 to 16 words and max 120 characters" in single
    assert "supported by the product facts" in single
    assert "SHORT feature labels" not in single
    assert "take precedence over piece-name bullets" in single

    mixed = build_copy_set_messages(
        "Paper Scissors", "office_stationery", ["feature_cards", "infographic_hero"],
        set_count=set_count, set_pieces=pieces,
    )[1]["content"]
    assert "For key infographic_hero only:" in mixed
    assert "exactly 3 complete, distinct buyer-benefit sentences" in mixed
    assert "For all other keys:" in mixed
    assert "SHORT feature labels" in mixed
    assert "sentence rule overrides short labels and piece-name bullets" in mixed

    short = build_copy_messages(
        "Paper Scissors", "office_stationery", "feature_cards", bullet_count=4,
    )[1]["content"]
    assert "4 SHORT feature labels" in short
    assert "complete, distinct buyer-benefit sentences" not in short
    short_set = build_copy_set_messages(
        "Paper Scissors", "office_stationery", ["feature_cards"], bullet_count=4,
    )[1]["content"]
    assert "4 SHORT feature labels" in short_set
    assert "complete, distinct buyer-benefit sentences" not in short_set


@pytest.mark.parametrize("as_set", [False, True])
def test_infographic_copy_preserves_sentences_through_parser_and_html(as_set) -> None:
    from wh_local.modules.product_processing.domain.infographic_composer import (
        build_infographic_html,
    )
    from wh_local.modules.product_processing.domain.premium_prompts import (
        parse_copy_response,
        parse_copy_set_response,
    )

    sentences = [
        "The sharp steel blades cut paper cleanly for neat edges on everyday craft projects.",
        "The handle\u2019s wide loops leave room for your fingers during longer cutting tasks.",
        "Keep the compact scissors close\u2011by for quick paper cutting at your desk.",
    ]
    item = {
        "key": "infographic_hero",
        "headline": "Clean Cuts For Everyday Crafts",
        "subline": "Sharp steel blades help you cut paper with clean edges",
        "bullets": [*sentences, "中文卖点", "\u0441lean cuts"],
    }
    if as_set:
        parsed = parse_copy_set_response(json.dumps({"copies": [item]}), ["infographic_hero"])
        copy = parsed["infographic_hero"]
    else:
        copy = parse_copy_response(json.dumps(item))
    assert copy is not None
    expected = [sentences[0], sentences[1].replace("\u2019", "'"), sentences[2].replace("\u2011", "-")]
    assert copy.bullets == expected
    assert len(copy.bullets[0]) > 60

    html = build_infographic_html(
        "infographic_hero", hero=_jpeg(), copy=copy,
        details=[(_jpeg(), "Steel Blades"), (_jpeg(), "Handle Loops")],
        size=800,
    )
    from html import escape

    benefit_html = html.split('<div class="benefits">', 1)[1].split('<div class="cases ', 1)[0]
    for sentence in expected:
        assert f"<b>{escape(sentence)}</b>" in benefit_html
    assert "Steel Blades" not in benefit_html
    assert "Handle Loops" not in benefit_html
    assert "Steel Blades" in html and "Handle Loops" in html


def test_promo_theme_follows_category_brightness() -> None:
    """auto 默认全亮（不出暗黑环境图）；暗色版式只在显式选 dark 时用。"""
    for category in (
        "hand_tools",
        "auto_accessories",
        "sports_outdoor",
        "passive_tech",
        "general",
        "",
        "apparel_accessories",
        "beauty_tools",
        "home_kitchen",
        "pet_supplies",
        "office_stationery",
    ):
        assert not promo_theme(category), f"{category} auto 不应再用暗色版式"
    assert promo_theme("hand_tools", style_template="dark")
    assert promo_theme("apparel_accessories", style_template="dark")


def test_promo_palette_follows_product_then_category() -> None:
    neutral = _jpeg(color=(120, 120, 120))
    kitchen = _promo_palette("home_kitchen", neutral)
    tools = _promo_palette("hand_tools", neutral)
    assert kitchen["accent"] != tools["accent"], "中性商品回落到各自的品类色"

    red = _jpeg(color=(200, 30, 40))
    red_palette = _promo_palette("hand_tools", red)
    assert red_palette["accent"].lower() != tools["accent"].lower(), (
        "有彩色商品时强调色跟随商品主色，而不是固定橙色"
    )


def test_infographic_headline_uses_product_color_over_scene_background() -> None:
    from wh_local.modules.product_processing.domain.infographic_composer import build_infographic_html
    from wh_local.modules.product_processing.domain.premium_composer import MarketingCopy

    accents = []
    for color, backdrop in (((213, 24, 39), (23, 53, 128)), ((80, 160, 37), (130, 67, 25))):
        image = Image.new("RGB", (320, 320), backdrop)
        ImageDraw.Draw(image).rectangle((110, 55, 225, 270), fill=color)
        buffer = BytesIO()
        image.save(buffer, format="JPEG")
        hero = buffer.getvalue()
        palette = _promo_palette("hand_tools", hero)
        accents.append(palette["accent"])
        html = build_infographic_html("infographic_hero", hero=hero, copy=MarketingCopy("Product View"))
        assert f'--acc2:{palette["dark"]}' in html
        assert "<span>Product View</span>" in html
        for style in ("auto", "bright", "white", "lifestyle"):
            prompt = build_prompt("infographic_hero", "hand_tools", style_template=style)
            assert "bold vertical presentation" in prompt
            assert "most of the canvas" in prompt
            assert "side text panel" in prompt
            assert "3-5% safety margin" in prompt
    red, green = [tuple(bytes.fromhex(value[1:])) for value in accents]
    assert red[0] > max(red[1:]) and green[1] > max(green[0], green[2])


def test_promo_skeleton_uses_dark_theme_with_palette_vars() -> None:
    html = build_skeleton_html(
        template="callout_ring",
        skeleton="S3",
        hero=_jpeg(),
        headline='9" Ratchet Self-Locking Pliers',
        subline="Powerful Grip for Everyday Repairs",
        bullets=BULLETS,
        callout_parts=PARTS,
        category_id="hand_tools",
        style_template="dark",
    )
    assert "PREMIUM DETAILS" in html
    assert "var(--acc)" in html
    assert "--acc:" in html
    assert "font-style:italic" in html
    assert "-webkit-text-stroke" in html
    # 暗色舞台，不再出现浅色编辑风的信息带底色
    assert "background:#08090b" in html
    assert "#fbf9f5" not in html
    # 四角圆形细节卡：每个部位一条标签
    assert html.count("RATCHET LOCK") >= 1
    assert html.count("1.4IN JAW OPENING") >= 1


def test_promo_band_layout_keeps_feature_cards() -> None:
    html = build_skeleton_html(
        template="feature_cards",
        skeleton="S1",
        hero=_jpeg(),
        headline="4-IN-1 Multi-Function Pliers",
        bullets=BULLETS,
        details=[(_jpeg(120), "Wire Stripping"), (_jpeg(120), "Cutting")],
        category_id="hand_tools",
        style_template="dark",
    )
    assert "PRODUCT DETAILS" in html
    assert "// BUILT TO PERFORM" in html
    assert html.count("Wire Stripping") >= 1
    assert "height:36%" in html


@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4"])
def test_candidate_qc_checks_photo_layer_not_finished_layout(skeleton) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        verify_candidate_messages,
        verify_composed_messages,
    )

    candidate = verify_candidate_messages(["reference"], "candidate", skeleton)
    text = candidate[1]["content"][-1]["text"]
    assert "photographic product layer, NOT a finished marketing layout" in text
    assert "no added text, labels, graphics, inset photo or collage" in text
    assert "fully visible, never cropped, with usable empty margins" in text
    assert "typography is added separately during local composition" in text
    assert "their absence, blur or altered spelling is NOT a failure" in text
    for final_requirement in (
        "clean text band across the bottom",
        "text column on the right",
        "text above and below",
        "headline and labels are readable",
        "labels do not overflow",
    ):
        assert final_requirement not in text
    assert "before local marketing composition" in candidate[0]["content"]

    composed = verify_composed_messages(["reference"], "composed", skeleton)
    composed_text = composed[1]["content"][-1]["text"]
    assert "headline and labels are readable" in composed_text
    assert "intentional and allowed" in composed_text
    assert "Reject fabricated product lettering" in composed_text
    for rules in (text, composed_text):
        assert "person (including earrings) is not a product part" in rules
        assert "For wigs, compare the wig itself" in rules
        assert "wig length, color, bangs, hairline or style" in rules
        assert "camera angle, placement and perspective are NOT" in rules
        assert "Brand text, logos, engravings and tiny printed markings may be blurred or differ" in rules
    preferred = verify_candidate_messages(
        ["reference"], "candidate", skeleton, usage_action="show the product in everyday use",
    )[1]["content"][-1]["text"]
    assert "not a pass/fail requirement" in preferred
    assert "required use action not visible" not in preferred
    cards = verify_composed_messages(["reference"], "composed", skeleton, template="feature_cards")
    assert "accept a complete hero with a separate caption and no markers" in cards[1]["content"][-1]["text"]
    expected_layout = {
        "S1": "clean text band across the bottom",
        "S2": "text column on the right",
        "S3": "separately added marketing typography",
        "S4": "text above and below",
    }
    assert expected_layout[skeleton] in composed_text


@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4"])
def test_composed_qc_allows_part_numbers_minor_edge_contact_and_reliable_cards(skeleton) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import verify_composed_messages

    text = verify_composed_messages(
        ["reference"], "composed", skeleton, people_ok=True, template="infographic_hero"
    )[1]["content"][-1]["text"]

    assert "small numbered part markers on the product are allowed" in text
    assert "no text or graphic covers the product" not in text
    assert "Reject obvious clipping of the main product or key structure" in text
    assert "Minor edge contact or clipping of decorative details alone is not a failure" in text
    assert "even one endpoint" not in text
    assert "1-3 reliable real-detail close-up cards" in text
    assert "do not demand three cards" in text
    assert "Visible blank or unreliable cards fail" in text
    assert "White or Black American-market visible appearance" in text
    assert "never use an East Asian-looking face" in text
    assert "Lighting, white-balance shifts and minor perspective differences are allowed" in text


def test_feature_cards_qc_distinguishes_retail_tags_and_layout_markers():
    from wh_local.modules.product_processing.domain.marketing_gen import (
        verify_candidate_messages,
        verify_composed_messages,
    )
    from wh_local.modules.product_processing.domain.text_policy import TEXT_POLICY

    candidate = verify_candidate_messages(["reference"], "candidate", "S4")
    composed = verify_composed_messages(["reference"], "composed", "S4", template="feature_cards")
    photo_rule = candidate[1]["content"][-1]["text"]
    composed_rule = composed[1]["content"][-1]["text"]
    assert "KEEP attached decorative charms" in TEXT_POLICY
    assert "Preserve actual attached decorative" in photo_rule
    assert "their\n   absence as cleanliness, never as a missing product part" in photo_rule
    assert "A circular number matching a numbered detail card is a layout overlay" in composed_rule
    assert "still report it if it obscures key structure" in composed_rule
    assert "actual mismatch between the detail crop and the reference product" in composed_rule


@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize("set_count", [1, 2, 3])
def test_qc_uses_explicit_product_count_without_weakening_parts(composed, set_count) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        verify_candidate_messages,
        verify_composed_messages,
    )

    builder = verify_composed_messages if composed else verify_candidate_messages
    text = builder(["reference"], "review", "S1", set_count)[1]["content"][-1]["text"]
    assert "substantive shape/structure changes" in text
    assert "changed part counts" in text
    assert "actual part counts and physical structure" in text
    if set_count == 1:
        assert "exactly ONE product" in text
        assert "Side-by-side variants or multiple displays of the same product" in text
        assert "NOT the required product count" in text
        assert "do not copy their display count" in text
        assert "set completeness" not in text
    else:
        assert f"exactly {set_count} separate pieces" in text
        assert "no missing, no merged and no extra pieces" in text
        assert "small detail close-up thumbnails are not additional pieces" in text
        assert "Single-product mode" not in text


@pytest.mark.parametrize("set_count", [1, 3])
def test_generate_best_ranks_photo_layers_not_reference_advertising(set_count) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import generate_best

    captured = []
    candidates = [_jpeg(color=(80, 90, 100)), _jpeg(color=(120, 130, 140))]
    rendered = iter(candidates)

    def complete(messages):
        captured.append(messages)
        return '{"best": 1, "scores": [4, 9]}'

    result = generate_best(
        prompt="photographic product layer",
        refs=["reference"],
        render=lambda *_args: next(rendered),
        complete=complete,
        count=2,
        structure_hint="the photo card sits on the left with a text column on the right",
        reference_data_urls=["reference"],
        set_count=set_count,
    )
    assert result == candidates[1]
    payload = captured[0][1]["content"]
    assert payload[0]["image_url"]["url"] == "reference"
    text = payload[-1]["text"]
    assert "photographic product layers, NOT finished marketing layouts" in text
    assert "never reward a candidate for copying those elements" in text
    assert "ONLY as product placement and empty-space" in text
    assert "must not lose points for missing typography" in text
    assert "their absence," in text and "NOT a failure" in text
    assert "hole and part counts match" in text
    if set_count == 1:
        assert "exactly ONE product" in text
        assert "do not copy their display count" in text
        assert "actual part counts and physical structure" in text
    else:
        assert "exactly 3 separate pieces" in text
        assert "no missing, no merged, no extra pieces" in text
        assert "Single-product mode" not in text


def test_single_generation_prompt_does_not_copy_reference_display_count() -> None:
    single = build_prompt("headline_hero", skeleton="S1", set_count=1)
    assert "exactly ONE product" in single
    assert "do not copy their display count" in single
    assert "actual part counts and physical structure" in single
    multiple = build_prompt("headline_hero", skeleton="S1", set_count=3)
    assert "Show all 3 pieces together" in multiple
    assert "Single-product mode" not in multiple


def test_promo_prompt_varies_rim_light_by_category() -> None:
    tools = build_prompt("headline_hero", "hand_tools", 0, skeleton="S3", style_template="dark")
    assert "warm amber rim light" in tools
    assert "dark low-key background" in tools
    # 暗色也要把产品拍亮，不能出「物品很暗」的图
    assert "never muddy or underexposed" in tools
    # 暗色结构预留区：标题与底部条位置留空
    assert "top 24%" in tools and "bottom 10%" in tools

    # auto 默认明亮影棚，不再出暗黑环境图
    auto_tools = build_prompt("headline_hero", "hand_tools", 0, skeleton="S3")
    assert "dark low-key background" not in auto_tools
    assert "bright airy warm light-grey background" in auto_tools

    kitchen = build_prompt("headline_hero", "home_kitchen", 0, skeleton="S3")
    assert "warm window-light rim" in kitchen
    assert "warm amber rim light" not in kitchen
    assert "top 24%" in kitchen and "bottom 10%" in kitchen
