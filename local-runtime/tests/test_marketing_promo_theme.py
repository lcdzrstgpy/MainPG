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


@pytest.mark.parametrize(
    "category,subject,absent_parts",
    [
        ("apparel_accessories", "knit beanie with a real plastic buckle",
         ("zipper", "slider", "hardware feet", "lining, hardware", "buckles that read as plastic")),
        ("beauty_tools", "long curly wig",
         ("bottle", "tube body", "cap thread", "pump", "dropper", "nozzle", "seal")),
        ("hand_tools", "plain pliers without a spring or lock",
         ("two handles", "spring", "lock button", "pivot bolt", "edges meeting exactly")),
        ("home_kitchen", "wooden serving board",
         ("gasket", "thread engagement", "caustic pool", "satin finish")),
        ("passive_tech", "plain phone stand",
         ("connector pins", "indicator area", "deep black glass", "plastic is fine-matte")),
    ],
)
def test_category_packs_do_not_invent_shared_parts_or_materials(category, subject, absent_parts) -> None:
    from wh_local.modules.product_processing.domain.premium_prompts import (
        CATEGORY_PACKS,
        build_category_pack,
        category_material_text,
    )

    pack = build_category_pack(category)
    assert "PARTS TO KEEP (only those actually present in the reference)" in pack
    assert "MATERIALS (reference evidence only)" in pack
    assert "PROOF (visible evidence only, where shown)" in pack
    assert CATEGORY_PACKS[category]["parts"].startswith("reference-visible")
    assert category_material_text(category).startswith("match ")
    for instruction in absent_parts:
        assert instruction not in pack.lower()
    assert "every item present exactly once" not in pack
    assert "retain real plastic hardware" in build_category_pack("apparel_accessories")
    prompt = build_prompt("feature_cards", category, subject=subject)
    assert f"The product is exactly: {subject}." in prompt
    assert prompt.endswith(pack)
    assert len(pack) < 850
    assert build_category_pack(f" {category.upper()} ") == pack


@pytest.mark.parametrize("category", ["", "general", "pet_supplies", "unknown", None])
def test_category_pack_unknown_categories_stay_empty(category) -> None:
    from wh_local.modules.product_processing.domain.premium_prompts import (
        build_category_pack,
        category_material_text,
    )

    assert build_category_pack(category) == ""
    assert category_material_text(category) == ""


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
    red, green = [tuple(bytes.fromhex(value[1:])) for value in accents]
    assert red[0] > max(red[1:]) and green[1] > max(green[0], green[2])


@pytest.mark.parametrize("category", ["", "hand_tools", "home_kitchen"])
@pytest.mark.parametrize(
    "style,layouts",
    [
        ("auto", ("scene", "studio", "stack")),
        ("bright", ("scene", "studio", "stack")),
        ("dark", ("scene", "studio", "stack")),
        ("unknown", ("scene", "studio", "stack")),
        ("lifestyle", ("scene", "scene", "stack")),
        ("white", ("studio", "studio", "stack")),
        (" Lifestyle ", ("scene", "scene", "stack")),
        (" WHITE ", ("studio", "studio", "stack")),
    ],
)
def test_infographic_hero_layout_rotates_with_explicit_style_overrides(category, style, layouts) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import infographic_hero_layout

    assert [infographic_hero_layout(seed, style, category) for seed in range(6)] == list(layouts) * 2
    assert [infographic_hero_layout(seed) for seed in range(3)] == ["scene", "studio", "stack"]


@pytest.mark.parametrize("style", ["auto", "bright", "dark", "white", "lifestyle"])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_infographic_hero_prompt_matches_shared_layout_without_double_spacing(style, seed) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import infographic_hero_layout

    prompts = [
        build_prompt("infographic_hero", "hand_tools", seed, skeleton=skeleton, style_template=style)
        for skeleton in ("S1", "S2", "S3", "S4")
    ]
    assert len(set(prompts)) == 1
    prompt = prompts[0]
    layout = infographic_hero_layout(seed, style, "hand_tools")
    assert "whole product" in prompt
    assert "fully visible and never cropped" in prompt
    assert "typography and detail cards are added locally" in prompt
    for obsolete_rule in ("right-of-center", "bottom 26%", "behind the left copy area", "3-5%", "Photo safe area:"):
        assert obsolete_rule not in prompt
    if layout == "scene":
        from wh_local.modules.product_processing.domain.marketing_gen import template_judge_hint

        hint = template_judge_hint("infographic_hero", seed=seed, style_template=style, category_id="hand_tools")
        assert "One continuous 4:3 landscape product photograph" in prompt
        assert "entirely in the right half, centered near 74%" in prompt
        assert "Reserve the left 43% for local text" in prompt
        assert "extend the very same wall and tabletop across it" in prompt
        assert "low-detail surfaces" in prompt
        assert "entirely in the right half" in hint
        assert "near 74% image width" in hint
        assert "left 43%" in hint
        assert "without a photo frame" not in prompt
        assert "tightly cropped and placed on the right" not in prompt
    else:
        assert "centred, large and complete" in prompt
        assert "seamless studio background" in prompt
        assert "do not reserve" in prompt
        assert "shrink the product" in prompt
        if layout == "studio":
            assert "tightly cropped and placed on the right during local composition" in prompt
        else:
            assert "headline will be placed above the product during local composition" in prompt
        if style == "white":
            assert "pure white seamless studio background" in prompt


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
    assert text.startswith("Single-product mode")
    assert "photographic product layer, NOT a finished marketing layout" in text
    assert "Reference advertising text, layout, borders, badges and collage are not targets" in text
    assert "Check all references before assessing the image under review:" in text
    assert "first image is the primary REAL product reference" in text
    assert "Do not require a headline, brand, text band, text column or photo-card frame" in text
    assert "no added text, labels, graphics, inset photo or collage" in text
    assert "decorative or semantic icons" not in text
    assert "fully visible, never cropped, with usable empty margins" in text
    assert "typography is added separately during local composition" in text
    assert "Fail only when a prominent clearly legible brand or model text is replaced" in text
    assert "their absence, blur or altered spelling is NOT a failure" not in text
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
        assert "Preserve clearly visible physical product markings" in rules
        assert "tolerate small engraved, printed or embossed markings" in rules
        assert "Physical product text must never be erased to pass a text gate" in rules
    preferred = verify_candidate_messages(
        ["reference"], "candidate", skeleton, usage_action="show the product in everyday use",
    )[1]["content"][-1]["text"]
    assert "not a pass/fail requirement" in preferred
    assert "required use action not visible" not in preferred
    cards = verify_composed_messages(["reference"], "composed", skeleton, template="feature_cards")
    cards_text = cards[1]["content"][-1]["text"]
    assert "at least one real detail close-up card of the same product" in cards_text
    assert "Reject a hero-only layout, missing detail cards" in cards_text
    assert "at least one accurate numbered part locator" in cards_text
    assert "absent numbered part locators" in cards_text
    assert "A layout without markers must never pass" in cards_text
    assert "when no real callout coordinates were confirmed" not in cards_text
    assert "match its accurate locator" in cards_text
    expected_layout = {
        "S1": "clean text band across the bottom",
        "S2": "text column on the right",
        "S3": "separately added marketing typography",
        "S4": "text above and below",
    }
    assert expected_layout[skeleton] in composed_text


@pytest.mark.parametrize("template", ["headline_hero", "infographic_hero", "infographic_details", "feature_cards"])
@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4"])
@pytest.mark.parametrize("set_count", [1, 3])
def test_independent_candidate_qc_uses_template_without_generic_empty_space(template, skeleton, set_count) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        _PHOTO_SKELETON_HINTS,
        template_judge_hint,
        verify_candidate_messages,
    )

    messages = verify_candidate_messages(
        ["reference"], "candidate", skeleton, set_count=set_count, template=template,
        seed=0, style_template="auto", category_id="hand_tools",
    )
    text = messages[1]["content"][-1]["text"]
    assert template_judge_hint(
        template, "", seed=0, style_template="auto", category_id="hand_tools",
    ) in text
    assert "the complete product is fully visible, never cropped" in text
    assert "no added text, labels, graphics, inset photo or collage" in text
    assert "no generic S1-S4 empty margins or text-panel space are required" in text
    assert "template-specific background and spacing requirements" in text
    assert "usable empty margins" not in text
    assert "reserved areas are plain background" not in text
    assert "empty space" not in messages[0]["content"]
    for generic_hint in _PHOTO_SKELETON_HINTS.values():
        assert generic_hint not in text
    assert "changed part counts" in text
    assert "actual part counts and physical structure" in text
    if template == "infographic_hero":
        assert "must follow this placement, not treat it as optional" in text
        assert "complete product entirely in the right half" in text
        assert "centred near 74% image width" in text
        assert "left 43%" in text
        assert "no fixed left/right placement" not in text
        assert "right-of-center" not in text
        assert "bottom 26%" not in text
    elif template == "headline_hero":
        assert "clean seamless studio backdrop with generous all-side space" in text
    assert ("exactly ONE product" if set_count == 1 else "exactly 3 separate pieces") in text


@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4", " s4 ", "", None, "unknown"])
@pytest.mark.parametrize("photo_layer", [False, True])
def test_feature_cards_qc_uses_annotation_intent_not_composition_preferences(skeleton, photo_layer) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        _PHOTO_SKELETON_HINTS,
        _QC_SKELETON_HINTS,
        verify_candidate_messages,
        verify_composed_messages,
    )

    build = verify_candidate_messages if photo_layer else verify_composed_messages
    messages = build(
        ["reference"], "reviewed", skeleton, people_ok=True, template="feature_cards",
    )
    text = messages[1]["content"][-1]["text"]
    for hint in (*_PHOTO_SKELETON_HINTS.values(), *_QC_SKELETON_HINTS.values()):
        assert hint not in text
    assert "usable empty margins" not in text
    assert "reserved areas are plain background" not in text
    assert "camera angle, placement and perspective are NOT" in text
    assert "preferences, not rejection reasons" in text
    for hard_rule in (
        "missing, extra or merged parts",
        "substantive shape/structure changes",
        "changed part counts",
        "Reject mask holes, abnormal transparency or faded",
        "do not reject solely because the face is visible",
        "White or Black American-market visible appearance",
        "never use an East Asian-looking face",
        "Preserve clearly visible physical product markings",
        "Fail only when a prominent clearly legible brand or model text is replaced",
        "Physical product text must never be erased to pass a text gate",
    ):
        assert hard_rule in text
    if photo_layer:
        assert "no annotations are required in the photo layer" in text
        assert "no added text, labels, graphics, inset photo or collage" in text
        assert "not rejection criteria for blank space, margins or camera angle alone" in text
        assert "absent numbered part locators" not in text
        assert "empty space" not in messages[0]["content"]
    else:
        assert "at least one real detail close-up card of the same product" in text
        assert "at least one accurate numbered part locator" in text
        assert "Reject a hero-only layout, missing detail cards, absent numbered part locators" in text
        assert "unpaired details and locators" in text
        assert "match its accurate locator and depict the corresponding physical product part" in text
        assert "unrelated props or the wearer's jewelry" in text
        assert "actual mismatch between the detail crop and the reference product" in text
        assert "Reject fabricated product lettering or copy obscuring key structure" in text
        assert "do not obscure key structure" in text


@pytest.mark.parametrize("template", ["", "headline_hero", "infographic_hero", "infographic_details", "feature_cards"])
def test_candidate_helpers_forward_template_to_photo_qc(monkeypatch, template) -> None:
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.domain.marketing_gen import verify_candidate_messages
    from wh_local.modules.product_processing.service import ProductProcessingService

    service = object.__new__(ProductProcessingService)
    captured = []

    class Judge:
        def __init__(self, **_kwargs):
            pass

        def complete(self, messages, **_kwargs):
            captured.append(messages)
            return '{"pass": true, "issues": []}'

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", Judge)
    monkeypatch.setattr(service, "_marketing_has_chinese", lambda _candidate: False)
    monkeypatch.setattr(service, "_marketing_vision_data_url", lambda _candidate: "candidate")
    assert service._marketing_candidate_is_clean(
        b"photo", ["reference"], "S2", set_count=3, people_ok=True,
        template=template, usage_action="show normal use",
    )
    assert captured == [verify_candidate_messages(
        ["reference"], "candidate", "S2", set_count=3, people_ok=True,
        template=template, usage_action="show normal use",
    )]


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
    assert "2-3 reliable real-detail close-up cards" in text
    assert "a single reliable detail card is still acceptable" in text
    assert "do not demand three cards" in text
    assert "Fail only when no reliable detail card is shown" in text
    assert "Visible blank or unreliable cards fail" in text
    assert "scene (a natural scene with copy on the left and the product on the right)" in text
    assert "studio (a clean studio product on the right with copy on the left)" in text
    assert "stack (headline above, complete product in the middle, a benefit strip below the product" in text
    assert "detail cards at the bottom)" in text
    assert "do not require a generic S1-S4 arrangement" in text
    assert "the image matches" not in text
    assert "White or Black American-market visible appearance" in text
    assert "never use an East Asian-looking face" in text
    assert "Lighting, white-balance shifts and minor perspective differences are allowed" in text


@pytest.mark.parametrize("template", ["infographic_hero", "infographic_details", "headline_hero", "feature_cards"])
@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4"])
def test_composed_qc_allows_semantic_icons_and_background_without_changing_product(template, skeleton) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import verify_composed_messages

    text = verify_composed_messages(
        ["reference"], "composed", skeleton, template=template,
    )[1]["content"][-1]["text"]
    assert "Small decorative or semantic icons for benefits and detail cards (including wrench icons)" in text
    assert "ribbons, badges and a separately composed background scene" in text
    assert "do not need to exist physically on the real product or reference photo" in text
    assert "do not count a graphic icon as an extra product or physical part" in text
    assert "Judge whether any overlay actually obscures key product structure" in text
    assert "detail card corner or over empty background alone is not a failure" in text
    assert "Benefit/detail icons, ribbons and badges are allowed when they do not obscure key structure" in text
    assert "Reject fabricated product lettering" in text
    assert "Still reject missing, extra or merged physical parts, changed part counts" in text
    assert "exactly ONE product" in text
    assert "Added text that does not exist on the reference" not in text


@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4", " s4 ", "", " ", None, "unknown"])
def test_headline_composed_qc_accepts_all_studio_layouts(skeleton) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        _QC_SKELETON_HINTS,
        verify_composed_messages,
    )

    text = verify_composed_messages(
        ["reference"], "composed", skeleton, template="headline_hero",
    )[1]["content"][-1]["text"]
    assert "complete product on a clean studio background" in text
    assert "AI-integrated photography and local composition are both allowed" in text
    assert "readable copy separate from key product structure" in text
    assert "wrapping a headline across multiple lines is allowed" in text
    assert "caption_below (caption below the product)" in text
    assert "caption_right (caption to the right of the product)" in text
    assert "headline_above (headline above the product)" in text
    assert "Do not require a generic S1-S4 arrangement" in text
    assert "the image matches" not in text
    for generic_hint in _QC_SKELETON_HINTS.values():
        assert generic_hint not in text
    assert "Reject obvious clipping of the main product or key structure" in text
    assert "actual part counts and physical structure" in text
    assert "Still reject missing, extra or merged physical parts, changed part counts" in text
    assert "Reject fabricated product lettering or copy obscuring key structure" in text
    assert "headline and labels are readable at listing size" in text
    assert "Preserve clearly visible physical product markings" in text
    assert "Physical product text must never be erased to pass a text gate" in text


@pytest.mark.parametrize("usage_action", ["", "show normal use"])
@pytest.mark.parametrize("response", ['{"pass": "false"}', '{"issues": []}', "not json", '{"pass": false}'])
def test_candidate_service_rejects_invalid_and_false_verdicts(monkeypatch, usage_action, response) -> None:
    from wh_local.modules.product_processing import doubao_ark
    from wh_local.modules.product_processing.service import ProductProcessingService

    class Judge:
        def __init__(self, **_kwargs):
            pass

        def complete(self, *_args, **_kwargs):
            return response

    monkeypatch.setattr(doubao_ark, "DoubaoArkClient", Judge)
    service = object.__new__(ProductProcessingService)
    monkeypatch.setattr(service, "_marketing_vision_data_url", lambda _candidate: "candidate")
    issues = []
    assert not service._marketing_verify_candidate(
        b"photo", ["reference"], "S1", usage_action=usage_action, issue_sink=issues,
    )
    if response != '{"pass": false}':
        assert issues == ["invalid quality check response"]


def test_composed_qc_keeps_false_and_invalid_verdicts_rejected() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import parse_qc_response

    assert parse_qc_response(
        '{"pass": false, "issues": ["inappropriate wrench icon"]}', strict=True,
    ) == (False, ["inappropriate wrench icon"])
    for response in ('{"pass": "false"}', '{"issues": []}', "not json"):
        assert parse_qc_response(response, strict=True) == (False, ["invalid quality check response"])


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
    assert "Preserve clearly visible physical product markings" in text
    assert "Fail only when a prominent clearly legible brand or model text is replaced" in text
    assert "clearly wrong or missing functional structures" in text
    assert "not rejection reasons" in text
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


@pytest.mark.parametrize("skeleton", ["S1", "S2", "S3", "S4", " s4 ", "", " ", None, "unknown"])
@pytest.mark.parametrize(
    "template,expected_rule",
    [
        ("infographic_hero", "2-3 reliable real-detail close-up cards"),
        ("infographic_details", "a complete lifestyle product photo with a readable benefit caption"),
        ("feature_cards", "at least one accurate numbered part locator"),
    ],
)
def test_composed_qc_replaces_generic_layout_for_normalized_skeletons(skeleton, template, expected_rule) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        _DEFAULT_JUDGE_HINT,
        _QC_SKELETON_HINTS,
        verify_composed_messages,
    )

    text = verify_composed_messages(
        ["reference"], "composed", skeleton, template=template,
    )[1]["content"][-1]["text"]
    assert expected_rule in text
    assert "the image matches" not in text
    assert _DEFAULT_JUDGE_HINT not in text
    for generic_hint in _QC_SKELETON_HINTS.values():
        assert generic_hint not in text


@pytest.mark.parametrize("template", ["use_cases", "action_proof", "infographic_details"])
@pytest.mark.parametrize("style", ["auto", "bright", "white", "dark", "lifestyle"])
def test_scene_prompt_uses_lifestyle_fragment(template, style) -> None:
    prompt = build_prompt(template, "hand_tools", style_template=style)
    assert "Real lifestyle scene: a tidy modern home or workspace surface" in prompt
    assert "Bright editorial studio:" not in prompt
    assert "Pure white seamless studio:" not in prompt
    assert "Dark industrial studio:" not in prompt
    assert "Dark studio:" not in prompt


@pytest.mark.parametrize(
    "style,composition",
    [
        ("auto", "a bright airy everyday scene"),
        ("bright", "a bright airy everyday scene"),
        ("white", "a clean minimal everyday scene with pale neutral surroundings"),
        ("dark", "in a believable everyday setting"),
        ("lifestyle", "a warm believable home or outdoor scene with golden natural daylight"),
    ],
)
def test_scene_fragment_preserves_selected_style_composition(style, composition) -> None:
    prompt = build_prompt("infographic_details", "hand_tools", style_template=style)
    assert composition in prompt


@pytest.mark.parametrize(
    "style,fragment",
    [
        ("bright", "Bright editorial studio:"),
        ("white", "Pure white seamless studio:"),
        ("dark", "Dark industrial studio:"),
    ],
)
def test_non_scene_prompt_keeps_selected_style_fragment(style, fragment) -> None:
    prompt = build_prompt("feature_cards", "hand_tools", style_template=style)
    assert fragment in prompt
    assert "Real lifestyle scene:" not in prompt


@pytest.mark.parametrize("second_position", [(700, 400), (300, 800)])
def test_set_count_keeps_same_named_pieces_at_different_positions(second_position) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import parse_set_count_details

    pieces = [
        {"name": "Scissors", "x": 300, "y": 400},
        {"name": "Scissors", "x": second_position[0], "y": second_position[1]},
    ]
    assert parse_set_count_details(json.dumps({"count": 2, "pieces": pieces})) == (2, pieces)


def test_set_count_deduplicates_only_identical_piece_records() -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import parse_set_count_details

    pieces = [
        {"name": "Scissors", "x": 300, "y": 400},
        {"name": "Pouch", "x": 300, "y": 400},
    ]
    assert parse_set_count_details(json.dumps({"count": 2, "pieces": [*pieces, pieces[0]]})) == (2, pieces)


@pytest.mark.parametrize(
    "count,pieces,expected",
    [
        (2, ["Jacket", "hanger"], (1, [])),
        (2, ["hanger", "display stand"], (1, [])),
        (4, ["Jacket", "Pants", "hanger", "display stand"],
         (2, [{"name": "Jacket", "x": None, "y": None}, {"name": "Pants", "x": None, "y": None}])),
        (3, ["Jacket", "hanger"], (3, [])),
        (3, ["hanger", "display stand"], (3, [])),
        (3, ["Jacket", "Pants"], (3, [])),
        (2, ["钳子", "Grip"], (2, [])),
        (3, [], (3, [])),
        (1, ["Jacket"], (1, [])),
        (2, ["phone stand", "cable"],
         (2, [{"name": "phone stand", "x": None, "y": None}, {"name": "cable", "x": None, "y": None}])),
    ],
)
def test_set_count_prop_filter_preserves_incomplete_count_contract(count, pieces, expected) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import parse_set_count_details

    assert parse_set_count_details(json.dumps({"count": count, "pieces": pieces})) == expected


@pytest.mark.parametrize("photo_layer", [False, True])
def test_quality_checks_accept_minor_layout_and_surface_differences(photo_layer) -> None:
    from wh_local.modules.product_processing.domain.marketing_gen import (
        verify_candidate_messages, verify_composed_messages,
    )

    build = verify_candidate_messages if photo_layer else verify_composed_messages
    messages = build(["reference"], "reviewed", "S1", template="headline_hero")
    text = messages[1]["content"][-1]["text"]
    assert "normal listing viewing size" in text
    assert "not rejection reasons" in text
    assert "do not infer" in text
    assert "missing or extra set pieces" in text
    assert "key functional" in text


def test_marketing_margin_gate_allows_close_framing_except_white_main(monkeypatch) -> None:
    from wh_local.modules.product_processing.domain import dimension_source_reuse
    from wh_local.modules.product_processing.service import ProductProcessingService

    monkeypatch.setattr(dimension_source_reuse, "subject_bbox_ratios", lambda _: (0.0, 0.01, 0.98, 0.98))
    service = object.__new__(ProductProcessingService)
    assert service._marketing_hero_margins_ok(b"photo", "headline_hero")
    assert not service._marketing_hero_margins_ok(b"photo", "white_main")


def test_promo_prompt_varies_rim_light_by_category() -> None:
    tools = build_prompt("headline_hero", "hand_tools", 0, skeleton="S3", style_template="dark")
    assert "warm amber rim light" in tools
    assert "dark low-key background" in tools
    # 暗色也要把产品拍亮，不能出「物品很暗」的图
    assert "never muddy or underexposed" in tools
    # 影棚商品会抠图重排，不再为通用骨架预留标题和底部条。
    assert "top 24%" not in tools and "bottom 10%" not in tools
    assert "Photo safe area:" not in tools

    # auto 默认明亮影棚，不再出暗黑环境图
    auto_tools = build_prompt("headline_hero", "hand_tools", 0, skeleton="S3")
    assert "dark low-key background" not in auto_tools
    assert "bright airy warm light-grey background" in auto_tools

    kitchen = build_prompt("headline_hero", "home_kitchen", 0, skeleton="S3")
    assert "warm window-light rim" in kitchen
    assert "warm amber rim light" not in kitchen
    assert "top 24%" not in kitchen and "bottom 10%" not in kitchen
