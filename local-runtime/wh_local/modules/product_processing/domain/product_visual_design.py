"""Deterministic, offline visual direction from existing product evidence."""

from __future__ import annotations

import colorsys
import io
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from .premium_composer import content_bbox_ratios

VISUAL_DESIGN_VERSION = "1"

_SANS = '"Segoe UI",Arial,sans-serif'
_SERIF = 'Georgia,"Times New Roman",serif'
_ROUND = '"Trebuchet MS","Segoe UI",sans-serif'
_INDUSTRIAL = '"Arial Black","Segoe UI",sans-serif'

# preset: canvas, accent, environment, heading font, icon, frame
_DIRECTIONS = {
    "neutral": ("#f3f3f1", "#606b70", "quiet neutral studio with a matte pale stone surface", _SANS, "line", "minimal"),
    "editorial": ("#f1ece4", "#94654b", "warm ivory editorial studio with a subtle plaster wall and diffuse side light", _SERIF, "line", "editorial"),
    "textile": ("#f3eee7", "#8b6d55", "airy linen-toned studio with soft fabric-like surface texture and gentle window light", _SERIF, "soft", "soft"),
    "industrial": ("#edf0f2", "#a65224", "clean workshop-inspired studio with brushed gray surfaces and controlled directional light", _INDUSTRIAL, "geometric", "geometric"),
    "organic_home": ("#f1eee5", "#63754e", "uncluttered home interior with pale oak tones, a matte stone surface and natural window light", _SERIF, "soft", "soft"),
    "beauty_soft": ("#f6eeed", "#a15368", "serene vanity-inspired studio with a blush plaster wall, matte surface and diffused daylight", _SERIF, "soft", "soft"),
    "tech_minimal": ("#edf2f7", "#34658c", "precise contemporary studio with cool frosted surfaces and restrained geometric light gradients", _SANS, "geometric", "geometric"),
    "outdoor_natural": ("#edf0e7", "#506c42", "open outdoor-inspired setting with muted earth tones, a simple stone surface and soft morning light", _SANS, "line", "minimal"),
    "playful_pet": ("#f8f1e6", "#a85c31", "welcoming airy interior with warm cream surfaces, subtle rounded architectural forms and soft daylight", _ROUND, "fill", "soft"),
    "stationery_clean": ("#eef3f2", "#3e7775", "tidy desk-inspired studio with pale paper tones, a matte surface and even window light", _SANS, "line", "minimal"),
    "luxury_detail": ("#f2eee7", "#8b7043", "refined gallery-inspired studio with pale mineral surfaces and controlled soft highlights", _SERIF, "line", "editorial"),
}
_CATEGORY_DIRECTIONS = {
    "apparel_accessories": "editorial", "apparel": "editorial", "clothing": "editorial",
    "footwear": "editorial", "fashion_accessories": "editorial",
    "hand_tools": "industrial", "auto_accessories": "industrial", "tools": "industrial",
    "home_kitchen": "organic_home", "furniture": "organic_home", "home_decor": "organic_home",
    "beauty_tools": "beauty_soft", "skincare": "beauty_soft", "makeup": "beauty_soft",
    "passive_tech": "tech_minimal", "electronics": "tech_minimal",
    "sports_outdoor": "outdoor_natural", "garden_tools": "outdoor_natural",
    "pet_supplies": "playful_pet", "toys_games": "playful_pet", "toys": "playful_pet",
    "office_stationery": "stationery_clean", "office_supplies": "stationery_clean",
    "jewelry": "luxury_detail", "watches": "luxury_detail",
}
_PROFILE_TYPES = {
    "apparel": "editorial", "footwear": "editorial", "bag": "editorial", "accessory": "editorial",
    "beauty": "beauty_soft", "electronics": "tech_minimal", "home": "organic_home",
    "kitchen": "organic_home", "toy": "playful_pet", "sports": "outdoor_natural",
    "stationery": "stationery_clean", "tool": "industrial", "pet": "playful_pet",
    "garden": "outdoor_natural", "automotive": "industrial",
}
_TYPE_WORDS = (
    ("playful_pet", "pet|dog|cat|puppy|kitten|宠物|狗|猫"),
    ("luxury_detail", "jewelry|jewellery|necklace|earring|bracelet|watch|戒指|项链|耳环|珠宝|手表"),
    ("editorial", "hat|cap|beanie|shirt|t-shirt|hoodie|jacket|dress|sweater|scarf|glove|sock|shoe|handbag|帽|服装|衬衫|卫衣|外套|裙|毛衣|围巾|手套|袜|鞋|手提包"),
    ("industrial", "wrench|screwdriver|drill|pliers|ratchet|socket wrench|扳手|螺丝刀|电钻|钳"),
    ("beauty_soft", "makeup|cosmetic|skincare|lipstick|beauty|化妆|美妆|护肤|口红"),
    ("tech_minimal", "phone|laptop|computer|keyboard|headphone|charger|手机|电脑|键盘|耳机|充电器"),
    ("outdoor_natural", "camping|hiking|garden|tent|登山|露营|园艺|帐篷"),
    ("stationery_clean", "notebook|stationery|pencil|pen|文具|笔记本|铅笔|钢笔"),
    ("organic_home", "mug|cup|bowl|plate|vase|chair|table|kitchen|杯|碗|盘|花瓶|椅|桌|厨房"),
)
_COLORS = (
    ("black", "black|黑色|黑帽|纯黑", (30, 30, 32)),
    ("white", "white|ivory|白色|米白|象牙白", (236, 233, 225)),
    ("gray", "gray|grey|silver|灰色|银色", (135, 140, 145)),
    ("red", "red|burgundy|红色|酒红", (177, 57, 62)),
    ("orange", "orange|橙色|橘色", (194, 102, 42)),
    ("yellow", "yellow|gold|黄色|金色", (184, 151, 54)),
    ("green", "green|olive|绿色|军绿|橄榄绿", (72, 116, 73)),
    ("blue", "blue|navy|蓝色|藏青|海军蓝", (58, 100, 156)),
    ("purple", "purple|violet|lavender|紫色|薰衣草", (127, 86, 153)),
    ("pink", "pink|rose|粉色|玫瑰色", (185, 99, 133)),
    ("brown", "brown|tan|beige|khaki|棕色|褐色|米色|卡其", (145, 110, 76)),
)
_MATERIALS = (
    ("leather", "leather|皮革|真皮|人造革"),
    ("textile", "cotton|linen|wool|knit|fabric|textile|canvas|polyester|棉|亚麻|羊毛|针织|面料|帆布|涤纶"),
    ("wood", "wood|bamboo|oak|木质|木制|竹|橡木"),
    ("metal", "metal|steel|aluminum|aluminium|brass|金属|不锈钢|铝|黄铜"),
    ("glass", "glass|ceramic|porcelain|玻璃|陶瓷|瓷器"),
)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return unicodedata.normalize("NFKC", value).strip().lower()
    if isinstance(value, Mapping):
        return " ".join(_text(value[key]) for key in sorted(value, key=str))
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return " ".join(_text(item) for item in value)
    return ""


def _matches(text: str, alternatives: str) -> bool:
    for word in alternatives.split("|"):
        pattern = rf"(?<![a-z]){re.escape(word)}(?:s)?(?![a-z])" if word.isascii() else re.escape(word)
        if re.search(pattern, text):
            return True
    return False


def _get(value: Any, key: str, default: Any = "") -> Any:
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _sample_subject_rgb(content: bytes) -> tuple[int, int, int] | None:
    """Use the existing CPU bbox, alpha and consistent border color, never inference."""
    if not content:
        return None
    try:
        with Image.open(io.BytesIO(content)) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGBA")
        image.thumbnail((128, 128), Image.Resampling.NEAREST)
        width, height = image.size
        border = [image.getpixel((x, y)) for y in range(height) for x in range(width)
                  if x in (0, width - 1) or y in (0, height - 1)]
        opaque_border = [pixel[:3] for pixel in border if pixel[3] > 32]
        background = None
        if opaque_border:
            bins = Counter(tuple(channel // 32 for channel in pixel) for pixel in opaque_border)
            key, count = sorted(bins.items(), key=lambda item: (-item[1], item[0]))[0]
            if count >= len(opaque_border) * 0.7:
                group = [pixel for pixel in opaque_border if tuple(c // 32 for c in pixel) == key]
                background = tuple(sum(p[c] for p in group) // len(group) for c in range(3))
        # The heuristic helper has no model/session/network dependency.
        bbox = content_bbox_ratios(content)
        if bbox:
            left, top, right, bottom = bbox
            image = image.crop((int(left * width), int(top * height),
                                max(int(left * width) + 1, round(right * width)),
                                max(int(top * height) + 1, round(bottom * height))))
        pixels = []
        for y in range(image.height):
            for x in range(image.width):
                pixel = image.getpixel((x, y))
                if pixel[3] > 32 and (background is None or max(
                    abs(pixel[c] - background[c]) for c in range(3)
                ) > 36):
                    pixels.append(pixel[:3])
        if len(pixels) < max(4, image.width * image.height // 100):
            return None
        bins = Counter(tuple(channel // 32 for channel in pixel) for pixel in pixels)
        key = sorted(bins, key=lambda item: (-bins[item], item))[0]
        group = [pixel for pixel in pixels if tuple(c // 32 for c in pixel) == key]
        return tuple(sum(p[c] for p in group) // len(group) for c in range(3))
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None


def _color(text: str) -> tuple[str, tuple[int, int, int]] | None:
    match = re.search(r"#[0-9a-f]{6}\b", text)
    if match:
        rgb = tuple(int(match[0][i:i + 2], 16) for i in (1, 3, 5))
        return _color_family(rgb), rgb
    for name, words, rgb in _COLORS:
        if _matches(text, words):
            return name, rgb
    return None


def _color_family(rgb: tuple[int, int, int]) -> str:
    hue, saturation, value = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
    if value < 0.22:
        return "black"
    if saturation < 0.14:
        return "white" if value > 0.82 else "gray"
    if saturation < 0.32 and value > 0.65:
        return "brown"
    degrees = hue * 360
    for limit, name in ((18, "red"), (45, "orange"), (70, "yellow"), (165, "green"),
                        (255, "blue"), (290, "purple"), (345, "pink"), (361, "red")):
        if degrees < limit:
            return name
    return "gray"


def _mix(color: str, target: tuple[int, int, int], amount: float) -> str:
    rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{round(c * (1 - amount) + t * amount):02x}" for c, t in zip(rgb, target))


def resolve_product_visual_design(
    category_id: str = "",
    title: str = "",
    subject: Any = None,
    visible_attributes: Any = (),
    image_bytes: bytes = b"",
    profile: Any = None,
    *,
    style_template: str = "",
) -> dict[str, Any]:
    """Return composer-ready styles; all decisions use bounded local evidence.

    ``subject`` accepts SubjectAnalysis, its mapping representation, or a name.
    ``profile`` accepts CategoryProfile or the normalized vision design profile.
    Color/material evidence also accepts main_color (name/#RRGGBB) and material.
    Existing visible attributes take precedence over profile, subject and title.
    ``style_template`` (or the same profile key) supports explicit dark/white.
    Unknown products receive neutral defaults. No inputs are mutated.
    """
    if profile is None:
        profile = _get(subject, "visual_design_profile", None)
    attributes = _text(visible_attributes) or _text(_get(subject, "visible_attributes", ()))
    subject_name = _text(subject) if isinstance(subject, str) else _text(_get(subject, "sellable_subject"))
    product_type = _text(_get(profile, "product_type"))
    evidence = " ".join((subject_name, product_type, _text(title), attributes))
    category = _text(category_id)
    if category not in _CATEGORY_DIRECTIONS:
        category = _text(_get(profile, "category_id")) or _text(_get(profile, "profile_id")) or category
    preset = _PROFILE_TYPES.get(product_type, _CATEGORY_DIRECTIONS.get(category, "neutral"))
    # Exact subject nouns refine broad categories, but never use descriptions as CSS/prompts.
    identity = " ".join((subject_name, product_type if product_type != "other" else "")).strip()
    for direction, words in _TYPE_WORDS:
        if _matches(identity or evidence, words):
            preset = direction
            break
    material_text = " ".join((attributes, _text(_get(profile, "material")),
                              _text(_get(profile, "materials")), subject_name, _text(title)))
    material = next((name for name, words in _MATERIALS if _matches(material_text, words)), "")
    profile_color = (_get(profile, "product_color") or _get(profile, "main_color")
                     or _get(profile, "dominant_color") or _get(profile, "color"))
    color = next((found for text in (attributes, _text(profile_color), subject_name, _text(title))
                  if (found := _color(text))), None)
    if color is None:
        rgb = _sample_subject_rgb(image_bytes)
        color = (_color_family(rgb), rgb) if rgb else None
    mood = _text(_get(profile, "style_mood"))
    if preset != "neutral":
        if preset == "editorial" and (material == "textile" or mood == "cozy"):
            preset = "textile"
        elif mood == "technical" and preset not in {"editorial", "textile"}:
            preset = "tech_minimal" if preset != "industrial" else preset
        elif mood == "elegant" and preset == "organic_home":
            preset = "luxury_detail"
        elif mood == "playful" and preset == "stationery_clean":
            preset = "playful_pet"
    canvas, accent, environment, heading, icon, frame = _DIRECTIONS[preset]
    if preset != "neutral":
        icon = {"outline": "line", "rounded": "soft", "geometric": "geometric",
                "minimal": "line", "playful": "fill"}.get(_text(_get(profile, "icon_mood")), icon)
        frame = {"clean": "minimal", "soft": "soft", "bold": "geometric", "elegant": "editorial",
                 "technical": "geometric"}.get(_text(_get(profile, "card_mood")), frame)
        direction = _text(_get(profile, "palette_direction"))
        canvas = {"warm": "#f3ede5", "cool": "#edf2f7", "pastel": "#f5eef3",
                  "earthy": "#efeee3"}.get(direction, canvas)
        if not color and direction in {"warm", "cool", "earthy"}:
            accent = {"warm": "#94654b", "cool": "#34658c", "earthy": "#63754e"}[direction]
    # Black/white/gray are product evidence, not automatic UI accent colors.
    if color and color[0] not in {"black", "white", "gray"} and preset != "neutral":
        _, rgb = color
        hue, saturation, value = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
        adjusted = colorsys.hsv_to_rgb(hue, min(0.68, max(0.30, saturation)), min(0.60, max(0.38, value)))
        accent = "#" + "".join(f"{round(channel * 255):02x}" for channel in adjusted)
    background_surface = {
        "plain": "a plain matte backdrop", "paper": "a softly textured paper backdrop",
        "stone": "a pale stone supporting surface", "wood": "a light wood supporting surface",
        "fabric": "a softly textured fabric backdrop", "metal": "a brushed metal supporting surface",
        "gradient": "a restrained seamless tonal gradient",
    }.get(_text(_get(profile, "background_material")), "") if preset != "neutral" else ""
    if background_surface:
        environment += f"; {background_surface}"
    template = _text(style_template) or _text(_get(profile, "style_template"))
    if template == "dark":
        canvas = "#171b20"
        accent = _mix(accent, (255, 255, 255), 0.46)
        environment = "dark charcoal empty studio with matte surfaces and soft controlled edge light"
    elif template == "white":
        canvas = "#ffffff"
        environment = "pure white seamless empty studio with soft diffuse daylight and subtle ground shadows"
    material_environment = {
        "wood": "; subtle warm wood grain confined to the supporting surface",
        "metal": "; restrained cool mineral reflections at the edges",
        "glass": "; delicate diffuse reflections on the supporting surface",
        "leather": "; a finely grained matte supporting surface",
    }.get(material, "") if preset != "neutral" else ""
    palette = {
        "canvas": canvas, "page": _mix(canvas, (255, 255, 255), 0.45),
        "text": "#24272b", "muted": "#60656b", "accent": accent,
        "accent_light": _mix(accent, (255, 255, 255), 0.86),
        "card_fill": _mix(canvas, (255, 255, 255), 0.78),
        "card_border": _mix(accent, (255, 255, 255), 0.72),
        "line": _mix(accent, (255, 255, 255), 0.60), "mark_text": "#ffffff",
    }
    if template == "dark":
        palette.update(page="#1d2228", text="#f5f5f2", muted="#c1c6cc", card_fill="#262d35",
                       card_border="#56606b", line="#68737e", mark_text="#171b20",
                       accent_light=_mix(accent, (0, 0, 0), 0.70))
    return {
        "preset": preset,
        "background_prompt": (
            f"Empty background only: {environment}{material_environment}. "
            "Keep the center and upper area open with generous negative space and low visual detail. "
            "An unoccupied environment, no products, people, props, text, lettering, logos or watermarks."
        ),
        "palette": palette,
        "font_pair": (heading, _SANS),
        "icon_style": icon,
        "frame_style": frame,
    }
