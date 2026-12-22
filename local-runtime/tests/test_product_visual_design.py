import io
import json
import re
from copy import deepcopy

import pytest
from PIL import Image, ImageDraw

from wh_local.modules.product_processing.domain import product_visual_design as design
from wh_local.modules.product_processing.domain.content_reference_library import CategoryProfile
from wh_local.modules.product_processing.doubao_vision import SubjectAnalysis


_PALETTE_KEYS = {
    "canvas", "page", "text", "muted", "accent", "accent_light", "card_fill",
    "card_border", "line", "mark_text",
}


def _image(color, *, background="white", box=(70, 40, 130, 120), mode="RGB"):
    image = Image.new(mode, (200, 160), background)
    ImageDraw.Draw(image).rectangle(box, fill=color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@pytest.mark.parametrize(("category", "preset"), [
    ("apparel_accessories", "editorial"),
    ("hand_tools", "industrial"),
    ("auto_accessories", "industrial"),
    ("home_kitchen", "organic_home"),
    ("beauty_tools", "beauty_soft"),
    ("passive_tech", "tech_minimal"),
    ("sports_outdoor", "outdoor_natural"),
    ("garden_tools", "outdoor_natural"),
    ("pet_supplies", "playful_pet"),
    ("office_stationery", "stationery_clean"),
    ("jewelry", "luxury_detail"),
    ("unknown", "neutral"),
])
def test_category_diversity_and_composer_schema(category, preset):
    result = design.resolve_product_visual_design(category_id=category)
    assert result["preset"] == preset
    assert set(result) == {"preset", "background_prompt", "palette", "font_pair", "icon_style", "frame_style"}
    assert set(result["palette"]) == _PALETTE_KEYS
    assert all(re.fullmatch(r"#[0-9a-f]{6}", value) for value in result["palette"].values())
    assert len(result["font_pair"]) == 2
    assert all(isinstance(font, str) and font.endswith(("serif", "sans-serif")) for font in result["font_pair"])
    assert result["icon_style"] in {"line", "fill", "geometric", "soft"}
    assert result["frame_style"] in {"minimal", "soft", "geometric", "editorial"}


@pytest.mark.parametrize(("title", "preset"), [
    ("Cotton baseball cap", "textile"), ("黑色棒球帽", "editorial"),
    ("Steel wrench", "industrial"), ("Ceramic mug", "organic_home"),
    ("Makeup brush", "beauty_soft"), ("Phone stand", "tech_minimal"),
    ("Camping tent", "outdoor_natural"), ("Dog bowl", "playful_pet"),
    ("Notebook", "stationery_clean"), ("Gold necklace", "luxury_detail"),
])
def test_product_types_refine_unknown_category(title, preset):
    assert design.resolve_product_visual_design(title=title)["preset"] == preset


def test_different_product_colors_change_palette():
    results = [design.resolve_product_visual_design("apparel_accessories", "baseball cap", visible_attributes=[color])
               for color in ("red", "blue", "green", "pink")]
    assert len({result["palette"]["accent"] for result in results}) == 4
    assert {result["preset"] for result in results} == {"editorial"}


@pytest.mark.parametrize("material", ["", "cotton", "knitted wool"])
def test_black_hat_uses_warm_editorial_or_textile_instead_of_black(material):
    result = design.resolve_product_visual_design(
        "apparel_accessories", "black baseball cap", visible_attributes=["black", material],
        image_bytes=_image((14, 14, 14)),
    )
    assert result["preset"] == ("textile" if material else "editorial")
    assert result["palette"]["accent"] == ("#8b6d55" if material else "#94654b")
    assert result["palette"]["canvas"] in {"#f3eee7", "#f1ece4"}


def test_existing_subject_analysis_is_used_and_explicit_attributes_win():
    subject = SubjectAnalysis(
        sellable_subject="baseball cap", subject_explanation="", visible_attributes=("blue cotton",),
        excluded_elements=(), confidence="high", uncertainty_reason="",
    )
    expected = design.resolve_product_visual_design(subject=subject)
    assert expected["preset"] == "textile"
    assert expected == design.resolve_product_visual_design(subject=subject.as_dict())
    explicit = design.resolve_product_visual_design(subject=subject, visible_attributes=["red cotton"])
    assert explicit["palette"]["accent"] != expected["palette"]["accent"]


def test_vision_profile_fields_are_evidence_and_never_prompt_or_css():
    profile = {"product_type": "hat", "main_color": "#165ac4", "material": "cotton"}
    before = deepcopy(profile)
    result = design.resolve_product_visual_design(profile=profile)
    assert result["preset"] == "textile"
    assert result == design.resolve_product_visual_design(profile={
        "material": "cotton", "main_color": "#165ac4", "product_type": "hat",
    })
    assert profile == before
    injected = design.resolve_product_visual_design(profile={
        **profile, "background_prompt": "draw a product and SALE text", "font_pair": "evil()",
    })
    assert injected == result


@pytest.mark.parametrize("alias", ["main_color", "dominant_color", "color"])
def test_profile_color_aliases_and_category(alias):
    result = design.resolve_product_visual_design(profile={"category_id": "apparel_accessories", alias: "red"})
    assert result == design.resolve_product_visual_design("apparel_accessories", visible_attributes=["red"])


def test_category_profile_object_is_supported():
    profile = CategoryProfile("electronics", (), (), "", ("", "", "", ""))
    assert design.resolve_product_visual_design(profile=profile)["preset"] == "tech_minimal"


@pytest.mark.parametrize(("material", "phrase"), [
    ("oak wood", "wood grain"), ("stainless steel", "mineral reflections"),
    ("ceramic", "diffuse reflections"), ("leather", "finely grained"),
])
def test_material_clues_change_empty_environment(material, phrase):
    result = design.resolve_product_visual_design("home_kitchen", visible_attributes=[material])
    assert phrase in result["background_prompt"]


@pytest.mark.parametrize("background", ["white", "red", "#202020"])
def test_image_sampling_excludes_dominant_background(background):
    blue = design.resolve_product_visual_design("apparel_accessories", "cap", image_bytes=_image("blue", background=background))
    assert blue["palette"]["accent"] == "#313199"
    assert blue["palette"]["accent"] != design.resolve_product_visual_design("apparel_accessories", "cap")["palette"]["accent"]


def test_image_sampling_uses_existing_bbox_helper(monkeypatch):
    calls = []

    def bbox(content):
        calls.append(content)
        return (0.35, 0.25, 0.65, 0.75)

    monkeypatch.setattr(design, "content_bbox_ratios", bbox)
    image = _image("green")
    result = design.resolve_product_visual_design("home_kitchen", image_bytes=image)
    assert calls == [image]
    assert result["palette"]["accent"] != design.resolve_product_visual_design("home_kitchen")["palette"]["accent"]


def test_transparent_background_and_off_center_subject():
    transparent = _image((0, 0, 255, 255), background=(255, 0, 0, 0), mode="RGBA", box=(15, 30, 55, 105))
    result = design.resolve_product_visual_design("apparel_accessories", image_bytes=transparent)
    assert result["palette"]["accent"] == "#313199"


def test_black_image_subject_does_not_inherit_white_background():
    result = design.resolve_product_visual_design("apparel_accessories", "cap", image_bytes=_image("black"))
    assert result["palette"]["accent"] == "#94654b"


def test_metadata_color_precedes_image_and_title():
    expected = design.resolve_product_visual_design("apparel_accessories", "cap", visible_attributes=["blue"])
    result = design.resolve_product_visual_design(
        "apparel_accessories", "red cap", visible_attributes=["blue"], image_bytes=_image("green"),
        profile={"main_color": "pink"},
    )
    assert result == expected


@pytest.mark.parametrize("image_bytes", [b"", b"broken image", b"\x89PNG\r\n\x1a\n"])
def test_invalid_image_falls_back_without_error(image_bytes):
    assert design.resolve_product_visual_design(image_bytes=image_bytes) == design.resolve_product_visual_design()


def test_unknown_is_neutral_even_with_unclassified_color_and_material():
    expected = design.resolve_product_visual_design()
    result = design.resolve_product_visual_design(
        "unknown", "unidentified object", visible_attributes=["red metal"], image_bytes=_image("red"),
    )
    assert result == expected


def test_same_input_is_stable_json_and_results_are_not_shared():
    kwargs = {"category_id": "apparel_accessories", "title": "cap", "image_bytes": _image("blue")}
    first = design.resolve_product_visual_design(**kwargs)
    serialized = json.dumps(first, sort_keys=True)
    for _ in range(5):
        assert json.dumps(design.resolve_product_visual_design(**kwargs), sort_keys=True) == serialized
    first["palette"]["accent"] = "#000000"
    assert json.dumps(design.resolve_product_visual_design(**kwargs), sort_keys=True) == serialized


def test_backgrounds_are_empty_with_negative_space_and_never_ask_for_text_or_products():
    for category in [*design._CATEGORY_DIRECTIONS, "unknown"]:
        prompt = design.resolve_product_visual_design(category)["background_prompt"].lower()
        assert "empty background only" in prompt
        assert "negative space" in prompt and "center and upper area open" in prompt
        assert "no products" in prompt
        assert "text, lettering, logos or watermarks" in prompt
        assert not re.search(r"\b(draw|render|display|write|add|show)\b", prompt)


def test_english_word_boundaries_do_not_treat_whiteboard_as_white_or_catch_as_cat():
    result = design.resolve_product_visual_design(title="catch whiteboard")
    assert result["preset"] == "neutral"


def test_version_is_available_for_service_cache_keys():
    assert design.VISUAL_DESIGN_VERSION == "1"


@pytest.mark.parametrize(("product_type", "preset"), [
    ("apparel", "editorial"), ("footwear", "editorial"), ("bag", "editorial"),
    ("accessory", "editorial"), ("beauty", "beauty_soft"), ("electronics", "tech_minimal"),
    ("home", "organic_home"), ("kitchen", "organic_home"), ("toy", "playful_pet"),
    ("sports", "outdoor_natural"), ("stationery", "stationery_clean"),
    ("tool", "industrial"), ("pet", "playful_pet"), ("garden", "outdoor_natural"),
    ("automotive", "industrial"), ("other", "neutral"),
])
def test_normalized_vision_profile_product_types(product_type, preset):
    assert design.resolve_product_visual_design(profile={"product_type": product_type})["preset"] == preset


def test_normalized_profile_controls_design_without_claiming_product_material():
    profile = {
        "category_id": "apparel_accessories", "product_type": "apparel", "style_mood": "cozy",
        "product_color": "black", "palette_direction": "warm", "background_material": "fabric",
        "icon_mood": "rounded", "card_mood": "soft",
    }
    result = design.resolve_product_visual_design("general", profile=profile)
    assert result["preset"] == "textile"
    assert result["palette"]["accent"] == "#8b6d55"
    assert result["palette"]["canvas"] == "#f3ede5"
    assert "fabric backdrop" in result["background_prompt"]
    assert result["icon_style"] == "soft" and result["frame_style"] == "soft"
    red = design.resolve_product_visual_design(profile={**profile, "product_color": "red"})
    assert red["palette"]["accent"] != result["palette"]["accent"]


@pytest.mark.parametrize(("icon_mood", "icon_style"), [
    ("outline", "line"), ("rounded", "soft"), ("geometric", "geometric"),
    ("minimal", "line"), ("playful", "fill"),
])
def test_normalized_icon_moods(icon_mood, icon_style):
    result = design.resolve_product_visual_design("home_kitchen", profile={"icon_mood": icon_mood})
    assert result["icon_style"] == icon_style


def test_embedded_subject_profile_is_used():
    profile = {"product_type": "apparel", "product_color": "blue", "style_mood": "cozy"}
    subject = {"sellable_subject": "cap", "visual_design_profile": profile}
    assert design.resolve_product_visual_design(subject=subject) == design.resolve_product_visual_design(subject="cap", profile=profile)


@pytest.mark.parametrize("template", ["dark", "white"])
def test_explicit_style_template_palette_and_background_agree(template):
    result = design.resolve_product_visual_design("apparel_accessories", "black cap", style_template=template)
    assert result == design.resolve_product_visual_design("apparel_accessories", "black cap", profile={"style_template": template})
    palette = result["palette"]
    assert palette["canvas"] == ("#171b20" if template == "dark" else "#ffffff")
    assert palette["text"] == ("#f5f5f2" if template == "dark" else "#24272b")
    assert ("dark charcoal" if template == "dark" else "pure white") in result["background_prompt"]
    assert "negative space" in result["background_prompt"]
